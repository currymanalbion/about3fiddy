"""Every balance change goes through here: the balance, what part of it is still waiting for a loot sale (pending), and a
history line for each change.

Balances are split into:
  - payable      silver the guild bank already has (can be paid out now)
  - PVE pending  silver from PVE content credited after the last `/lootsold pve`
  - PVP pending  silver from PVP content credited after the last `/lootsold pvp`
payable = balance - PVE pending - PVP pending (never below 0).

Credits carry a content type: "pve" / "pvp" (pending until that loot is sold) or "instant" (payable right away, e.g. paying
for other services). Payouts and other removals take payable silver first; undoing / correcting a PVE or PVP credit takes
that type's pending silver first.

Tables:
  balances(user_id, username, balance BIGINT)                the existing table (balance widened from INTEGER)
  balance_pending(user_id, content 'pve'|'pvp', amount)      pending part per user and content type
  balance_history(id, user_id, username, delta, balance_after, kind, content, reason, actor_id, actor_name, created_at)
  bot_state(key, value)                                      small settings (balance report message ids, last loot sales)

All write functions take a connection inside a transaction (`async with conn.transaction():`).
"""

CONTENTS = ("pve", "pvp", "instant")
PENDING = ("pve", "pvp")
LABEL = {"pve": "PVE", "pvp": "PVP", "instant": "Instant"}


class NotEnough(Exception):
    """A removal or transfer asked for more than the player's balance."""

    def __init__(self, have):
        super().__init__(f"only has {have:,} silver")
        self.have = have


# ---------------------------------------------------------------- pure state changes (unit-tested without a database)

def normalize(balance, pending):
    """Pending can never be more than the balance: trim it (PVP first, then PVE) when it is."""
    pending = {c: max(0, int(pending.get(c, 0))) for c in PENDING}
    over = sum(pending.values()) - max(0, balance)
    for c in ("pvp", "pve"):
        if over <= 0:
            break
        cut = min(over, pending[c])
        pending[c] -= cut
        over -= cut
    return pending


def payable(balance, pending):
    return max(0, balance - sum(normalize(balance, pending).values()))


def credit_state(balance, pending, amount, content):
    """-> (new balance, new pending) after crediting `amount` of `content` (pve / pvp pending, instant payable)."""
    if content not in CONTENTS:
        raise ValueError(f"unknown content type {content!r}")
    pending = normalize(balance, pending)
    if content in PENDING:
        pending[content] += amount
    return balance + amount, pending


def debit_state(balance, pending, amount, prefer=None):
    """-> (new balance, new pending, taken {payable, pve, pvp}) after removing `amount` (at most the balance).
    Default order: payable first, then PVE pending, then PVP pending. prefer='pve'/'pvp': that pending first, then payable,
    then the other pending (used when undoing / correcting a credit of that type)."""
    pending = normalize(balance, pending)
    amount = max(0, min(amount, balance))
    pools = {"payable": balance - sum(pending.values()), **pending}
    order = ["payable", "pve", "pvp"] if prefer not in PENDING else [prefer, "payable", "pvp" if prefer == "pve" else "pve"]
    taken = {"payable": 0, "pve": 0, "pvp": 0}
    left = amount
    for k in order:
        t = min(left, pools[k])
        taken[k] += t
        left -= t
    for c in PENDING:
        pending[c] -= taken[c]
    return balance - amount, pending, taken


def describe(balance, pend):
    """'(1,000,000 payable · PVE pending 1,572,000)' or '' when everything is payable."""
    pend = normalize(balance, pend)
    if not any(pend.values()):
        return ""
    parts = [f"{payable(balance, pend):,} payable"] + [f"{LABEL[c]} pending {pend[c]:,}" for c in PENDING if pend[c]]
    return "(" + " · ".join(parts) + ")"


# ---------------------------------------------------------------- database

