"""Guild Marketplace tests. Pure rules always run; the database and website tests need a THROWAWAY PostgreSQL in
TEST_DATABASE_URL (see pgtest.py) and aiohttp (comes with discord.py).
Covers: prices (rounding, sale %, sale end), publish checks, sign-in (one-time link, temporary password, sessions), buying
with balance (payable first, then pending) or silver (held), price / stock / balance checks, what is left after orders and
deliveries, carts (one checkout, all or nothing, one post per cart with bold tab / row / column, refund of picked items),
refund (exact parts back; never for silver orders), cancel, hold expiry, and the website's guards (X-Market header, publish
key, someone who left the server is signed out)."""
import asyncio
import unittest
from datetime import date, datetime, timedelta, timezone

import pgtest

import market_core as core

try:
    from aiohttp.test_utils import TestClient, TestServer
    import market_web
except ImportError:  # pragma: no cover
    market_web = None

TAB1, TAB2 = "c0066eee03c72341ad3a6a2ac453fd10", "9528779ffc5f76449f54edece26ba17d"
ANA = {"user_id": 1, "username": "ana_user", "display": "Ana"}


def market(sale=0, ends=None, captured=None):
    now = datetime.now(timezone.utc).timestamp()
    return {"type": "desync-market", "version": 1, "publishedAt": now, "tabs": [
        {"tabId": TAB1, "name": "SALE 1", "place": "Hideout", "salePct": sale, "saleEnds": ends, "capturedAt": captured or now - 60, "items": [
            {"slot": 0, "index": 9001, "uniqueName": "T6_2H_BOW@2", "name": "Master's Bow", "type": "Weapons", "sub": "Bow",
             "tier": 6, "enchant": 2, "quality": 2, "qty": 1, "est": 327612.4, "crafter": "Mahdi"},
            {"slot": 1, "index": 9002, "uniqueName": "T6_2H_CROSSBOW", "name": "Master's Crossbow", "type": "Weapons",
             "sub": "Crossbow", "tier": 6, "enchant": 0, "quality": 1, "qty": 2, "est": 46117, "crafter": ""}]},
        {"tabId": TAB2, "name": "SALE 3", "place": "Thetford", "salePct": 0, "saleEnds": None, "capturedAt": now - 60, "items": [
            {"slot": 4, "index": 253, "uniqueName": "QUESTITEM_TOKEN_AVALON", "name": "Avalonian Energy", "type": "Materials",
             "sub": "Tokens", "tier": 6, "enchant": 0, "quality": 0, "qty": 999, "est": 7099.33, "crafter": ""},
            {"slot": 5, "index": 1, "uniqueName": "T1_MEAL_SOUP", "name": "Carrot Soup", "type": "Food", "sub": "Soup",
             "tier": 1, "enchant": 0, "quality": 0, "qty": 50, "est": 312.6, "crafter": ""}]}]}


