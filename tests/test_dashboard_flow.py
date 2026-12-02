"""End-to-end test of dashboard_splits with a fake Discord and a fake database (needs discord.py installed; skipped otherwise).
Covers: webhook message -> preview, MR check, Confirm credits balances + posts mentions, re-sending an edited split credits
only the difference, an old preview can't be confirmed after a newer one, Cancel."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    import discord  # noqa: F401
    import dashboard_splits as ds
except ImportError:  # pragma: no cover
    ds = None


class FakeConn:
    def __init__(self, db):
        self.db = db

    async def execute(self, sql, *a):
        s = " ".join(sql.split())
        d = self.db
        if s.startswith("CREATE TABLE"):
            return
        if s.startswith("INSERT INTO dashboard_splits"):
            d["splits"].setdefault(a[0], {})
            d["splits"][a[0]].update(note=a[1], last_message_id=a[2])
        elif s.startswith("INSERT INTO balances"):
            d["bal"][a[0]] = d["bal"].get(a[0], 0) + a[2]
        elif s.startswith("UPDATE balances"):
            d["bal"][a[0]] = d["bal"].get(a[0], 0) + a[1]
        elif s.startswith("INSERT INTO dashboard_split_credits"):
            d["credits"][(a[0], a[1])] = a[2]
        elif s.startswith("DELETE FROM dashboard_split_credits"):
            d["credits"].pop((a[0], a[1]), None)
        elif s.startswith("UPDATE dashboard_splits SET credited_at"):
            d["splits"][a[0]]["credited_by"] = a[1]
        else:
            raise AssertionError("unexpected SQL: " + s)

    async def fetch(self, sql, *a):
        return [{"user_id": u, "amount": v} for (k, u), v in self.db["credits"].items() if k == a[0]]

    async def fetchrow(self, sql, *a):
        r = self.db["splits"].get(a[0])
        return {"last_message_id": r["last_message_id"]} if r else None

    async def fetchval(self, sql, *a):
        return self.db["bal"].get(a[0])

    def transaction(self):
        return Ctx(None)


class Ctx:
    def __init__(self, v):
        self.v = v

    async def __aenter__(self):
        return self.v

    async def __aexit__(self, *e):
        return False


class FakePool:
    def __init__(self):
        self.db = {"splits": {}, "credits": {}, "bal": {}}

    def acquire(self):
        return Ctx(FakeConn(self.db))


def member(i, name, nick=None):
    return NS(id=i, name=name, nick=nick, global_name=None, display_name=nick or name, mention=f"<@{i}>", roles=[])


ANA, BOB, CY = member(1, "ana_user", "Ana"), member(2, "bob_user", "Bob"), member(3, "cy_user")


class FakeAttachment:
    filename, size = "split.json", 100

    def __init__(self, data):
        self.data = data

    async def read(self):
        return self.data


class FakeChannel:
    def __init__(self):
        self.messages, self.id = {}, 50

    async def fetch_message(self, mid):
        if mid not in self.messages:
            raise discord.NotFound(NS(status=404, reason="nf"), "gone")
        return self.messages[mid]


class FakeGuild:
    members = [ANA, BOB, CY]

    async def fetch_member(self, i):
        raise discord.NotFound(NS(status=404, reason="nf"), "no")

    async def query_members(self, query, limit):
        return []


class FakeMessage:
    def __init__(self, mid, channel, guild, payload=None, webhook=True):
        self.id, self.channel, self.guild = mid, channel, guild
        self.webhook_id = 99 if webhook else None
        self.attachments = [FakeAttachment(json.dumps(payload).encode())] if payload else []
        self.replies, self.embeds, self.reference = [], [], None
        channel.messages[mid] = self

    async def reply(self, content=None, embed=None, view=None, mention_author=False):
        r = FakeMessage(self.id + 1000, self.channel, self.guild, webhook=False)
        r.content, r.embeds, r.view = content, [embed] if embed else [], view
        r.reference = NS(message_id=self.id)
        self.replies.append(r)
        return r

    async def edit(self, embed=None, view=None):
        self.embeds, self.view = [embed] if embed else self.embeds, view


class FakeInteraction:
    def __init__(self, message, user, mr=True):
        self.message, self.user, self.channel, self.guild = message, user, message.channel, message.guild
        self.user.roles = [NS(name="MR")] if mr else []
        self.sent, self.ephemeral = [], []
        self.response = NS(defer=self._defer, send_message=self._send, edit_message=self._edit)
        self.followup = NS(send=self._follow)

    async def _defer(self):
        pass

    async def _send(self, text, ephemeral=False):
        self.ephemeral.append(text)

    async def _edit(self, embed=None, view=None):
        await self.message.edit(embed=embed, view=view)

    async def _follow(self, text, ephemeral=False, allowed_mentions=None):
        (self.ephemeral if ephemeral else self.sent).append(text)


def split(key="inst-7", payouts=None):
    payouts = payouts or [{"name": "Ana", "username": "ana_user", "amount": 1800000},
                          {"name": "Bob", "username": "bob_user", "amount": 900000},
                          {"name": "Ghost", "username": "ghost_1", "amount": 5}]
    return {"type": "desync-split", "version": 1, "key": key, "note": "Dungeon", "taxPct": 20, "loot": 1, "silver": 0,
            "parts": [{"name": "Main split", "perPlayer": 900000,
                       "players": [{"name": p["name"], "username": p["username"]} for p in payouts]}],
            "payouts": payouts}


@unittest.skipIf(ds is None, "discord.py not installed")
class DashboardFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool, self.reports = FakePool(), []

        async def report():
            self.reports.append(1)
        ds._ctx.clear()
        bot = NS(add_view=lambda v: None, add_listener=lambda f, n: None)
        await ds.setup(bot, lambda: self.pool, lambda i: any(r.name == "MR" for r in i.user.roles),
                       lambda u: getattr(u, "nick", None) or u.name, report)
        self.ch, self.guild = FakeChannel(), FakeGuild()

    async def test_full_flow(self):
        src = FakeMessage(10, self.ch, self.guild, split())
        await ds.on_message(src)
        prev = src.replies[0]
        self.assertIsNotNone(prev.view)
        emb = prev.embeds[0].to_dict()
        self.assertIn("Ana, Bob, Ghost ⚠", emb["description"])
        self.assertIn("2,700,000 silver", emb["fields"][0]["value"])
        self.assertIn("ghost_1", emb["fields"][1]["value"])
        # not MR -> refused, nothing credited
        i = FakeInteraction(prev, CY, mr=False)
        await ds.confirm(i)
        self.assertEqual(i.ephemeral, ["❌ MR only."])
        self.assertEqual(self.pool.db["bal"], {})
        # MR confirms -> balances + mentions + report
        i = FakeInteraction(prev, CY)
        await ds.confirm(i)
        self.assertEqual(self.pool.db["bal"], {1: 1800000, 2: 900000})
        self.assertIsNone(prev.view)
        self.assertIn("Main split — <@1> <@2> — 900,000", i.sent[0])
        self.assertIn("Not credited (not found): Ghost (@ghost_1)", i.sent[0])
        self.assertEqual(len(self.reports), 1)
        # confirming the same preview again changes nothing
        i = FakeInteraction(prev, CY)
        await ds.confirm(i)
        self.assertEqual(self.pool.db["bal"], {1: 1800000, 2: 900000})
        self.assertIn("already credited", i.sent[0])
        # edited split sent again: Bob removed, Ana +200k, Cy added -> only the difference
        src2 = FakeMessage(20, self.ch, self.guild, split(payouts=[{"name": "Ana", "username": "ana_user", "amount": 2000000},
                                                                   {"name": "cy", "username": "cy_user", "amount": 300000}]))
        await ds.on_message(src2)
        prev2 = src2.replies[0]
        self.assertIn("Already credited before", prev2.embeds[0].description)
        # the OLD preview can no longer be confirmed
        i = FakeInteraction(prev, CY)
        await ds.confirm(i)
        self.assertIn("newer version", i.ephemeral[0])
        i = FakeInteraction(prev2, CY)
        await ds.confirm(i)
        self.assertEqual(self.pool.db["bal"], {1: 2000000, 2: 0, 3: 300000})
        self.assertEqual({k[1]: v for k, v in self.pool.db["credits"].items()}, {1: 2000000, 3: 300000})
        self.assertTrue(any("<@2> −900,000" in s for s in i.sent), i.sent)
        # same split once more, unchanged -> "nothing changed", no buttons
        src3 = FakeMessage(30, self.ch, self.guild, split(payouts=[{"name": "Ana", "username": "ana_user", "amount": 2000000},
                                                                   {"name": "cy", "username": "cy_user", "amount": 300000}]))
        await ds.on_message(src3)
        self.assertIn("Nothing changed", src3.replies[0].content)

    async def test_ignored_and_cancel(self):
        await ds.on_message(FakeMessage(40, self.ch, self.guild, split(), webhook=False))     # a person, not the webhook
        bad = FakeMessage(41, self.ch, self.guild, {"type": "desync-split", "version": 1, "key": "k", "payouts": []})
        await ds.on_message(bad)
        self.assertIn("Couldn't read this split", bad.replies[0].content)
        src = FakeMessage(42, self.ch, self.guild, split(key="other"))
        await ds.on_message(src)
        i = FakeInteraction(src.replies[0], CY)
        await ds.cancel(i)
        self.assertIsNone(src.replies[0].view)
        self.assertIn("Not credited (cancelled", src.replies[0].embeds[0].footer.text)
        self.assertEqual(self.pool.db["bal"], {})


if __name__ == "__main__":
    unittest.main()
