"""main.py commands against a fake Discord and a real throwaway PostgreSQL (see pgtest.py). The "are you sure?" prompt
(main.ask) is replaced by a stub that answers Yes / No."""
import unittest
from types import SimpleNamespace as NS

import pgtest

try:
    import discord
    from discord import app_commands
    import main
except ImportError:  # pragma: no cover
    main = None


def member(i, name, mr=False, bot=False):
    return NS(id=i, name=name, nick=None, global_name=None, display_name=name, mention=f"<@{i}>",
              roles=[NS(name="MR")] if mr else [], bot=bot)


MR, ANA, BOB, BOT = member(9, "officer", mr=True), member(1, "ana"), member(2, "bob"), member(50, "somebot", bot=True)
PVE, PVP, INSTANT = (app_commands.Choice(name=n, value=v) for n, v in (("PVE", "pve"), ("PVP", "pvp"), ("Instant", "instant"))) if main else (None,) * 3


class Inter:
    """Collects everything a command says: .said = [(text, ephemeral)], .embeds."""

    def __init__(self, user):
        self.user, self.guild, self.said, self.embeds, self._done = user, NS(), [], [], False
        self.response = NS(send_message=self._send, defer=self._defer, is_done=lambda: self._done)
        self.followup = NS(send=self._follow)

    async def _send(self, text=None, ephemeral=False, embed=None, view=None):
        self._done = True
        self.said.append((text, ephemeral))
        if embed:
            self.embeds.append(embed)

    async def _defer(self):
        self._done = True

    async def _follow(self, text=None, ephemeral=False, embed=None, view=None, wait=False, file=None):
        self.said.append((text, ephemeral))
        if embed:
            self.embeds.append(embed)

    def text(self):
        return "\n".join(t for t, _ in self.said if t)


class FakeReportChannel:
    def __init__(self):
        self.id, self.msgs, self.sent = 777, {}, 0

    async def send(self, embed=None):
        self.sent += 1
        m = NS(id=1000 + self.sent, embed=embed)

        async def edit(embed=None, m=m):
            m.embed, m.edits = embed, getattr(m, "edits", 0) + 1

        async def delete(m=m):
            self.msgs.pop(m.id, None)
        m.edit, m.delete = edit, delete
        self.msgs[m.id] = m
        return m

    async def fetch_message(self, mid):
        if mid not in self.msgs:
            raise discord.NotFound(NS(status=404, reason="nf"), "gone")
        return self.msgs[mid]


