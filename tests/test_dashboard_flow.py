"""End-to-end test of dashboard_splits with a fake Discord and a real throwaway PostgreSQL (see pgtest.py; skipped without it
or without discord.py).
Covers: PVE split -> main post (title + mentions) in the PVE #split channel + thread with pictures, breakdown and preview;
MR check; Confirm credits balances (PVE silver pending until /lootsold); re-sending an edited split reuses the post/thread and
credits only the difference; an old preview can't be confirmed; Undo credit; no content type -> reply preview, payable now;
bad payloads; Cancel."""
import itertools
import json
import unittest
from types import SimpleNamespace as NS

import pgtest

try:
    import discord  # noqa: F401
    import dashboard_splits as ds
except ImportError:  # pragma: no cover
    ds = None

IDS = itertools.count(1000)
PVE_CH = 500
AVA_CH = 600


def member(i, name, nick=None):
    return NS(id=i, name=name, nick=nick, global_name=None, display_name=nick or name, mention=f"<@{i}>", roles=[], bot=False)


ANA, BOB, CY = member(1, "ana_user", "Ana"), member(2, "bob_user", "Bob"), member(3, "cy_user")


class FakeAttachment:
    def __init__(self, filename, data, content_type):
        self.filename, self.data, self.content_type, self.size = filename, data, content_type, len(data)

    async def read(self):
        return self.data

    async def to_file(self):
        return NS(filename=self.filename)


class FakeChannel:
    def __init__(self, guild, cid):
        self.guild, self.id, self.messages = guild, cid, {}
        self.mention = f"<#{cid}>"
        guild.channels[cid] = self

    async def fetch_message(self, mid):
        if mid not in self.messages:
            raise discord.NotFound(NS(status=404, reason="nf"), "gone")
        return self.messages[mid]

    async def send(self, content=None, embed=None, view=None, files=None, allowed_mentions=None):
        m = FakeMessage(next(IDS), self, self.guild, webhook=False)
        m.content, m.embeds, m.view, m.files, m.allowed = content, [embed] if embed else [], view, files or [], allowed_mentions
        return m


class FakeThread(FakeChannel):
    archived = False

    def __init__(self, guild, name):
        super().__init__(guild, next(IDS))
        self.name = name


class FakeGuild:
    members = [ANA, BOB, CY]

    def __init__(self):
        self.channels = {}

    def get_channel_or_thread(self, cid):
        return self.channels.get(cid)

    async def fetch_channel(self, cid):
        raise discord.NotFound(NS(status=404, reason="nf"), "no")

    async def fetch_member(self, i):
        raise discord.NotFound(NS(status=404, reason="nf"), "no")

    async def query_members(self, query, limit):
        return []


class FakeMessage:
    def __init__(self, mid, channel, guild, payload=None, webhook=True, pictures=0):
        self.id, self.channel, self.guild = mid, channel, guild
        self.webhook_id = 99 if webhook else None
        self.attachments = [FakeAttachment("split.json", json.dumps(payload).encode(), "application/json")] if payload else []
        self.attachments += [FakeAttachment(f"loot{i}.jpg", b"x", "image/jpeg") for i in range(pictures)]
        self.replies, self.embeds, self.view, self.content, self.thread = [], [], None, None, None
        channel.messages[mid] = self

    @property
    def components(self):
        return [1] if self.view else []

    async def reply(self, content=None, embed=None, view=None, mention_author=False):
        r = await self.channel.send(content, embed=embed, view=view)
        self.replies.append(r)
        return r

    async def edit(self, content=None, embed=None, view=None, allowed_mentions=None):
        if content is not None:
            self.content = content
        self.embeds, self.view = [embed] if embed else self.embeds, view

    async def create_thread(self, name):
        self.thread = FakeThread(self.guild, name)
        return self.thread


class FakeInteraction:
    def __init__(self, message, user, mr=True):
        self.message, self.user, self.channel, self.guild = message, user, message.channel, message.guild
        self.user.roles = [NS(name="MR")] if mr else []
        self.sent, self.ephemeral = [], []
        self.response = NS(defer=self._defer, send_message=self._send, edit_message=self._edit)
        self.followup = NS(send=self._follow)
        self.deferred = False

    def _answer(self):
        # like Discord: one direct answer per click (after defer, only followup / edit_original_response work)
        if self.deferred:
            raise AssertionError("interaction already answered (deferred)")

    async def _defer(self, ephemeral=False, thinking=False):
        self._answer()
        self.deferred = True

    async def edit_original_response(self, content=None, view=None):
        assert self.deferred, "edit_original_response before defer"
        self.edited = content

    async def _send(self, text, ephemeral=False, view=None):
        self._answer()
        self.ephemeral.append(text)
        self.prompt_view = view

    async def _edit(self, content=None, embed=None, view=None):
        self._answer()
        if content is not None:
            self.edited = content
            return
        await self.message.edit(embed=embed, view=view)

    async def _follow(self, text, ephemeral=False, allowed_mentions=None, view=None, wait=False):
        (self.ephemeral if ephemeral else self.sent).append(text)
        if ephemeral:
            self.prompt_view = view
        if not ephemeral:   # a real public message in the channel (Confirm's result carries Undo credit)
            return await self.channel.send(text, view=view, allowed_mentions=allowed_mentions)