async def ensure_schema(conn):
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS balances (
            user_id BIGINT PRIMARY KEY,
            username TEXT,
            balance BIGINT DEFAULT 0
        )""")
    # older installs made balance INTEGER (max ~2.1 billion): widen it once, values are kept
    typ = await conn.fetchval("""SELECT data_type FROM information_schema.columns
                                 WHERE table_name = 'balances' AND column_name = 'balance'""")
    if typ == "integer":
        await conn.execute("ALTER TABLE balances ALTER COLUMN balance TYPE BIGINT")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS balance_pending (
            user_id BIGINT NOT NULL,
            content TEXT NOT NULL CHECK (content IN ('pve', 'pvp')),
            amount BIGINT NOT NULL,
            PRIMARY KEY (user_id, content)
        )""")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS balance_history (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            username TEXT,
            delta BIGINT NOT NULL,
            balance_after BIGINT NOT NULL,
            kind TEXT NOT NULL,
            content TEXT,
            reason TEXT,
            actor_id BIGINT,
            actor_name TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""")
    await conn.execute("CREATE INDEX IF NOT EXISTS balance_history_user ON balance_history (user_id, id DESC)")
    await conn.execute("CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT)")


async def _lock(conn, uid, name=None):
    """Lock the player's row (created at 0 if new) -> (balance, pending)."""
    await conn.execute("INSERT INTO balances (user_id, username, balance) VALUES ($1, $2, 0) ON CONFLICT (user_id) DO NOTHING",
                       uid, name)
    bal = await conn.fetchval("SELECT balance FROM balances WHERE user_id = $1 FOR UPDATE", uid) or 0
    rows = await conn.fetch("SELECT content, amount FROM balance_pending WHERE user_id = $1", uid)
    return bal, normalize(bal, {r["content"]: r["amount"] for r in rows})


async def _write(conn, uid, name, balance, pending):
    if name:
        await conn.execute("UPDATE balances SET balance = $2, username = $3 WHERE user_id = $1", uid, balance, name)
    else:
        await conn.execute("UPDATE balances SET balance = $2 WHERE user_id = $1", uid, balance)
    for c in PENDING:
        if pending.get(c):
            await conn.execute("""INSERT INTO balance_pending (user_id, content, amount) VALUES ($1, $2, $3)
                                  ON CONFLICT (user_id, content) DO UPDATE SET amount = $3""", uid, c, pending[c])
        else:
            await conn.execute("DELETE FROM balance_pending WHERE user_id = $1 AND content = $2", uid, c)


async def _log(conn, uid, name, delta, after, kind, content=None, reason=None, actor=None):
    await conn.execute("""INSERT INTO balance_history (user_id, username, delta, balance_after, kind, content, reason, actor_id, actor_name)
                          VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)""",
                       uid, name, delta, after, kind, content, (reason or "")[:300] or None,
                       actor[0] if actor else None, actor[1] if actor else None)


async def credit(conn, uid, name, amount, content, kind, reason=None, actor=None):
    """Add silver. content = 'pve' / 'pvp' (pending until that loot is sold) or 'instant' (payable now). -> new balance."""
    bal, pend = await _lock(conn, uid, name)
    nb, np = credit_state(bal, pend, amount, content)
    await _write(conn, uid, name, nb, np)
    await _log(conn, uid, name, amount, nb, kind, content, reason, actor)
    return nb


async def debit(conn, uid, name, amount, kind, reason=None, actor=None, prefer=None, exact=False):
    """Remove silver (payable first, or `prefer`'s pending first). exact=True raises NotEnough when the balance is lower;
    otherwise it takes what there is (never below 0). -> (amount taken, new balance)."""
    bal, pend = await _lock(conn, uid, name)
    if exact and amount > bal:
        raise NotEnough(bal)
    nb, np, _ = debit_state(bal, pend, amount, prefer)
    taken = bal - nb
    await _write(conn, uid, name, nb, np)
    if taken:
        await _log(conn, uid, name, -taken, nb, kind, prefer, reason, actor)
    return taken, nb


async def set_balance(conn, uid, name, new, kind, reason=None, actor=None, content="instant"):
    """Set the balance to `new` (corrections, clears). Raising adds `content` silver; lowering takes `content`'s pending
    first (instant: payable first). -> (old, new)."""
    bal, pend = await _lock(conn, uid, name)
    if new >= bal:
        nb, np = credit_state(bal, pend, new - bal, content)
    else:
        nb, np, _ = debit_state(bal, pend, bal - new, content if content in PENDING else None)
    if new == 0:
        np = {"pve": 0, "pvp": 0}
    await _write(conn, uid, name, nb, np)
    if nb != bal:
        await _log(conn, uid, name, nb - bal, nb, kind, content if nb > bal else None, reason, actor)
    return bal, nb


async def transfer(conn, giver, giver_name, receiver, receiver_name, amount, actor=None):
    """/give: move silver between players in one step (raises NotEnough). Payable silver moves first; pending silver stays
    pending (same type) for the receiver. -> (giver's new balance, receiver's new balance)."""
    first, second = sorted([(giver, giver_name), (receiver, receiver_name)])   # same lock order everywhere: no deadlocks
    state = {}
    for uid, name in (first, second):
        state[uid] = await _lock(conn, uid, name)
    gb, gp = state[giver]
    if amount > gb:
        raise NotEnough(gb)
    nb, np, taken = debit_state(gb, gp, amount)
    await _write(conn, giver, giver_name, nb, np)
    rb, rp = state[receiver]
    for c, part in (("instant", taken["payable"]), ("pve", taken["pve"]), ("pvp", taken["pvp"])):
        if part:
            rb, rp = credit_state(rb, rp, part, c)
    await _write(conn, receiver, receiver_name, rb, rp)
    await _log(conn, giver, giver_name, -amount, nb, "give", None, f"to {receiver_name}", actor)
    await _log(conn, receiver, receiver_name, amount, rb, "give", None, f"from {giver_name}", actor)
    return nb, rb


async def breakdown(conn, uid):
    """-> {balance, payable, pve, pvp} for one player."""
    bal = await conn.fetchval("SELECT balance FROM balances WHERE user_id = $1", uid) or 0
    rows = await conn.fetch("SELECT content, amount FROM balance_pending WHERE user_id = $1", uid)
    pend = normalize(bal, {r["content"]: r["amount"] for r in rows})
    return {"balance": bal, "payable": payable(bal, pend), **pend}


async def all_breakdowns(conn):
    """Everyone with silver, richest first: [{user_id, username, balance, payable, pve, pvp}]."""
    rows = await conn.fetch("""
        SELECT b.user_id, b.username, b.balance,
               COALESCE(SUM(p.amount) FILTER (WHERE p.content = 'pve'), 0) AS pve,
               COALESCE(SUM(p.amount) FILTER (WHERE p.content = 'pvp'), 0) AS pvp
        FROM balances b LEFT JOIN balance_pending p ON p.user_id = b.user_id
        WHERE b.balance > 0
        GROUP BY b.user_id, b.username, b.balance
        ORDER BY b.balance DESC, b.username""")
    out = []
    for r in rows:
        pend = normalize(r["balance"], {"pve": r["pve"], "pvp": r["pvp"]})
        out.append({"user_id": r["user_id"], "username": r["username"], "balance": r["balance"],
                    "payable": payable(r["balance"], pend), **pend})
    return out


async def pending_totals(conn, content):
    """-> (players, silver) still pending for one content type."""
    r = await conn.fetchrow("SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total FROM balance_pending WHERE content = $1 AND amount > 0",
                            content)
    return r["n"], r["total"]


async def loot_sold(conn, content, actor=None):
    """/lootsold pve|pvp: everything of that type credited so far becomes payable. -> (players, silver)."""
    rows = await conn.fetch("""SELECT p.user_id, p.amount, b.username, b.balance FROM balance_pending p
                               JOIN balances b ON b.user_id = p.user_id
                               WHERE p.content = $1 AND p.amount > 0 FOR UPDATE OF p""", content)
    for r in rows:
        await _log(conn, r["user_id"], r["username"], 0, r["balance"], "loot sold", content,
                   f"{r['amount']:,} {LABEL[content]} silver became payable", actor)
    await conn.execute("DELETE FROM balance_pending WHERE content = $1", content)
    await set_state(conn, f"last_loot_sold_{content}", "now")
    return len(rows), sum(r["amount"] for r in rows)


async def forget(conn, ids, actor=None, reason="player left the server"):
    """/purgeleft: delete these players' balances (history keeps a line for each)."""
    rows = await conn.fetch("SELECT user_id, username, balance FROM balances WHERE user_id = ANY($1::bigint[]) FOR UPDATE", ids)
    for r in rows:
        if r["balance"]:
            await _log(conn, r["user_id"], r["username"], -r["balance"], 0, "purged", None, reason, actor)
    await conn.execute("DELETE FROM balance_pending WHERE user_id = ANY($1::bigint[])", ids)
    await conn.execute("DELETE FROM balances WHERE user_id = ANY($1::bigint[])", ids)


async def history(conn, uid, limit=25):
    return await conn.fetch("""SELECT delta, balance_after, kind, content, reason, actor_name, created_at FROM balance_history
                               WHERE user_id = $1 ORDER BY id DESC LIMIT $2""", uid, limit)


async def get_state(conn, key):
    return await conn.fetchval("SELECT value FROM bot_state WHERE key = $1", key)


async def set_state(conn, key, value):
    await conn.execute("INSERT INTO bot_state (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value = $2", key, value)
