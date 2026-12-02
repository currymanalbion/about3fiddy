"""Tests for split_logic.py (no Discord or database needed):  python -m unittest discover -s tests -v"""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as M

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from split_logic import chunk_lines, compute_changes, match_member, parse_payload, post_text, resolve_payouts  # noqa: E402


def payload(**kw):
    d = {"type": "desync-split", "version": 1, "key": "abc-12", "note": "Example", "taxPct": 20, "loot": 7500000, "silver": 700000,
         "parts": [{"name": "Main split", "perPlayer": 900000, "players": [{"name": "curryman", "username": "currymanrust", "id": None}]}],
         "payouts": [{"name": "curryman", "username": "currymanrust", "id": None, "amount": 1800000},
                     {"name": "ooliba", "username": "ooliba", "id": "111111111111111111", "amount": 900000.4}]}
    d.update(kw)
    return json.dumps(d).encode()


MEMBERS = [M(id=1, name="currymanrust", nick=None, global_name="curryman", display_name="curryman"),
           M(id=111111111111111111, name="other", nick="Ooli", global_name=None, display_name="Ooli"),
           M(id=3, name="amerrr2066", nick="20sexy", global_name=None, display_name="20sexy"),
           M(id=4, name="twin_a", nick="Twin", global_name=None, display_name="Twin"),
           M(id=5, name="twin_b", nick="Twin", global_name=None, display_name="Twin")]


class SplitLogicTest(unittest.TestCase):
    def test_parse(self):
        s = parse_payload(payload())
        self.assertEqual(s["key"], "abc-12")
        self.assertEqual([(p["name"], p["amount"], p["id"]) for p in s["payouts"]],
                         [("curryman", 1800000, None), ("ooliba", 900000, 111111111111111111)])
        self.assertEqual(s["parts"][0]["players"][0]["username"], "currymanrust")
        for bad in (b"{}", payload(type="x"), payload(version=2), payload(key=""), payload(payouts=[]),
                    payload(payouts=[{"name": "a", "amount": -5}]), payload(payouts=[{"name": "a", "id": "12", "amount": 5}])):
            with self.assertRaises(ValueError):
                parse_payload(bad)
        # players with 0 are dropped
        self.assertEqual(len(parse_payload(payload(payouts=[{"name": "a", "amount": 0}, {"name": "b", "amount": 5}]))["payouts"]), 1)

    def test_match_member(self):
        self.assertEqual(match_member({"id": None, "username": "currymanrust", "name": "x"}, MEMBERS).id, 1)      # username
        self.assertEqual(match_member({"id": 111111111111111111, "username": "", "name": "x"}, MEMBERS).id, 111111111111111111)  # id
        self.assertEqual(match_member({"id": None, "username": "", "name": "20SEXY"}, MEMBERS).id, 3)           # nickname
        self.assertIsNone(match_member({"id": None, "username": "", "name": "Twin"}, MEMBERS))                   # ambiguous
        self.assertIsNone(match_member({"id": None, "username": "nobody", "name": ""}, MEMBERS))

    def test_resolve_and_changes(self):
        s = parse_payload(payload(payouts=[{"name": "curryman", "username": "currymanrust", "amount": 100},
                                           {"name": "curry again", "username": "currymanrust", "amount": 50},
                                           {"name": "ghost", "username": "ghost_1", "amount": 7}]))
        amounts, who, missing = resolve_payouts(s["payouts"], MEMBERS)
        self.assertEqual(amounts, {1: 150})
        self.assertEqual(missing, ["ghost (@ghost_1)"])
        # first credit, then an edited split: +/− only the difference, a removed player goes to 0
        self.assertEqual(compute_changes({1: 150, 3: 10}, {}), [(1, 0, 150, 150), (3, 0, 10, 10)])
        self.assertEqual(compute_changes({1: 200}, {1: 150, 3: 10}), [(1, 150, 200, 50), (3, 10, 0, -10)])
        self.assertEqual(compute_changes({1: 150}, {1: 150}), [])

    def test_chunk_lines(self):
        out = chunk_lines(["a" * 1500, "b" * 600, "c" * 10], limit=2000)
        self.assertEqual([len(x) for x in out], [1500, 611])
        self.assertTrue(all(len(x) <= 2000 for x in chunk_lines(["x" * 5000])))

    def test_content_type_title_and_post(self):
        s = parse_payload(payload(contentType="PVP", title="  AVA #2 -  AFTER RESET ", breakdown="**Loot split**"))
        self.assertEqual((s["contentType"], s["title"], s["breakdown"]), ("pvp", "AVA #2 - AFTER RESET", "**Loot split**"))
        s = parse_payload(payload(contentType="AVA", map=450000))
        self.assertEqual((s["contentType"], s["map"]), ("ava", 450000))             # Avalonian dungeons: own channel
        s = parse_payload(payload(contentType="gvg"))
        self.assertEqual((s["contentType"], s["title"], s["map"]), ("", "Example", 0))   # unknown type ignored, title falls back to note
        self.assertEqual(parse_payload(json.dumps(s))["payouts"], s["payouts"])      # what the bot stores reads back the same
        self.assertEqual(post_text("AVA", s["payouts"] + [{"name": "Ghost", "username": "", "id": None, "amount": 1}], MEMBERS),
                         "AVA\n\n<@1> <@111111111111111111> Ghost")


if __name__ == "__main__":
    unittest.main()
