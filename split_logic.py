"""Pure logic for loot splits sent by the Desync Management Dashboard (no Discord imports, so it can be unit-tested).

The dashboard posts a message through a channel webhook with a `split.json` attachment:

    {
      "type": "desync-split", "version": 1,
      "key": "<dashboard install id>-<split id>",      # same key when an edited split is sent again
      "note": "Example dungeon", "taxPct": 20, "loot": 7500000, "silver": 700000, "map": 450000,   # map: optional, display only
      "parts":   [{"name": "Main split", "perPlayer": 900000, "players": [PLAYER, ...]}, ...],
      "payouts": [{"name": "curryman", "username": "currymanrust", "id": "123..." | null, "amount": 1800000}, ...],
      "contentType": "pve" | "pvp" | "ava" | "",        # optional: which #split channel gets the post (ava = Avalonian
                                                        # dungeons: own channel, its silver counts as PVE pending)
      "title": "AVA #2 - AFTER RESET - 12/1",           # optional: post text + thread name (falls back to note)
      "breakdown": "**Loot split** Loot 12,800,000 ..."  # optional: the dashboard's summary, posted in the thread
    }

PLAYER = {"name": display name, "username": Discord username or "", "id": Discord user id or null}.
`payouts` is what gets credited (each player's total for the whole split); `parts` is only for display.
"""
import json

CONTENT_TYPES = ("pve", "pvp", "ava")
LEDGER_CONTENT = {"pve": "pve", "pvp": "pvp", "ava": "pve"}   # owner's choice: AVA silver is PVE pending (/lootsold pve)
LABEL = {"pve": "PVE", "pvp": "PVP", "ava": "AVA"}
SPLIT_TYPE = "desync-split"
MAX_PLAYERS = 300
MAX_AMOUNT = 2_000_000_000          # balances.balance is a PostgreSQL INTEGER


def _player(p):
    if not isinstance(p, dict):
        raise ValueError("player entries must be objects")
    name = str(p.get("name") or "").strip()[:80]
    username = str(p.get("username") or "").strip().lstrip("@").lower()[:32]
    pid = p.get("id")
    pid = str(pid).strip() if pid not in (None, "") else ""
    if pid and not (pid.isdigit() and 17 <= len(pid) <= 20):
        raise ValueError(f"bad Discord id for {name or username}")
    if not (name or username or pid):
        raise ValueError("a player has no name, username or id")
    return {"name": name or username or pid, "username": username, "id": int(pid) if pid else None}


def _amount(v):
    try:
        a = int(round(float(v)))
    except (TypeError, ValueError):
        raise ValueError(f"bad amount {v!r}")
    if a < 0 or a > MAX_AMOUNT:
        raise ValueError(f"amount out of range: {a}")
    return a


def parse_payload(raw):
    """bytes / str / dict -> validated split dict. Raises ValueError with a readable reason."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    d = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(d, dict) or d.get("type") != SPLIT_TYPE:
        raise ValueError("not a dashboard split")
    if int(d.get("version") or 0) != 1:
        raise ValueError(f"unsupported split version {d.get('version')!r}: update the bot")
    key = str(d.get("key") or "").strip()
    if not key or len(key) > 100:
        raise ValueError("missing split key")
    payouts = []
    for p in d.get("payouts") or []:
        q = _player(p)
        q["amount"] = _amount(p.get("amount"))
        if q["amount"] > 0:
            payouts.append(q)
    if not payouts:
        raise ValueError("nobody gets anything in this split")
    if len(payouts) > MAX_PLAYERS:
        raise ValueError("too many players")
    parts = []
    for part in d.get("parts") or []:
        if not isinstance(part, dict):
            continue
        parts.append({"name": str(part.get("name") or "Split")[:60], "perPlayer": _amount(part.get("perPlayer") or 0),
                      "players": [_player(p) for p in (part.get("players") or [])][:MAX_PLAYERS]})
    note = str(d.get("note") or "").strip()[:120]
    ctype = str(d.get("contentType") or "").strip().lower()
    return {"type": SPLIT_TYPE, "version": 1, "key": key, "note": note,   # type/version kept: the bot stores and re-reads it "taxPct": d.get("taxPct"),
            "loot": _amount(d.get("loot") or 0), "silver": _amount(d.get("silver") or 0), "map": _amount(d.get("map") or 0),
            "parts": parts, "payouts": payouts,
            "contentType": ctype if ctype in CONTENT_TYPES else "",
            "title": (" ".join(str(d.get("title") or "").split()) or note or "Loot split")[:100],
            "breakdown": str(d.get("breakdown") or "")[:6000]}


def _norm(s):
    return str(s or "").strip().lower()


def match_member(player, members):
    """Find the Discord member for a dashboard player: by id, then by username (exact), then by an unambiguous
    server nickname / display name. members = iterable of objects with id, name, nick, global_name, display_name."""
    members = list(members)
    if player.get("id"):
        for m in members:
            if m.id == player["id"]:
                return m
    if player.get("username"):
        for m in members:
            if _norm(m.name) == player["username"]:
                return m
    name = _norm(player.get("name"))
    if name:
        hits = [m for m in members if name in {_norm(getattr(m, a, None)) for a in ("nick", "global_name", "display_name", "name")}]
        if len(hits) == 1:
            return hits[0]
    return None


def resolve_payouts(payouts, members):
    """-> ({member_id: amount}, {member_id: member}, [unresolved player names]). The same member listed twice is summed."""
    members = list(members)
    amounts, who, missing = {}, {}, []
    for p in payouts:
        m = match_member(p, members)
        if m is None:
            missing.append(p["name"] + (f" (@{p['username']})" if p.get("username") else ""))
            continue
        amounts[m.id] = amounts.get(m.id, 0) + p["amount"]
        who[m.id] = m
    return amounts, who, missing


def post_text(title, payouts, members):
    """The main post in the #split channel: the content title, a blank line, then everyone who gets paid
    (<@id> for members found, plain name for anyone not found)."""
    members = list(members)
    seen, tags = set(), []
    for p in payouts:
        m = match_member(p, members)
        tag = f"<@{m.id}>" if m is not None else p["name"]
        if tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return f"{title}\n\n" + " ".join(tags)


def compute_changes(new, old):
    """new / old = {user_id: amount}. -> [(user_id, old_amount, new_amount, delta)] for everyone whose amount changes,
    biggest increase first. A player dropped from an edited split goes to 0 (negative delta)."""
    out = []
    for uid in set(new) | set(old):
        a, b = old.get(uid, 0), new.get(uid, 0)
        if a != b:
            out.append((uid, a, b, b - a))
    return sorted(out, key=lambda c: (-c[3], c[0]))


def chunk_lines(lines, limit=2000):
    """Join lines into messages no longer than `limit` characters (a single over-long line is cut)."""
    out, cur = [], ""
    for line in lines:
        line = line if len(line) <= limit else line[: limit - 1] + "…"
        if cur and len(cur) + 1 + len(line) > limit:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out


def fmt(n):
    return f"{int(n):,}"