class PureRules(unittest.TestCase):
    def test_prices_round_to_the_nearest_thousand(self):
        self.assertEqual(core.unit_price(327612), 328000)
        self.assertEqual(core.unit_price(46117), 46000)
        self.assertEqual(core.unit_price(66858.95), 67000)
        self.assertEqual(core.unit_price(312.6), 313)            # under 1k: the nearest silver
        self.assertEqual(core.unit_price(329540, 25), 247000)    # 247,155
        self.assertEqual(core.unit_price(1000, 95), 100)         # sale capped at 90%

    def test_sale_ends_after_its_date(self):
        d = date(2026, 12, 11)
        self.assertEqual(core.sale_now(25, d, datetime(2026, 12, 11, 23, 59, tzinfo=timezone.utc)), 25)
        self.assertEqual(core.sale_now(25, d, datetime(2026, 12, 12, 0, 0, tzinfo=timezone.utc)), 0)
        self.assertEqual(core.sale_now(25, None), 25)

    def test_bank_location_rows_of_five(self):
        self.assertEqual(core.GRID_COLUMNS, 5)
        self.assertEqual([core.location(s) for s in (0, 4, 5, 7, 499)],
                         ["Row 1, Column 1", "Row 1, Column 5", "Row 2, Column 1", "Row 2, Column 3", "Row 100, Column 5"])
        self.assertEqual(core.location(7, 6), "Row 2, Column 2")

    def test_passwords(self):
        pw = core.new_password()
        self.assertRegex(pw, r"^[a-z]+-[a-z]+-[a-z]+-\d\d$")
        h = core.hash_password(pw, 1000)
        self.assertTrue(core.check_password(pw, h))
        self.assertFalse(core.check_password(pw + "x", h))
        self.assertFalse(core.check_password(pw, "garbage"))

    def test_publish_checks(self):
        self.assertEqual(len(core.clean_market(market())), 2)
        no_place = market()
        del no_place["tabs"][0]["place"]                                  # older dashboards send no place
        self.assertEqual(core.clean_market(no_place)[0]["place"], "Guild bank")
        for bad in ({"type": "x"}, {**market(), "tabs": [{**market()["tabs"][0], "tabId": "nothex"}]},
                    {**market(), "tabs": [{**market()["tabs"][0], "salePct": 95}]},
                    {**market(), "tabs": [{**market()["tabs"][0], "items": [{"slot": 0, "index": 1, "est": -1}]}]},
                    {**market(), "tabs": [market()["tabs"][0], market()["tabs"][0]]}):
            with self.assertRaises(ValueError):
                core.clean_market(bad)


try:
    import market_discord
except ImportError:  # pragma: no cover
    market_discord = None


@unittest.skipIf(market_discord is None, "discord.py not installed")
class SoldPost(unittest.IsolatedAsyncioTestCase):
    """The Market Items Sold post: text and which buttons each state gets (refund greyed out for silver orders)."""

    def order(self, **kw):
        o = {"id": 7, "user_id": 1, "username": "Ana", "name": "Master's Bow", "unique_name": "T6_2H_BOW@2", "tier": 6, "enchant": 2,
             "quality": 2, "qty": 1, "tab_name": "SALE 1", "slot": 0, "unit_price": 246000, "total": 246000, "full_unit": 328000,
             "sale_pct": 25, "pay": "balance", "taken_payable": 200000, "taken_pve": 46000, "taken_pvp": 0, "status": "paid",
             "hold_until": None, "silver_at": None, "closed_by_name": None, "created_at": datetime.now(timezone.utc)}
        o.update(kw)
        return o

    def buttons(self, *lines):
        v = market_discord.view_for(list(lines))
        return [(b.custom_id, b.disabled) for b in v.children] if v else []

    async def test_buttons_per_state(self):
        self.assertEqual(self.buttons(self.order()), [("mkt:deliver", False), ("mkt:refund", False)])
        held = self.order(pay="silver", status="held", hold_until=datetime.now(timezone.utc) + timedelta(hours=24), taken_payable=0, taken_pve=0)
        self.assertEqual(self.buttons(held), [("mkt:silver", False), ("mkt:cancel", False), ("mkt:refund", True)])
        self.assertEqual(self.buttons(self.order(pay="silver", silver_at=datetime.now(timezone.utc))), [("mkt:deliver", False), ("mkt:refund", True)])
        for st in ("delivered", "refunded", "cancelled"):
            self.assertEqual(self.buttons(self.order(status=st, closed_by_name="Officer")), [])
        # a cart: one item refunded, one still to hand over -> Delivered + Refund for the rest
        self.assertEqual(self.buttons(self.order(status="refunded", closed_by_name="Officer"), self.order(id=8)),
                         [("mkt:deliver", False), ("mkt:refund", False)])

    async def test_post_text(self):
        e = market_discord.order_embed([self.order()])
        f = {x.name: x.value for x in e.fields}
        self.assertEqual(e.title, "🛒 Order #7 — Master's Bow")
        self.assertIn("**SALE 1 · Row 1, Column 1** — 1 × Master's Bow (T6.2, Good) — 246,000", e.description)
        self.assertIn("rows of 5", e.description)
        self.assertIn("246,000", f["Paid"])
        self.assertIn("payable 200,000 · PVE pending 46,000", f["Paid"])
        self.assertIn("25% off", f["Paid"])
        held = market_discord.order_embed([self.order(pay="silver", status="held", hold_until=datetime.now(timezone.utc) + timedelta(hours=24))])
        self.assertIn("in game", {x.name: x.value for x in held.fields}["Paid"])
        gone = market_discord.order_embed([self.order(status="cancelled", closed_by_name="hold expired")])
        self.assertIn("didn't arrive in time", {x.name: x.value for x in gone.fields}["Status"])

    async def test_post_names_the_place(self):
        e = market_discord.order_embed([self.order(place="Hideout")])
        self.assertIn("**Hideout · SALE 1 · Row 1, Column 1** — 1 × Master's Bow", e.description)

    async def test_cart_post(self):
        lines = [self.order(cart_id=7),
                 self.order(id=8, cart_id=7, name="Avalonian Energy", unique_name="QUESTITEM_TOKEN_AVALON", tier=6, enchant=0, quality=0,
                            qty=300, tab_name="SALE 3", slot=7, total=2_100_000, sale_pct=0, status="refunded", closed_by_name="Officer",
                            taken_payable=2_100_000, taken_pve=0)]
        e = market_discord.order_embed(lines)
        f = {x.name: x.value for x in e.fields}
        self.assertEqual(e.title, "🛒 Order #7 — 2 items")
        self.assertIn("**SALE 1 · Row 1, Column 1**", e.description)
        self.assertIn("~~**SALE 3 · Row 2, Column 3** — 300 × Avalonian Energy (T6.0) — 2,100,000~~ (refunded)", e.description)
        self.assertIn("2,346,000", f["Paid"])
        self.assertIn("2,100,000 refunded", f["Paid"])
        self.assertEqual(f["Status"], "Waiting to be handed over (1 item refunded)")
        self.assertEqual([l["id"] for l in market_discord.refundable(lines)], [7])