@unittest.skipIf(main is None, "discord.py not installed")
@unittest.skipIf(*pgtest.SKIP)
class CommandsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await pgtest.fresh_pool()
        main.db_pool = self.pool
        self.asked, self.answer, self.reports = [], True, 0
        self._ask, self._req = main.ask, main.request_report

        async def ask(interaction, text, yes_label="Yes"):
            self.asked.append(text)
            interaction._done = True
            return self.answer

        async def req():
            self.reports += 1
        main.ask, main.request_report = ask, req

    async def asyncTearDown(self):
        main.ask, main.request_report = self._ask, self._req
        await self.pool.close()

    async def bal(self):
        return await pgtest.balances(self.pool)

    async def run_cmd(self, cmd, user, *a, **kw):
        i = Inter(user)
        await cmd.callback(i, *a, **kw)
        return i

    async def test_add_needs_mr_content_and_confirms_big_amounts(self):
        i = await self.run_cmd(main.add, ANA, BOB, 100, PVE)
        self.assertEqual(i.said, [("❌ MR only.", True)])
        i = await self.run_cmd(main.add, MR, BOT, 100, PVE)
        self.assertIn("Bots can't hold silver", i.text())
        i = await self.run_cmd(main.add, MR, ANA, 1572000, PVE)
        self.assertIn("payable after the next PVE loot sale", i.text())
        self.assertEqual(await pgtest.pending(self.pool), {(1, "pve"): 1572000})
        self.assertEqual(self.asked, [])
        self.answer = False                                   # above 50m: asks; Cancel adds nothing
        await self.run_cmd(main.add, MR, ANA, 60_000_000, INSTANT)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual((await self.bal())[1], 1572000)
        self.answer = True
        i = await self.run_cmd(main.add, MR, ANA, 60_000_000, INSTANT, "boss bonus")
        self.assertIn("(payable now)", i.text())
        self.assertEqual((await self.bal())[1], 61572000)
        self.assertEqual(self.reports, 2)

    async def test_remove_is_payout_refuses_above_balance_warns_above_payable(self):
        await self.run_cmd(main.add, MR, ANA, 1000, INSTANT)
        await self.run_cmd(main.add, MR, ANA, 1572000, PVE)
        i = await self.run_cmd(main.remove, MR, ANA, 5_000_000)
        self.assertIn("only has **1,573,000 silver**. Nothing was paid out", i.text())
        i = await self.run_cmd(main.remove, MR, ANA, 1000)      # payable part: no question
        self.assertEqual(self.asked, [])
        self.assertIn("💸 Paid out **1,000 silver** to **ana** (1,572,000 left)", i.text())
        self.answer = False                                       # above payable: asks; Cancel pays nothing
        await self.run_cmd(main.remove, MR, ANA, 500)
        self.assertIn("Only **0** of **ana**'s silver is payable (PVE pending 1,572,000", self.asked[0])
        self.assertEqual((await self.bal())[1], 1572000)
        self.answer = True
        await self.run_cmd(main.remove, MR, ANA, 500)
        self.assertEqual((await self.bal())[1], 1571500)
        async with self.pool.acquire() as c:
            kinds = [r["kind"] for r in await c.fetch("SELECT kind FROM balance_history WHERE user_id = 1 ORDER BY id")]
        self.assertEqual(kinds, ["add", "add", "payout", "payout"])

    async def test_give(self):
        await self.run_cmd(main.add, MR, ANA, 100, INSTANT)
        self.assertIn("yourself", (await self.run_cmd(main.give, ANA, ANA, 10)).text())
        self.assertIn("Bots", (await self.run_cmd(main.give, ANA, BOT, 10)).text())
        self.assertIn("Not enough", (await self.run_cmd(main.give, ANA, BOB, 101)).text())
        self.assertIn("Gave **60 silver** to **bob**", (await self.run_cmd(main.give, ANA, BOB, 60)).text())
        self.assertEqual(await self.bal(), {1: 40, 2: 60})

    async def test_fixbalance_and_history(self):
        await self.run_cmd(main.add, MR, ANA, 3_072_000, PVE)
        i = await self.run_cmd(main.fixbalance, MR, ANA, 1_500_000, "double massadd", PVE)
        self.assertIn("**3,072,000** → **1,500,000 silver** (double massadd)", i.text())
        self.assertEqual(await pgtest.pending(self.pool), {(1, "pve"): 1_500_000})
        self.assertIn("negative", (await self.run_cmd(main.fixbalance, MR, ANA, -1, "x")).text())
        self.assertIn("MR only", (await self.run_cmd(main.fixbalance, ANA, ANA, 9, "x")).text())
        # history: own = ok, someone else's = MR only
        i = await self.run_cmd(main.history, ANA)
        desc = i.embeds[0].description
        self.assertIn("**-1,572,000** correction — double massadd, by officer → 1,500,000", desc)
        self.assertIn("**+3,072,000** add PVE — by officer → 3,072,000", desc)
        self.assertTrue(i.said[0][1])                                      # private
        self.assertIn("only see your own", (await self.run_cmd(main.history, BOB, ANA)).text())
        self.assertEqual(len((await self.run_cmd(main.history, MR, ANA)).embeds), 1)

    async def test_lootsold_and_payable(self):
        self.assertIn("No PVE silver is pending", (await self.run_cmd(main.lootsold, MR, PVE)).text())
        await self.run_cmd(main.add, MR, ANA, 1000, INSTANT)
        await self.run_cmd(main.add, MR, ANA, 1_572_000, PVE)
        await self.run_cmd(main.add, MR, BOB, 500_000, PVP)
        i = await self.run_cmd(main.payable_cmd, ANA)
        self.assertIn("Payable now: **1,000** silver to **1** players", i.text())
        self.assertIn("PVE pending: **1,572,000** · PVP pending: **500,000**", i.text())
        self.assertIn("**ana** — **1,000** (of 1,573,000)", i.embeds[0].description)
        self.assertIn("MR only", (await self.run_cmd(main.lootsold, ANA, PVE)).text())
        self.answer = False
        await self.run_cmd(main.lootsold, MR, PVE)
        self.assertIn("Mark **1,572,000** PVE silver for **1** players as payable", self.asked[0])
        self.assertEqual(len(await pgtest.pending(self.pool)), 2)
        self.answer = True
        i = await self.run_cmd(main.lootsold, MR, PVE)
        self.assertIn("PVE loot sold: **1,572,000 silver** for **1** players is now payable", i.text())
        self.assertEqual(await pgtest.pending(self.pool), {(2, "pvp"): 500_000})   # PVP untouched
        i = await self.run_cmd(main.balance, BOB, BOB)
        self.assertIn("**0** payable now · PVP 500,000 after the next PVP loot sale", i.text())

    async def test_mentions_skip_bots_and_reply_pings(self):
        msg = NS(content="AVA <@1> <@!2>", mentions=[ANA, BOB, BOT, MR])   # MR only pinged by the reply, BOT is a bot
        self.assertEqual([u.id for u in main.explicit_mentions(msg)], [1, 2])

    async def test_massremove_reports_real_amounts(self):
        await self.run_cmd(main.add, MR, ANA, 1000, INSTANT)
        await self.run_cmd(main.add, MR, BOB, 300, INSTANT)
        real = main.mentioned_users

        async def fake(interaction, link):
            return NS(jump_url="https://discord.com/channels/1/2/3"), [ANA, BOB]
        main.mentioned_users = fake
        try:
            i = await self.run_cmd(main.massremove, MR, "link", 500)
        finally:
            main.mentioned_users = real
        self.assertIn("Removed **800 silver** in total from **2** users", i.text())
        self.assertIn("Had less than 500: bob (300)", i.text())
        self.assertEqual(await self.bal(), {1: 500, 2: 0})

    async def test_report_is_edited_in_place(self):
        ch = FakeReportChannel()
        old = (main.BALANCE_CHANNEL_ID, main.bot.get_channel)
        main.BALANCE_CHANNEL_ID, main.bot.get_channel = 777, lambda cid: ch
        try:
            await self.run_cmd(main.add, MR, ANA, 100, INSTANT)
            await main.send_balance_report()
            await main.send_balance_report()
            self.assertEqual(ch.sent, 1)                                        # second time: edited, not reposted
            self.assertEqual(next(iter(ch.msgs.values())).edits, 1)
            for m in list(ch.msgs.values()):                                    # someone deleted it -> fresh report
                await m.delete()
            await main.send_balance_report()
            self.assertEqual((ch.sent, len(ch.msgs)), (2, 1))
            self.assertIn("**ana** — **100 silver**", next(iter(ch.msgs.values())).embed.description)
        finally:
            main.BALANCE_CHANNEL_ID, main.bot.get_channel = old

    async def test_daily_backup_posts_once_per_day(self):
        posts = []

        async def send(text=None, file=None):
            posts.append((text, file.filename, file.fp.read().decode()))
        ch = NS(id=888, send=send)
        old = (main.BALANCE_CHANNEL_ID, main.BACKUP_CHANNEL_ID, main.bot.get_channel)
        main.BALANCE_CHANNEL_ID, main.BACKUP_CHANNEL_ID, main.bot.get_channel = 777, 888, lambda cid: ch if cid == 888 else None
        try:
            await self.run_cmd(main.add, MR, ANA, 1000, INSTANT)
            await self.run_cmd(main.add, MR, ANA, 500, PVE)
            self.assertTrue(await main.post_daily_backup("2026-12-02"))
            self.assertFalse(await main.post_daily_backup("2026-12-02"))      # restarts / later checks: no second post
            self.assertTrue(await main.post_daily_backup("2026-12-03"))       # next day: a new message
            self.assertEqual(len(posts), 2)
            text, name, csv_text = posts[0]
            self.assertIn("Daily balance backup — 2026-12-02** · 1 players · **1,500 silver**", text)
            self.assertEqual(name, "balances_2026-12-02.csv")
            self.assertEqual(csv_text.splitlines(), ["user_id,username,balance,payable,pve_pending,pvp_pending",
                                                     "1,ana,1500,1000,500,0"])
            main.BACKUP_CHANNEL_ID = 0                                         # no backup channel: balance channel (777)
            self.assertFalse(await main.post_daily_backup("2026-12-04"))      # 777 isn't reachable in this fake
        finally:
            main.BALANCE_CHANNEL_ID, main.BACKUP_CHANNEL_ID, main.bot.get_channel = old

    async def test_on_ready_runs_setup_once(self):
        calls = []

        async def pool(url):
            calls.append(url)
            return self.pool

        async def setup(*a):
            calls.append("splits")

        async def sync():
            return []
        old = (main.asyncpg.create_pool, main.dashboard_splits.setup, main.bot.tree.sync, main.BALANCE_CHANNEL_ID, main._started, main.BACKUP_CHANNEL_ID)
        main.asyncpg.create_pool, main.dashboard_splits.setup, main.bot.tree.sync, main.BALANCE_CHANNEL_ID, main._started, main.BACKUP_CHANNEL_ID = pool, setup, sync, 0, False, 0
        try:
            await main.on_ready()
            await main.on_ready()        # a reconnect: no second pool, no second report loop
            self.assertEqual(len(calls), 2)
        finally:
            main.asyncpg.create_pool, main.dashboard_splits.setup, main.bot.tree.sync, main.BALANCE_CHANNEL_ID, main._started, main.BACKUP_CHANNEL_ID = old
            main.db_pool = self.pool

    async def test_error_message_instead_of_no_response(self):
        i = Inter(ANA)
        await main.on_app_command_error(i, app_commands.AppCommandError("database is down"))
        self.assertEqual(i.said, [("❌ Something went wrong: database is down", True)])


if __name__ == "__main__":
    unittest.main()