def split(key="inst-7", payouts=None, ctype="pve"):
    payouts = payouts or [{"name": "Ana", "username": "ana_user", "amount": 1800000},
                          {"name": "Bob", "username": "bob_user", "amount": 900000},
                          {"name": "Ghost", "username": "ghost_1", "amount": 5}]
    return {"type": "desync-split", "version": 1, "key": key, "note": "AVA #2 - 12/1", "taxPct": 20, "loot": 1, "silver": 0,
            "contentType": ctype, "title": "AVA #2 - AFTER RESET - 12/1",
            "breakdown": "**Loot split**\nLoot 12,800,000 − 20% processing fee = 10,240,000",
            "parts": [{"name": "Main split", "perPlayer": 900000,
                       "players": [{"name": p["name"], "username": p["username"]} for p in payouts]}],
            "payouts": payouts}


@unittest.skipIf(ds is None, "discord.py not installed")
@unittest.skipIf(*pgtest.SKIP)
class DashboardFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool, self.reports = await pgtest.fresh_pool(), []

        async def report():
            self.reports.append(1)
        ds._ctx.clear()
        ds.CONTENT_CHANNELS.update(pve=PVE_CH, pvp=0, ava=AVA_CH)
        bot = NS(add_view=lambda v: None, add_listener=lambda f, n: None)
        await ds.setup(bot, lambda: self.pool, lambda i: any(r.name == "MR" for r in i.user.roles),
                       lambda u: getattr(u, "nick", None) or u.name, report)
        self.guild = FakeGuild()
        self.inbox, self.pve = FakeChannel(self.guild, 50), FakeChannel(self.guild, PVE_CH)
        self.ava = FakeChannel(self.guild, AVA_CH)

    async def asyncTearDown(self):
        await self.pool.close()

    async def bal(self):
        return await pgtest.balances(self.pool)

    async def credits(self, key=None):
        async with self.pool.acquire() as c:
            rows = await c.fetch("SELECT split_key, user_id, amount FROM dashboard_split_credits")
        return {r["user_id"]: r["amount"] for r in rows if key is None or r["split_key"] == key}

    def thread_msgs(self, thread):
        return sorted(thread.messages.values(), key=lambda m: m.id)

    async def test_post_thread_flow(self):
        src = FakeMessage(10, self.inbox, self.guild, split(), pictures=2)
        await ds.on_message(src)
        # main post in the PVE #split channel: title, blank line, mentions (unknown player as plain name), pings on
        post = next(iter(self.pve.messages.values()))
        self.assertEqual(post.content, "AVA #2 - AFTER RESET - 12/1\n\n<@1> <@2> Ghost")
        self.assertTrue(post.allowed.users)
        thread = post.thread
        self.assertEqual(thread.name, "AVA #2 - AFTER RESET - 12/1")
        pics, text, prev = self.thread_msgs(thread)
        self.assertEqual([f.filename for f in pics.files], ["loot0.jpg", "loot1.jpg"])
        self.assertTrue(text.content.startswith("**Loot split**\nLoot 12,800,000"))
        self.assertIsNotNone(prev.view)
        emb = prev.embeds[0].to_dict()
        self.assertIn("Ana, Bob, Ghost ⚠", emb["description"])
        self.assertIn("2,700,000 silver", emb["fields"][0]["value"])
        self.assertIn(thread.mention, src.replies[0].content)          # inbox: link to the thread
        # not MR -> refused, nothing credited
        i = FakeInteraction(prev, CY, mr=False)
        await ds.confirm(i)
        self.assertEqual(i.ephemeral, ["❌ MR only."])
        self.assertEqual(await self.bal(), {})
        # MR confirms -> balances (PVE: pending until /lootsold pve) + "Added" line + report
        i = FakeInteraction(prev, CY)
        await ds.confirm(i)
        self.assertEqual(await self.bal(), {1: 1800000, 2: 900000})
        self.assertEqual(await pgtest.pending(self.pool), {(1, "pve"): 1800000, (2, "pve"): 900000})
        self.assertIsNone(prev.view)
        self.assertIn("✅ Added **2,700,000** silver to **2** users!", i.sent[0])
        self.assertNotIn("Main split —", i.sent[0])
        self.assertIn("Not credited (not found): Ghost (@ghost_1)", i.sent[0])
        self.assertEqual(len(self.reports), 1)
        async with self.pool.acquire() as c:
            h = await c.fetchrow("SELECT kind, content, reason, actor_name FROM balance_history WHERE user_id = 1")
        self.assertEqual(tuple(h), ("split", "pve", "AVA #2 - AFTER RESET - 12/1", "cy_user"))
        # same preview again changes nothing
        i = FakeInteraction(prev, CY)
        await ds.confirm(i)
        self.assertEqual(await self.bal(), {1: 1800000, 2: 900000})
        self.assertIn("already credited", i.sent[0])
        # edited split: Bob out, Ana +200k, Cy in -> same post (mentions edited) + same thread, only the difference
        edited = [{"name": "Ana", "username": "ana_user", "amount": 2000000}, {"name": "cy", "username": "cy_user", "amount": 300000}]
        src2 = FakeMessage(20, self.inbox, self.guild, split(payouts=edited))
        await ds.on_message(src2)
        self.assertEqual(len(self.pve.messages), 1)                    # no second post
        self.assertEqual(post.content, "AVA #2 - AFTER RESET - 12/1\n\n<@1> <@3>")
        prev2 = self.thread_msgs(thread)[-1]
        self.assertIn("Already credited before", prev2.embeds[0].description)
        # the OLD preview can no longer be confirmed
        i = FakeInteraction(prev, CY)
        await ds.confirm(i)
        self.assertIn("newer version", i.ephemeral[0])
        i = FakeInteraction(prev2, CY)
        await ds.confirm(i)
        self.assertEqual(await self.bal(), {1: 2000000, 2: 0, 3: 300000})
        self.assertEqual(await self.credits(), {1: 2000000, 3: 300000})
        self.assertEqual(await pgtest.pending(self.pool), {(1, "pve"): 2000000, (3, "pve"): 300000})
        self.assertTrue(any("<@2> −900,000" in s for s in i.sent), i.sent)
        # unchanged once more -> "nothing changed"
        src3 = FakeMessage(30, self.inbox, self.guild, split(payouts=edited))
        await ds.on_message(src3)
        self.assertIn("Nothing changed", src3.replies[0].content)

    async def test_undo_wrong_list_then_resend(self):
        # the completely wrong list is sent and confirmed
        await ds.on_message(FakeMessage(80, self.inbox, self.guild, split(key="u")))
        thread = next(iter(self.pve.messages.values())).thread
        prev = self.thread_msgs(thread)[-1]
        await ds.confirm(FakeInteraction(prev, CY))
        result = self.thread_msgs(thread)[-1]
        self.assertTrue(result.content.startswith("✅ Added") and result.view is not None)   # carries Undo credit
        self.assertEqual(await self.bal(), {1: 1800000, 2: 900000})
        async with self.pool.acquire() as c:                          # Bob already spent most of it
            await c.execute("UPDATE balances SET balance = 100000 WHERE user_id = 2")
        # not MR -> refused
        i = FakeInteraction(result, CY, mr=False)
        await ds.undo(i)
        self.assertEqual(i.ephemeral, ["❌ MR only."])
        # MR -> private "are you sure?" with the amounts; nothing changed yet
        i = FakeInteraction(result, CY)
        await ds.undo(i)
        self.assertIn("Take back **2,700,000** silver from **2** users", i.ephemeral[0])
        self.assertIsNotNone(i.prompt_view)
        self.assertEqual(await self.bal(), {1: 1800000, 2: 100000})
        # Yes -> everything taken back (never below 0), split reset, button gone, note in the thread, report refreshed
        yes = FakeInteraction(result, CY)
        await ds.do_undo(yes, "u", result.id)
        self.assertTrue(yes.deferred)                                 # answered Discord before the slow part
        self.assertEqual(yes.edited, "↩️ Done.")
        self.assertEqual(await self.bal(), {1: 0, 2: 0})
        self.assertEqual(await self.credits("u"), {})
        self.assertEqual(await pgtest.pending(self.pool), {})
        self.assertIsNone(result.view)
        note = self.thread_msgs(thread)[-1].content
        self.assertIn("Undid this split", note)
        self.assertIn("took back **1,900,000** silver", note)
        self.assertIn("<@2> only had 100,000 of the 900,000", note)
        self.assertEqual(len(self.reports), 2)
        # pressing Yes again (or Undo on the old message) does nothing
        again = FakeInteraction(result, CY)
        await ds.do_undo(again, "u", result.id)
        self.assertIn("Already undone", again.edited)
        i = FakeInteraction(result, CY)
        await ds.undo(i)
        self.assertIn("Nothing to undo", i.ephemeral[0])
        # the old preview can't be confirmed any more
        i = FakeInteraction(prev, CY)
        await ds.confirm(i)
        self.assertIn("newer version", i.ephemeral[0])
        self.assertEqual(await self.bal(), {1: 0, 2: 0})
        # the corrected list is sent: same post/thread, credited from scratch
        await ds.on_message(FakeMessage(81, self.inbox, self.guild, split(key="u", payouts=[{"name": "cy", "username": "cy_user", "amount": 500000}])))
        self.assertEqual(len(self.pve.messages), 1)
        prev2 = self.thread_msgs(thread)[-1]
        self.assertNotIn("Already credited before", prev2.embeds[0].description)
        i = FakeInteraction(prev2, CY)
        await ds.confirm(i)
        self.assertEqual(await self.bal(), {1: 0, 2: 0, 3: 500000})
        self.assertIn("✅ Added **500,000** silver to **1** users!", i.sent[0])

    async def test_replaced_preview_loses_buttons(self):
        src = FakeMessage(60, self.inbox, self.guild, split(key="k2"))
        await ds.on_message(src)
        thread = next(iter(self.pve.messages.values())).thread
        first = self.thread_msgs(thread)[-1]
        await ds.on_message(FakeMessage(61, self.inbox, self.guild, split(key="k2", payouts=[{"name": "Ana", "username": "ana_user", "amount": 5}])))
        self.assertIsNone(first.view)
        self.assertIn("Replaced", first.embeds[0].footer.text)

    async def test_no_type_replies_and_cancel(self):
        await ds.on_message(FakeMessage(40, self.inbox, self.guild, split(), webhook=False))     # a person, not the webhook
        bad = FakeMessage(41, self.inbox, self.guild, {"type": "desync-split", "version": 1, "key": "k", "payouts": []})
        await ds.on_message(bad)
        self.assertIn("Couldn't read this split", bad.replies[0].content)
        src = FakeMessage(42, self.inbox, self.guild, split(key="other", ctype=""))
        await ds.on_message(src)
        self.assertEqual(self.pve.messages, {})                        # no type -> no post
        prev = src.replies[0]
        self.assertIsNotNone(prev.view)
        i = FakeInteraction(prev, CY)
        await ds.cancel(i)
        self.assertIsNone(prev.view)
        self.assertIn("Not credited (cancelled", prev.embeds[0].footer.text)
        self.assertEqual(await self.bal(), {})
        # reply mode confirm lists the mentions (no main post pinged them); untyped = payable right away
        src = FakeMessage(43, self.inbox, self.guild, split(key="third", ctype=""))
        await ds.on_message(src)
        i = FakeInteraction(src.replies[0], CY)
        await ds.confirm(i)
        self.assertIn("Main split — <@1> <@2> — 900,000", i.sent[0])
        self.assertEqual(await pgtest.pending(self.pool), {})

    async def test_ava_posts_in_its_channel_and_counts_as_pve(self):
        src = FakeMessage(80, self.inbox, self.guild, split(key="a", ctype="ava"))
        await ds.on_message(src)
        self.assertEqual(self.pve.messages, {})                          # not the PVE channel
        post = next(iter(self.ava.messages.values()))
        self.assertTrue(post.content.startswith("AVA #2 - AFTER RESET - 12/1"))
        prev = self.thread_msgs(post.thread)[-1]
        await ds.confirm(FakeInteraction(prev, CY))
        self.assertEqual(await self.bal(), {1: 1800000, 2: 900000})
        self.assertEqual(await pgtest.pending(self.pool), {(1, "pve"): 1800000, (2, "pve"): 900000})   # PVE pending

    async def test_pvp_channel_not_set_falls_back(self):
        src = FakeMessage(70, self.inbox, self.guild, split(key="p", ctype="pvp"))
        await ds.on_message(src)
        self.assertEqual(self.pve.messages, {})
        self.assertIsNotNone(src.replies[0].view)


if __name__ == "__main__":
    unittest.main()