@unittest.skipIf(*pgtest.SKIP)
class MarketDatabase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import ledger
        self.ledger = ledger
        self.pool = await pgtest.fresh_pool()
        async with self.pool.acquire() as c:
            await core.ensure_schema(c)

    async def asyncTearDown(self):
        await self.pool.close()

    async def pub(self, data):
        async with self.pool.acquire() as c:
            async with c.transaction():
                return await core.publish(c, data)

    async def credit(self, uid, amount, content):
        async with self.pool.acquire() as c:
            async with c.transaction():
                await self.ledger.credit(c, uid, "Ana", amount, content, "test")

    async def buy(self, key, qty, unit, pay, user=ANA):
        async with self.pool.acquire() as c:
            async with c.transaction():
                return await core.buy(c, user, key, qty, unit, pay)

    async def items(self):
        async with self.pool.acquire() as c:
            return {i["key"]: i for i in await core.listings(c)}

    async def run_op(self, fn, oid):
        async with self.pool.acquire() as c:
            async with c.transaction():
                return await fn(c, oid, (99, "Officer"))

    async def test_listing_prices_and_sale(self):
        self.assertEqual(await self.pub(market(sale=25)), 4)
        its = await self.items()
        bow = its[core.listing_key(TAB1, 0, 9001, 2)]
        self.assertEqual((bow["unit"], bow["full"], bow["salePct"]), (246000, 328000, 25))   # 245,709 -> 246k
        self.assertEqual((bow["place"], its[core.listing_key(TAB2, 5, 1, 0)]["place"]), ("Hideout", "Thetford"))
        self.assertNotIn("crafter", bow)   # crafter names are not shown in the shop (sent as "Mahdi")
        soup = its[core.listing_key(TAB2, 5, 1, 0)]
        self.assertEqual((soup["unit"], soup["salePct"], soup["qty"]), (313, 0, 50))
        await self.pub(market(sale=25, ends=(date.today() - timedelta(days=2)).isoformat()))   # sale over
        self.assertEqual((await self.items())[core.listing_key(TAB1, 0, 9001, 2)]["unit"], 328000)

    async def test_buy_with_balance_takes_payable_then_pending(self):
        await self.pub(market())
        await self.credit(1, 30000, "instant")
        await self.credit(1, 70000, "pve")
        key = core.listing_key(TAB1, 1, 9002, 1)
        o = await self.buy(key, 2, 46000, "balance")
        self.assertEqual((o["status"], o["total"], o["taken_payable"], o["taken_pve"], o["taken_pvp"]), ("paid", 92000, 30000, 62000, 0))
        async with self.pool.acquire() as c:
            b = await self.ledger.breakdown(c, 1)
            hist = await self.ledger.history(c, 1, 1)
        self.assertEqual((b["balance"], b["payable"], b["pve"]), (8000, 0, 8000))
        self.assertEqual((hist[0]["kind"], hist[0]["delta"]), ("market purchase", -92000))
        self.assertNotIn(key, await self.items())                     # both crossbows taken
        with self.assertRaises(core.BuyError) as e:
            await self.buy(key, 1, 46000, "balance")
        self.assertEqual(e.exception.code, 409)

    async def test_refusals(self):
        await self.pub(market())
        bow = core.listing_key(TAB1, 0, 9001, 2)
        with self.assertRaises(core.BuyError) as e:                    # no balance
            await self.buy(bow, 1, 328000, "balance")
        self.assertEqual(e.exception.code, 402)
        with self.assertRaises(core.BuyError) as e:                    # the price changed since the page loaded
            await self.buy(bow, 1, 300000, "silver")
        self.assertEqual((e.exception.code, e.exception.extra["unit"]), (409, 328000))
        with self.assertRaises(core.BuyError):                         # more than there is
            await self.buy(core.listing_key(TAB1, 1, 9002, 1), 3, 46000, "silver")
        with self.assertRaises(core.BuyError):
            await self.buy("nope", 1, None, "silver")
        with self.assertRaises(core.BuyError):
            await self.buy(bow, 0, None, "silver")

    async def test_silver_hold_receive_deliver(self):
        await self.pub(market())
        energy = core.listing_key(TAB2, 4, 253, 0)
        o = await self.buy(energy, 400, 7000, "silver")
        self.assertEqual((o["status"], o["total"], o["taken_payable"]), ("held", 2_800_000, 0))
        self.assertGreater(o["hold_until"], datetime.now(timezone.utc) + timedelta(hours=23))
        self.assertEqual((await self.items())[energy]["qty"], 599)    # held items are off the market
        with self.assertRaises(core.OrderError):                       # silver orders can never be refunded by the bot
            await self.run_op(core.refund, o["id"])
        with self.assertRaises(core.OrderError):                       # can't hand over before the silver
            await self.run_op(core.deliver, o["id"])
        o = await self.run_op(core.silver_received, o["id"])
        self.assertEqual(o["status"], "paid")
        with self.assertRaises(core.OrderError):
            await self.run_op(core.refund, o["id"])
        o = await self.run_op(core.deliver, o["id"])
        self.assertEqual((o["status"], o["closed_by_name"]), ("delivered", "Officer"))
        # delivered after the tab was read: the snapshot still shows them, so they stay off the market ...
        self.assertEqual((await self.items())[energy]["qty"], 599)
        # ... until the tab is read again in game (now without them) and published
        later = market()
        later["tabs"][1]["capturedAt"] = datetime.now(timezone.utc).timestamp() + 5
        later["tabs"][1]["items"][0]["qty"] = 599
        await self.pub(later)
        self.assertEqual((await self.items())[energy]["qty"], 599)

    async def test_refund_puts_back_exactly_what_was_taken(self):
        await self.pub(market())
        await self.credit(1, 100000, "instant")
        await self.credit(1, 300000, "pvp")
        o = await self.buy(core.listing_key(TAB1, 0, 9001, 2), 1, 328000, "balance")
        self.assertEqual((o["taken_payable"], o["taken_pvp"]), (100000, 228000))
        o = await self.run_op(core.refund, o["id"])
        self.assertEqual(o["status"], "refunded")
        async with self.pool.acquire() as c:
            b = await self.ledger.breakdown(c, 1)
        self.assertEqual((b["balance"], b["payable"], b["pvp"]), (400000, 100000, 300000))
        with self.assertRaises(core.OrderError):                       # only once
            await self.run_op(core.refund, o["id"])
        self.assertIn(core.listing_key(TAB1, 0, 9001, 2), await self.items())   # back on the market

    async def test_cancel_and_expiry_free_the_item(self):
        await self.pub(market())
        bow = core.listing_key(TAB1, 0, 9001, 2)
        o = await self.buy(bow, 1, 328000, "silver")
        self.assertNotIn(bow, await self.items())
        o = await self.run_op(core.cancel, o["id"])
        self.assertEqual(o["status"], "cancelled")
        self.assertIn(bow, await self.items())
        o = await self.buy(bow, 1, 328000, "silver")
        async with self.pool.acquire() as c:
            await c.execute("UPDATE market_orders SET hold_until = now() - interval '1 minute' WHERE id = $1", o["id"])
            gone = await core.expire_holds(c)
        self.assertEqual([(g["id"], g["status"], g["closed_by_name"]) for g in gone], [(o["id"], "cancelled", "hold expired")])
        self.assertIn(bow, await self.items())

    async def checkout(self, lines, pay, user=ANA):
        async with self.pool.acquire() as c:
            async with c.transaction():
                return await core.checkout(c, user, lines, pay)

    async def cart_op(self, fn, cart, *args):
        async with self.pool.acquire() as c:
            async with c.transaction():
                return await fn(c, cart, *args, (99, "Officer"))

    async def test_cart_checkout_all_or_nothing(self):
        await self.pub(market())
        await self.credit(1, 400000, "instant")
        bow, xbow, soup = core.listing_key(TAB1, 0, 9001, 2), core.listing_key(TAB1, 1, 9002, 1), core.listing_key(TAB2, 5, 1, 0)
        with self.assertRaises(core.BuyError) as e:                    # each fits alone, together 420k > 400k
            await self.checkout([{"key": bow, "qty": 1, "unit": 328000}, {"key": xbow, "qty": 2, "unit": 46000}], "balance")
        self.assertEqual((e.exception.code, e.exception.extra["total"]), (402, 420000))
        with self.assertRaises(core.BuyError) as e:                    # one line's price is stale -> nothing is bought
            await self.checkout([{"key": xbow, "qty": 1, "unit": 46000}, {"key": soup, "qty": 2, "unit": 300}], "balance")
        self.assertEqual((e.exception.code, e.exception.extra["key"]), (409, soup))
        self.assertIn("Carrot Soup", str(e.exception))
        self.assertEqual((await self.items())[xbow]["qty"], 2)
        for bad in ([], [{"key": xbow, "qty": 1}, {"key": xbow, "qty": 1}], [{"key": xbow, "qty": 1}] * 30, "x"):
            with self.assertRaises(core.BuyError):
                await self.checkout(bad, "balance")
        lines = await self.checkout([{"key": soup, "qty": 3, "unit": 313}, {"key": bow, "qty": 1, "unit": 328000}], "balance")
        self.assertEqual(len({l["cart_id"] for l in lines}), 1)
        cart = lines[0]["cart_id"]
        self.assertEqual(cart, lines[0]["id"])
        async with self.pool.acquire() as c:
            b = await self.ledger.breakdown(c, 1)
            got = await core.cart_lines(c, cart)
        self.assertEqual(b["balance"], 400000 - 328939)
        self.assertEqual([(l["place"], l["tab_name"]) for l in got], [("Hideout", "SALE 1"), ("Thetford", "SALE 3")])   # pick-up order
        # the bow wasn't in the bank: refund just that line, then deliver the rest
        done, got = await self.cart_op(core.refund_lines, cart, [got[0]["id"]])
        self.assertEqual([(l["name"], l["status"]) for l in got], [("Master's Bow", "refunded"), ("Carrot Soup", "paid")])
        async with self.pool.acquire() as c:
            self.assertEqual((await self.ledger.breakdown(c, 1))["balance"], 400000 - 939)
        with self.assertRaises(core.OrderError):                       # not part of this cart
            await self.cart_op(core.refund_lines, cart, [999999])
        got = await self.cart_op(core.deliver_cart, cart)
        self.assertEqual([l["status"] for l in got], ["refunded", "delivered"])
        with self.assertRaises(core.OrderError):
            await self.cart_op(core.deliver_cart, cart)

    async def test_silver_cart(self):
        await self.pub(market())
        xbow, energy = core.listing_key(TAB1, 1, 9002, 1), core.listing_key(TAB2, 4, 253, 0)
        lines = await self.checkout([{"key": xbow, "qty": 2, "unit": 46000}, {"key": energy, "qty": 10, "unit": 7000}], "silver")
        cart = lines[0]["cart_id"]
        self.assertEqual({l["status"] for l in lines}, {"held"})
        with self.assertRaises(core.OrderError):
            await self.cart_op(core.deliver_cart, cart)
        got = await self.cart_op(core.silver_received_cart, cart)
        self.assertEqual({l["status"] for l in got}, {"paid"})
        with self.assertRaises(core.OrderError):                       # silver carts are never refunded by the bot
            await self.cart_op(core.refund_lines, cart, [got[0]["id"]])
        got = await self.cart_op(core.deliver_cart, cart)
        self.assertEqual({l["status"] for l in got}, {"delivered"})
        lines = await self.checkout([{"key": energy, "qty": 5, "unit": 7000}], "silver")
        got = await self.cart_op(core.cancel_cart, lines[0]["cart_id"])
        self.assertEqual([l["status"] for l in got], ["cancelled"])

    async def test_two_buyers_cant_both_get_the_last_item(self):
        await self.pub(market())
        bow = core.listing_key(TAB1, 0, 9001, 2)
        buyers = [{"user_id": 2 + i, "username": f"b{i}", "display": f"B{i}"} for i in range(5)]
        res = await asyncio.gather(*(self.buy(bow, 1, 328000, "silver", b) for b in buyers), return_exceptions=True)
        self.assertEqual(sorted(type(r).__name__ for r in res), ["BuyError"] * 4 + ["dict"])   # exactly one gets it
        xbow = core.listing_key(TAB1, 1, 9002, 1)                       # 2 left; two carts of 2 at once -> one wins
        res = await asyncio.gather(*(self.checkout([{"key": xbow, "qty": 2, "unit": 46000}], "silver", b) for b in buyers[:2]),
                                   return_exceptions=True)
        self.assertEqual(sorted(type(r).__name__ for r in res), ["BuyError", "list"])

    async def test_sign_in(self):
        async with self.pool.acquire() as c:
            tok, pw = await core.issue_access(c, 1, 77, "ana_user", "Ana", iterations=1000)
            s = await core.use_link(c, tok)
            self.assertTrue(s)
            self.assertIsNone(await core.use_link(c, tok))              # one time only
            self.assertEqual((await core.session(c, s))["user_id"], 1)
            self.assertIsNone(await core.password_login(c, "ana_user", "wrong"))
            self.assertIsNone(await core.password_login(c, "nobody", pw))
            s2 = await core.password_login(c, "@Ana_User", pw)         # name: any case, leading @ ok
            self.assertEqual((await core.session(c, s2))["guild_id"], 77)
            await core.logout(c, s2)
            self.assertIsNone(await core.session(c, s2))
            await c.execute("UPDATE market_accounts SET pw_expires = now() - interval '1 second'")
            self.assertIsNone(await core.password_login(c, "ana_user", pw))
            await c.execute("UPDATE market_links SET expires = now()")
            tok2, _ = await core.issue_access(c, 1, 77, "ana_user", "Ana", iterations=1000)
            await c.execute("UPDATE market_links SET expires = now() - interval '1 second'")
            self.assertIsNone(await core.use_link(c, tok2))
            await core.forget_sessions(c, 1)
            self.assertIsNone(await core.session(c, s))


