"""ledger.py: the pure rules (always run) and the database functions (real throwaway PostgreSQL, see pgtest.py)."""
import asyncio
import unittest

import pgtest
import ledger


class PureRulesTest(unittest.TestCase):
    def test_credit_pending_and_instant(self):
        b, p = ledger.credit_state(1000, {}, 1572000, "pve")
        self.assertEqual((b, p, ledger.payable(b, p)), (1573000, {"pve": 1572000, "pvp": 0}, 1000))
        b, p = ledger.credit_state(b, p, 500, "instant")
        self.assertEqual(ledger.payable(b, p), 1500)
        with self.assertRaises(ValueError):
            ledger.credit_state(0, {}, 1, "ava")

    def test_debit_payable_first_then_pve_then_pvp(self):
        b, p, t = ledger.debit_state(3000, {"pve": 1000, "pvp": 1000}, 1500)
        self.assertEqual((b, p, t), (1500, {"pve": 500, "pvp": 1000}, {"payable": 1000, "pve": 500, "pvp": 0}))

    def test_debit_prefer_pending_type(self):
        b, p, t = ledger.debit_state(3000, {"pve": 1000, "pvp": 1000}, 1500, prefer="pvp")
        self.assertEqual((p, t), ({"pve": 1000, "pvp": 0}, {"payable": 500, "pve": 0, "pvp": 1000}))

    def test_debit_never_below_zero_and_normalize(self):
        b, p, t = ledger.debit_state(100, {"pve": 80}, 500)
        self.assertEqual((b, p), (0, {"pve": 0, "pvp": 0}))
        self.assertEqual(ledger.normalize(100, {"pve": 80, "pvp": 80}), {"pve": 80, "pvp": 20})   # pending ≤ balance

    def test_describe(self):
        self.assertEqual(ledger.describe(5000, {}), "")
        self.assertEqual(ledger.describe(3072000, {"pve": 1572000, "pvp": 500000}),
                         "(1,000,000 payable · PVE pending 1,572,000 · PVP pending 500,000)")


@unittest.skipIf(*pgtest.SKIP)
class LedgerDatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await pgtest.fresh_pool()

    async def asyncTearDown(self):
        await self.pool.close()

    async def tx(self, fn, *a, **kw):
        async with self.pool.acquire() as c:
            async with c.transaction():
                return await fn(c, *a, **kw)

    async def test_old_integer_column_is_widened_and_kept(self):
        async with self.pool.acquire() as c:
            await c.execute("DROP TABLE balances; CREATE TABLE balances (user_id BIGINT PRIMARY KEY, username TEXT, balance INTEGER DEFAULT 0)")
            await c.execute("INSERT INTO balances VALUES (7, 'old', 2000000000)")
            await ledger.ensure_schema(c)
            await ledger.ensure_schema(c)    # running again changes nothing
            self.assertEqual(await c.fetchval("SELECT data_type FROM information_schema.columns WHERE table_name='balances' AND column_name='balance'"), "bigint")
        await self.tx(ledger.credit, 7, "old", 500000000, "instant", "add")
        self.assertEqual((await pgtest.balances(self.pool))[7], 2500000000)

    async def test_payout_day_flow(self):
        await self.tx(ledger.credit, 1, "x", 1000, "instant", "add")
        await self.tx(ledger.credit, 1, "x", 1572000, "pve", "split", "AVA #2")
        await self.tx(ledger.credit, 1, "x", 500000, "pvp", "add")
        async with self.pool.acquire() as c:
            self.assertEqual(await ledger.breakdown(c, 1), {"balance": 1573000 + 500000, "payable": 1000, "pve": 1572000, "pvp": 500000})
            self.assertEqual(await ledger.pending_totals(c, "pve"), (1, 1572000))
        # payout of the payable part
        self.assertEqual(await self.tx(ledger.debit, 1, "x", 1000, "payout", exact=True), (1000, 2072000))
        with self.assertRaises(ledger.NotEnough):
            await self.tx(ledger.debit, 1, "x", 9999999, "payout", exact=True)
        # PVE sold -> PVE silver payable, PVP still pending
        self.assertEqual(await self.tx(ledger.loot_sold, "pve", (9, "mr")), (1, 1572000))
        async with self.pool.acquire() as c:
            self.assertEqual(await ledger.breakdown(c, 1), {"balance": 2072000, "payable": 1572000, "pve": 0, "pvp": 500000})
            hist = await ledger.history(c, 1)
        self.assertEqual([h["kind"] for h in hist], ["loot sold", "payout", "add", "split", "add"])
        self.assertEqual((hist[0]["actor_name"], hist[0]["delta"], hist[0]["content"]), ("mr", 0, "pve"))

    async def test_transfer_keeps_pending_status(self):
        await self.tx(ledger.credit, 1, "a", 100, "instant", "add")
        await self.tx(ledger.credit, 1, "a", 300, "pve", "add")
        await self.tx(ledger.transfer, 1, "a", 2, "b", 250)
        self.assertEqual(await pgtest.pending(self.pool), {(1, "pve"): 150, (2, "pve"): 150})   # 100 payable + 150 PVE moved
        with self.assertRaises(ledger.NotEnough):
            await self.tx(ledger.transfer, 1, "a", 2, "b", 151)

    async def test_two_gives_at_once_cannot_overdraw(self):
        await self.tx(ledger.credit, 1, "a", 100, "instant", "add")

        async def give(to):
            try:
                await self.tx(ledger.transfer, 1, "a", to, "b", 80)
                return True
            except ledger.NotEnough:
                return False
        results = await asyncio.gather(give(2), give(3))
        self.assertEqual(sorted(results), [False, True])
        bal = await pgtest.balances(self.pool)
        self.assertEqual(bal[1], 20)
        self.assertTrue(min(bal.values()) >= 0)

    async def test_set_balance_and_forget(self):
        await self.tx(ledger.credit, 1, "a", 1000, "pve", "add")
        self.assertEqual(await self.tx(ledger.set_balance, 1, "a", 400, "correction", "double massadd", None, "pve"), (1000, 400))
        self.assertEqual(await pgtest.pending(self.pool), {(1, "pve"): 400})
        await self.tx(ledger.set_balance, 1, "a", 0, "clear")
        self.assertEqual(await pgtest.pending(self.pool), {})
        await self.tx(ledger.credit, 1, "a", 50, "pvp", "add")
        await self.tx(ledger.forget, [1], (9, "mr"))
        self.assertEqual((await pgtest.balances(self.pool), await pgtest.pending(self.pool)), ({}, {}))
        async with self.pool.acquire() as c:
            self.assertEqual((await ledger.history(c, 1))[0]["kind"], "purged")

    async def test_all_breakdowns(self):
        await self.tx(ledger.credit, 1, "a", 100, "instant", "add")
        await self.tx(ledger.credit, 2, "b", 300, "pvp", "add")
        async with self.pool.acquire() as c:
            rows = await ledger.all_breakdowns(c)
        self.assertEqual([(r["username"], r["balance"], r["payable"], r["pvp"]) for r in rows], [("b", 300, 0, 300), ("a", 100, 100, 0)])


if __name__ == "__main__":
    unittest.main()