@unittest.skipIf(*pgtest.SKIP)
@unittest.skipIf(market_web is None, "aiohttp not installed")
class MarketWebsite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import ledger
        self.pool = await pgtest.fresh_pool()
        async with self.pool.acquire() as c:
            await core.ensure_schema(c)
        self.members = {1: "Ana"}
        self.posted, self.reports = [], 0

        async def member(uid, gid):
            return self.members.get(uid)

        async def on_order(o):
            self.posted.append(o)

        async def after():
            self.reports += 1
        self.ctx = market_web.Ctx(lambda: self.pool, member, on_order, after, secret="s3cret", secure=False, iterations=1000)
        self.client = TestClient(TestServer(market_web.make_app(self.ctx)))
        await self.client.start_server()
        async with self.pool.acquire() as c:
            async with c.transaction():
                await ledger.credit(c, 1, "Ana", 500000, "instant", "test")

    async def asyncTearDown(self):
        await self.client.close()
        await self.pool.close()

    async def test_listens_on_ipv4_and_ipv6(self):
        """Railway's public domain connects over IPv4, its private network over IPv6; Python binds "::" IPv6-only."""
        import socket
        import aiohttp
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            port = sk.getsockname()[1]
        runner = await market_web.start(self.ctx, "127.0.0.1, ::1", port)
        try:
            async with aiohttp.ClientSession() as http:
                for url in (f"http://127.0.0.1:{port}/healthz", f"http://[::1]:{port}/healthz"):
                    async with http.get(url) as r:
                        self.assertEqual(r.status, 200, url)
        finally:
            await runner.cleanup()

    async def test_full_flow(self):
        cl = self.client
        r = await cl.post("/api/publish", json=market())
        self.assertEqual(r.status, 401)                                # no key
        r = await cl.post("/api/publish", json=market(), headers={"Authorization": "Bearer wrong"})
        self.assertEqual(r.status, 401)
        r = await cl.post("/api/publish", json={"type": "nope"}, headers={"Authorization": "Bearer s3cret"})
        self.assertEqual(r.status, 400)
        r = await cl.post("/api/publish", json=market(sale=25), headers={"Authorization": "Bearer s3cret"})
        self.assertEqual((r.status, (await r.json())["listings"]), (200, 4))

        r = await cl.get("/")                                          # signed out: the sign-in page
        self.assertIn("Sign in", await r.text())
        self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])
        self.assertEqual((await cl.get("/api/items")).status, 401)
        self.assertEqual((await cl.get("/login/not-a-token", allow_redirects=False)).headers["Location"], "/?link=expired")

        async with self.pool.acquire() as c:
            tok, pw = await core.issue_access(c, 1, 77, "ana_user", "Ana", iterations=1000)
        r = await cl.get(f"/login/{tok}", allow_redirects=False)
        self.assertEqual((r.status, r.headers["Location"]), (302, "/"))
        self.assertIn("HttpOnly", r.headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", r.headers["Set-Cookie"])
        r = await cl.get("/")
        self.assertIn('src="/app.js"', await r.text())
        me = await (await cl.get("/api/me")).json()
        self.assertEqual((me["user"]["display"], me["balance"]["payable"]), ("Ana", 500000))
        data = await (await cl.get("/api/items")).json()
        bow = next(i for i in data["items"] if i["name"] == "Master's Bow")
        self.assertEqual((bow["unit"], bow["full"], bow["salePct"]), (246000, 328000, 25))

        body = {"key": bow["key"], "qty": 1, "unit": bow["unit"], "pay": "balance"}
        self.assertEqual((await cl.post("/api/buy", json=body)).status, 403)   # no X-Market header
        r = await cl.post("/api/buy", json=body, headers={"X-Market": "1"})
        j = await r.json()
        self.assertEqual((r.status, j["order"]["total"], j["order"]["status"]), (200, 246000, "paid"))
        self.assertEqual((len(self.posted), self.reports), (1, 1))
        r = await cl.post("/api/buy", json=body, headers={"X-Market": "1"})
        self.assertEqual(r.status, 409)                                # sold
        energy = next(i for i in data["items"] if i["name"] == "Avalonian Energy")
        r = await cl.post("/api/buy", json={"key": energy["key"], "qty": 100, "unit": energy["unit"], "pay": "balance"}, headers={"X-Market": "1"})
        self.assertEqual(r.status, 402)                                # 700k > 254k left
        r = await cl.post("/api/buy", json={"key": energy["key"], "qty": 100, "unit": energy["unit"], "pay": "silver"}, headers={"X-Market": "1"})
        self.assertEqual((await r.json())["order"]["status"], "held")
        xbow = next(i for i in data["items"] if i["name"] == "Master's Crossbow")
        soup = next(i for i in data["items"] if i["name"] == "Carrot Soup")
        cart = {"lines": [{"key": xbow["key"], "qty": 2, "unit": xbow["unit"]}, {"key": soup["key"], "qty": 3, "unit": soup["unit"]}], "pay": "balance"}
        self.assertEqual((await cl.post("/api/checkout", json=cart)).status, 403)   # no X-Market header
        r = await cl.post("/api/checkout", json=cart, headers={"X-Market": "1"})
        j = await r.json()
        self.assertEqual((r.status, j["total"], len(j["orders"])), (200, 2 * 35000 + 3 * 313, 2))
        self.assertEqual({o["cart"] for o in j["orders"]}, {j["cart"]})
        self.assertEqual((j["orders"][0]["where"], j["orders"][0]["place"]), ("Row 1, Column 2", "Hideout"))
        self.assertEqual({t["place"] for t in data["tabs"]}, {"Hideout", "Thetford"})
        self.assertEqual(len(self.posted), 3)                          # one post per cart
        self.assertEqual(len(self.posted[-1]), 2)
        orders = (await (await cl.get("/api/orders")).json())["orders"]
        self.assertEqual([o["status"] for o in orders], ["paid", "paid", "held", "paid"])

        self.members.pop(1)                                            # left the server: signed out everywhere
        self.assertEqual((await cl.get("/api/me")).status, 401)
        self.members[1] = "Ana"
        self.assertEqual((await cl.get("/api/me")).status, 401)

    async def test_password_sign_in_and_rate_limit(self):
        cl = self.client
        async with self.pool.acquire() as c:
            _, pw = await core.issue_access(c, 1, 77, "ana_user", "Ana", iterations=1000)
        self.assertEqual((await cl.post("/api/login", json={"name": "ana_user", "password": pw})).status, 403)   # header
        h = {"X-Market": "1"}
        for _ in range(market_web.LOGIN_FAILS):
            self.assertEqual((await cl.post("/api/login", json={"name": "ana_user", "password": "nope"}, headers=h)).status, 401)
        self.assertEqual((await cl.post("/api/login", json={"name": "ana_user", "password": pw}, headers=h)).status, 429)
        self.ctx.fails.clear()
        r = await cl.post("/api/login", json={"name": "Ana_User", "password": f" {pw} "}, headers=h)
        self.assertEqual(r.status, 200)
        self.assertEqual((await cl.get("/api/me")).status, 200)
        self.assertEqual((await cl.post("/api/logout", headers=h)).status, 200)
        self.assertEqual((await cl.get("/api/me")).status, 401)

    async def test_static_files_only(self):
        self.assertEqual((await self.client.get("/style.css")).status, 200)
        self.assertEqual((await self.client.get("/market_core.py")).status, 404)
        self.assertEqual((await self.client.get("/..%2Fmain.py")).status, 404)


if __name__ == "__main__":
    unittest.main()
