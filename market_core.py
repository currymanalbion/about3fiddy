"""Guild Marketplace: the shop's data and rules (PostgreSQL). Used by market_web.py (the website) and market_discord.py
(/market, the "Market Items Sold" posts and their buttons).

Flow
  1. An officer opens guild bank tabs in game; the data client sends them to the Desync dashboard; an admin picks the tabs
     (and a sale % per tab) and presses "Publish to market": the dashboard POSTs the whole market to /api/publish.
  2. A Desync server member types /market: the bot answers privately with a one-time sign-in link (10 minutes) and a
     temporary password (7 days; username = their Discord username). The site keeps them signed in for 90 days, and
     checks on every request that they are still in the server.
  3. Buying: the member fills a cart (up to CART_MAX lines) and checks out once. The whole cart is paid one way: with balance (payable first, then PVE pending, then PVP pending: ledger.debit) when it covers the price,
     otherwise "Pay with silver": the item is held (MARKET_HOLD_HOURS, default 24) until an MR presses Silver received
     or Cancel. Balance and silver are never mixed in one order.
  4. Every checkout (cart) is ONE post in "Market Items Sold": each item with where the bank is (the tab's place: Hideout,
     Thetford, ... as set on the dashboard), its tab and **Row, Column** in the guild bank
     (GRID_COLUMNS per row, slot 0 = Row 1, Column 1), Delivered for the whole cart, and Refund - item not available that
     lets the MR pick which items weren't there (only for carts paid with balance: a refund puts back exactly what that
     item took, payable as payable and pending as pending).

Data: market_orders holds one row per cart line (an "order line"); cart_id groups them (the first line's id; NULL on rows
from before carts = a cart of one).

Prices (same rule as the dashboard's market.py): unit = Est. Market Value x (1 - sale %), rounded to the nearest 1,000
silver (under 1,000: the nearest silver); a stack = unit x quantity. A sale runs until the end (UTC) of its end date.

What is left of a listing = its quantity in the last published tab, minus orders not handed over yet (paid / held), minus
orders handed over after that tab was read in game (the snapshot still shows them).

Tables: market_accounts, market_links, market_sessions, market_tabs, market_listings, market_orders (see ensure_schema).
"""
import hashlib
import hmac
import math
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone

import ledger

LINK_MINUTES = 10
PASSWORD_DAYS = 7
SESSION_DAYS = 90
MAX_SALE_PCT = 90
PBKDF2_ITERATIONS = 200_000
TAB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
OPEN = ("paid", "held")
CART_MAX = 25            # lines per checkout (also Discord's limit for the refund picker)
GRID_COLUMNS = max(1, int(os.getenv("MARKET_GRID_COLUMNS", 5) or 5))   # items per row in a guild bank tab (500 slots = 100 rows)


def location(slot, cols=None):
    """Guild bank slot (0 = top left) -> 'Row 3, Column 2'."""
    cols = cols or GRID_COLUMNS
    return f"Row {slot // cols + 1}, Column {slot % cols + 1}"


def cart_of(o):
    return o.get("cart_id") or o["id"]

WORDS = ("amber acorn anchor apple arrow aspen badger basil beacon bear birch bison blade bloom boar bolt bramble brook "
         "cedar chalk cinder clover cobalt comet copper coral crane crow dagger dawn delta dune eagle elder ember falcon "
         "fern flint fox frost gale garnet ghost glade granite griffin harbor hawk hazel heron hollow ice iron ivy jade "
         "kestrel lake lantern lark leaf lily lion lotus lynx maple marsh meadow mint moon moss oak onyx orchid otter owl "
         "pearl pebble pine plume pond quartz raven reed ridge river robin ruby rune sage salt sand shadow shield silver "
         "slate snow sparrow spruce stag star stone storm swan thistle thorn tide tiger timber topaz torch tulip valley "
         "viper willow wolf wren").split()


# ---------------------------------------------------------------- pure helpers (tested without a database)

def unit_price(est, pct=0):
    v = max(0.0, float(est)) * (1 - max(0, min(MAX_SALE_PCT, int(pct or 0))) / 100)
    return int(math.floor(v / 1000 + 0.5) * 1000) if v >= 1000 else int(math.floor(v + 0.5))


def sale_now(pct, ends, now=None):
    """The sale % in force (0 once its end date is over). ends: date or None."""
    if not pct:
        return 0
    if ends:
        end = datetime(ends.year, ends.month, ends.day, tzinfo=timezone.utc) + timedelta(days=1)
        if (now or datetime.now(timezone.utc)) >= end:
            return 0
    return int(pct)


def listing_key(tab_id, slot, index, quality):
    return f"{tab_id}:{slot}:{index}:{quality}"


def new_token():
    return secrets.token_urlsafe(32)


def token_hash(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def new_password():
    """Easy to type from a phone: 'amber-wolf-river-42'."""
    return "-".join(secrets.choice(WORDS) for _ in range(3)) + f"-{secrets.randbelow(90) + 10}"


def hash_password(pw, iterations=PBKDF2_ITERATIONS):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return f"pbkdf2${iterations}${salt.hex()}${dk.hex()}"


def check_password(pw, stored):
    try:
        _, it, salt, dk = str(stored).split("$")
        got = hashlib.pbkdf2_hmac("sha256", str(pw).encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(got.hex(), dk)
    except (ValueError, TypeError):
        return False


def _int(v, lo, hi, what):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or int(v) != v or not lo <= v <= hi:
        raise ValueError(f"bad {what}")
    return int(v)


def _text(v, n):
    return str(v or "").strip()[:n]


def clean_market(d):
    """Check a published market from the dashboard -> [tab dicts]. Raises ValueError."""
    if not isinstance(d, dict) or d.get("type") != "desync-market":
        raise ValueError("not a Desync market")
    tabs = d.get("tabs")
    if not isinstance(tabs, list) or len(tabs) > 60:
        raise ValueError("bad tabs")
    out, seen = [], set()
    for t in tabs:
        if not isinstance(t, dict):
            raise ValueError("bad tab")
        tid = str(t.get("tabId") or "").lower()
        if not TAB_ID_RE.match(tid) or tid in seen:
            raise ValueError("bad tab id")
        seen.add(tid)
        ends = t.get("saleEnds") or None
        if ends:
            try:
                ends = date.fromisoformat(str(ends))
            except ValueError:
                raise ValueError("bad sale end date")
        items = t.get("items")
        if not isinstance(items, list) or len(items) > 1000:
            raise ValueError("bad items")
        clean, slots = [], set()
        for it in items:
            if not isinstance(it, dict):
                raise ValueError("bad item")
            slot = _int(it.get("slot"), 0, 999, "slot")
            if slot in slots:
                raise ValueError("slot used twice")
            slots.add(slot)
            est = it.get("est")
            if isinstance(est, bool) or not isinstance(est, (int, float)) or not math.isfinite(est) or not 0 <= est < 1e12:
                raise ValueError("bad est")
            clean.append({"slot": slot, "index": _int(it.get("index"), 0, 10_000_000, "index"),
                          "unique": _text(it.get("uniqueName"), 80) or f"#{it.get('index')}", "name": _text(it.get("name"), 100) or "Item",
                          "type": _text(it.get("type"), 40) or "Other", "sub": _text(it.get("sub"), 40) or "Other",
                          "tier": _int(it.get("tier", 0), 0, 8, "tier"), "enchant": _int(it.get("enchant", 0), 0, 4, "enchant"),
                          "quality": _int(it.get("quality", 0), 0, 5, "quality"), "qty": _int(it.get("qty", 1), 1, 100_000, "qty"),
                          "est": float(est)})  # crafter names are not used (owner's choice)
        cap = t.get("capturedAt")
        cap = datetime.fromtimestamp(cap, timezone.utc) if isinstance(cap, (int, float)) and not isinstance(cap, bool) and 0 < cap < 4e9 \
            else datetime.now(timezone.utc)
        out.append({"tabId": tid, "name": _text(t.get("name"), 60) or "Tab", "place": _text(t.get("place"), 40) or "Guild bank", "salePct": _int(t.get("salePct", 0) or 0, 0, MAX_SALE_PCT, "sale %"),
                    "saleEnds": ends, "capturedAt": cap, "items": clean})
    return out


# ---------------------------------------------------------------- schema

async def ensure_schema(conn):
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS market_accounts (
            user_id BIGINT PRIMARY KEY, guild_id BIGINT NOT NULL, username TEXT NOT NULL, display TEXT,
            pw_hash TEXT, pw_expires TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
    await conn.execute("CREATE INDEX IF NOT EXISTS market_accounts_name ON market_accounts (lower(username))")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS market_links (
            token_hash TEXT PRIMARY KEY, user_id BIGINT NOT NULL, guild_id BIGINT NOT NULL, expires TIMESTAMPTZ NOT NULL)""")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS market_sessions (
            token_hash TEXT PRIMARY KEY, user_id BIGINT NOT NULL, guild_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(), expires TIMESTAMPTZ NOT NULL, last_seen TIMESTAMPTZ)""")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS market_tabs (
            tab_id TEXT PRIMARY KEY, name TEXT NOT NULL, sale_pct INT NOT NULL DEFAULT 0, sale_ends DATE,
            captured_at TIMESTAMPTZ NOT NULL, published_at TIMESTAMPTZ NOT NULL)""")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS market_listings (
            key TEXT PRIMARY KEY, tab_id TEXT NOT NULL, slot INT NOT NULL, item_index INT NOT NULL, unique_name TEXT NOT NULL,
            name TEXT NOT NULL, type TEXT NOT NULL, sub TEXT NOT NULL, tier INT NOT NULL, enchant INT NOT NULL,
            quality INT NOT NULL, qty INT NOT NULL, est DOUBLE PRECISION NOT NULL, crafter TEXT)""")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS market_orders (
            id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, username TEXT, listing_key TEXT NOT NULL, tab_id TEXT NOT NULL,
            tab_name TEXT, slot INT, unique_name TEXT, name TEXT NOT NULL, tier INT, enchant INT, quality INT,
            qty INT NOT NULL, unit_price BIGINT NOT NULL, total BIGINT NOT NULL, full_unit BIGINT NOT NULL, sale_pct INT NOT NULL DEFAULT 0,
            pay TEXT NOT NULL CHECK (pay IN ('balance', 'silver')),
            taken_payable BIGINT NOT NULL DEFAULT 0, taken_pve BIGINT NOT NULL DEFAULT 0, taken_pvp BIGINT NOT NULL DEFAULT 0,
            status TEXT NOT NULL CHECK (status IN ('paid', 'held', 'delivered', 'refunded', 'cancelled')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(), hold_until TIMESTAMPTZ, silver_at TIMESTAMPTZ,
            closed_at TIMESTAMPTZ, closed_by BIGINT, closed_by_name TEXT,
            message_channel_id BIGINT, message_id BIGINT)""")
    await conn.execute("CREATE INDEX IF NOT EXISTS market_orders_listing ON market_orders (listing_key)")
    await conn.execute("CREATE INDEX IF NOT EXISTS market_orders_user ON market_orders (user_id, id DESC)")
    await conn.execute("CREATE INDEX IF NOT EXISTS market_orders_message ON market_orders (message_id)")
    await conn.execute("ALTER TABLE market_orders ADD COLUMN IF NOT EXISTS cart_id BIGINT")
    await conn.execute("CREATE INDEX IF NOT EXISTS market_orders_cart ON market_orders (cart_id)")
    await conn.execute("ALTER TABLE market_tabs ADD COLUMN IF NOT EXISTS place TEXT")      # where the guild bank is: Hideout, Thetford, ...
    await conn.execute("ALTER TABLE market_orders ADD COLUMN IF NOT EXISTS place TEXT")


# ---------------------------------------------------------------- accounts and sign-in

async def issue_access(conn, user_id, guild_id, username, display, iterations=PBKDF2_ITERATIONS):
    """/market: a one-time sign-in link token and a new temporary password. -> (link token, password)."""
    pw = new_password()
    now = datetime.now(timezone.utc)
    await conn.execute("""INSERT INTO market_accounts (user_id, guild_id, username, display, pw_hash, pw_expires) VALUES ($1,$2,$3,$4,$5,$6)
                          ON CONFLICT (user_id) DO UPDATE SET guild_id=$2, username=$3, display=$4, pw_hash=$5, pw_expires=$6""",
                       user_id, guild_id, username, display, hash_password(pw, iterations), now + timedelta(days=PASSWORD_DAYS))
    tok = new_token()
    await conn.execute("DELETE FROM market_links WHERE expires < now()")
    await conn.execute("INSERT INTO market_links (token_hash, user_id, guild_id, expires) VALUES ($1,$2,$3,$4)",
                       token_hash(tok), user_id, guild_id, now + timedelta(minutes=LINK_MINUTES))
    return tok, pw


async def _new_session(conn, user_id, guild_id):
    tok = new_token()
    await conn.execute("DELETE FROM market_sessions WHERE expires < now()")
    await conn.execute("INSERT INTO market_sessions (token_hash, user_id, guild_id, expires, last_seen) VALUES ($1,$2,$3,$4, now())",
                       token_hash(tok), user_id, guild_id, datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS))
    return tok


async def use_link(conn, token):
    """One-time link -> session token (None when unknown, used or expired)."""
    row = await conn.fetchrow("DELETE FROM market_links WHERE token_hash = $1 RETURNING user_id, guild_id, expires", token_hash(token))
    if not row or row["expires"] < datetime.now(timezone.utc):
        return None
    return await _new_session(conn, row["user_id"], row["guild_id"])


async def password_login(conn, username, password):
    """-> session token, or None. The password check runs even for unknown names (same timing)."""
    row = await conn.fetchrow("SELECT user_id, guild_id, pw_hash, pw_expires FROM market_accounts WHERE lower(username) = lower($1)",
                              _text(username, 80).lstrip("@"))
    stored = row["pw_hash"] if row and row["pw_hash"] else hash_password("x", 1000)
    ok = check_password(password, stored)
    if not row or not ok or not row["pw_expires"] or row["pw_expires"] < datetime.now(timezone.utc):
        return None
    return await _new_session(conn, row["user_id"], row["guild_id"])


async def session(conn, token):
    """-> {user_id, guild_id, username, display} or None."""
    if not token:
        return None
    row = await conn.fetchrow("""SELECT s.user_id, s.guild_id, s.last_seen, a.username, a.display FROM market_sessions s
                                 JOIN market_accounts a ON a.user_id = s.user_id
                                 WHERE s.token_hash = $1 AND s.expires > now()""", token_hash(token))
    if not row:
        return None
    if not row["last_seen"] or row["last_seen"] < datetime.now(timezone.utc) - timedelta(hours=1):
        await conn.execute("UPDATE market_sessions SET last_seen = now() WHERE token_hash = $1", token_hash(token))
    return dict(row)


async def logout(conn, token):
    await conn.execute("DELETE FROM market_sessions WHERE token_hash = $1", token_hash(token or ""))


async def forget_sessions(conn, user_id):
    """Someone left the server: sign them out everywhere."""
    await conn.execute("DELETE FROM market_sessions WHERE user_id = $1", user_id)
    await conn.execute("DELETE FROM market_links WHERE user_id = $1", user_id)


# ---------------------------------------------------------------- market

async def publish(conn, data):
    """Replace the whole market with the dashboard's (inside a transaction). -> number of listings."""
    tabs = clean_market(data)
    now = datetime.now(timezone.utc)
    await conn.execute("DELETE FROM market_listings")
    await conn.execute("DELETE FROM market_tabs")
    n = 0
    for t in tabs:
        await conn.execute("""INSERT INTO market_tabs (tab_id, name, sale_pct, sale_ends, captured_at, published_at, place)
                              VALUES ($1,$2,$3,$4,$5,$6,$7)""", t["tabId"], t["name"], t["salePct"], t["saleEnds"], t["capturedAt"], now, t["place"])
        rows = [(listing_key(t["tabId"], i["slot"], i["index"], i["quality"]), t["tabId"], i["slot"], i["index"], i["unique"], i["name"],
                 i["type"], i["sub"], i["tier"], i["enchant"], i["quality"], i["qty"], i["est"], None) for i in t["items"]]
        await conn.executemany("""INSERT INTO market_listings (key, tab_id, slot, item_index, unique_name, name, type, sub, tier, enchant,
                                  quality, qty, est, crafter) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)""", rows)
        n += len(rows)
    return n


AVAILABLE_SQL = """
    l.qty - COALESCE((SELECT SUM(o.qty) FROM market_orders o WHERE o.listing_key = l.key
                      AND (o.status IN ('paid', 'held') OR (o.status = 'delivered' AND o.closed_at > t.captured_at))), 0)"""


async def listings(conn, now=None):
    """Everything buyable now: [{key, tabId, tabName, place, slot, uniqueName, name, type, sub, tier, enchant, quality, qty, unit,
    full, salePct, saleEnds}] (qty = what is left)."""
    rows = await conn.fetch(f"""SELECT l.*, t.name AS tab_name, COALESCE(t.place, 'Guild bank') AS place, t.sale_pct, t.sale_ends, {AVAILABLE_SQL} AS left_qty
                                FROM market_listings l JOIN market_tabs t ON t.tab_id = l.tab_id
                                ORDER BY place, t.name, l.slot""")
    out = []
    for r in rows:
        if r["left_qty"] <= 0:
            continue
        pct = sale_now(r["sale_pct"], r["sale_ends"], now)
        out.append({"key": r["key"], "tabId": r["tab_id"], "tabName": r["tab_name"], "place": r["place"], "slot": r["slot"], "uniqueName": r["unique_name"],
                    "name": r["name"], "type": r["type"], "sub": r["sub"], "tier": r["tier"], "enchant": r["enchant"],
                    "quality": r["quality"], "qty": r["left_qty"], "unit": unit_price(r["est"], pct), "full": unit_price(r["est"], 0),
                    "salePct": pct, "saleEnds": r["sale_ends"].isoformat() if pct and r["sale_ends"] else None})
    return out


class BuyError(Exception):
    def __init__(self, msg, code=400, **extra):
        super().__init__(msg)
        self.code, self.extra = code, extra


async def _quote(conn, key, qty, unit_seen):
    """Lock a listing and check quantity, stock and price -> (row, qty, unit, sale %). Raises BuyError (naming the item,
    with `key` so the page can mark that cart line)."""
    try:
        qty = _int(qty, 1, 100_000, "quantity")
    except ValueError:
        raise BuyError("Pick a quantity", key=key)
    # Lock the listing FIRST, then count what's left in a NEW statement: under READ COMMITTED a statement keeps the snapshot
    # it started with, so counting in the locking statement would miss an order committed while we waited for the lock
    # (two buyers could both get the last item).
    await conn.execute("SELECT 1 FROM market_listings WHERE key = $1 FOR UPDATE", key)
    row = await conn.fetchrow(f"""SELECT l.*, t.name AS tab_name, COALESCE(t.place, 'Guild bank') AS place, t.sale_pct, t.sale_ends, {AVAILABLE_SQL} AS left_qty
                                  FROM market_listings l JOIN market_tabs t ON t.tab_id = l.tab_id
                                  WHERE l.key = $1""", key)
    if not row or row["left_qty"] <= 0:
        raise BuyError(f"{row['name'] + ': s' if row else 'S'}omeone else just bought this item.", 409, key=key, left=0)
    if qty > row["left_qty"]:
        raise BuyError(f"{row['name']}: only {row['left_qty']} left.", 409, key=key, left=row["left_qty"])
    pct = sale_now(row["sale_pct"], row["sale_ends"])
    unit = unit_price(row["est"], pct)
    if unit_seen is not None and unit_seen != unit:
        raise BuyError(f"{row['name']}: the price changed to {unit:,} each. Check your cart and try again.", 409, key=key, unit=unit)
    return row, qty, unit, pct


async def buy(conn, user, key, qty, unit_seen, pay, hold_hours=24, cart_id=None):
    """Place one order line (inside a transaction). pay = 'balance' | 'silver'. unit_seen = the price the buyer saw (refused
    when it changed). cart_id = the cart it belongs to (None: a new cart, numbered by this line's id). -> order row (dict).
    Raises BuyError. A whole cart goes through checkout()."""
    if pay not in ("balance", "silver"):
        raise BuyError("bad payment")
    row, qty, unit, pct = await _quote(conn, key, qty, unit_seen)
    total = unit * qty
    uid, name = user["user_id"], user.get("display") or user.get("username")
    taken = {"payable": 0, "pve": 0, "pvp": 0}
    status, hold = "paid", None
    if pay == "balance":
        bal, pend = await ledger._lock(conn, uid, name)
        if total > bal:
            raise BuyError(f"Your balance ({bal:,}) doesn't cover {total:,}. Pay with silver instead.", 402, balance=bal)
        nb, np, taken = ledger.debit_state(bal, pend, total)
        await ledger._write(conn, uid, name, nb, np)
        await ledger._log(conn, uid, name, -total, nb, "market purchase", None,
                          f"Market: {qty} x {row['name']}", (uid, name))
    else:
        status, hold = "held", datetime.now(timezone.utc) + timedelta(hours=hold_hours)
    order = await conn.fetchrow("""
        INSERT INTO market_orders (user_id, username, listing_key, tab_id, tab_name, slot, unique_name, name, tier, enchant, quality,
            qty, unit_price, total, full_unit, sale_pct, pay, taken_payable, taken_pve, taken_pvp, status, hold_until, cart_id, place)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24) RETURNING *""",
        uid, name, key, row["tab_id"], row["tab_name"], row["slot"], row["unique_name"], row["name"], row["tier"], row["enchant"],
        row["quality"], qty, unit, total, unit_price(row["est"], 0), pct, pay, taken["payable"], taken["pve"], taken["pvp"], status, hold,
        cart_id, row["place"])
    if cart_id is None:
        order = await conn.fetchrow("UPDATE market_orders SET cart_id = id WHERE id = $1 RETURNING *", order["id"])
    return dict(order)


async def checkout(conn, user, lines, pay, hold_hours=24):
    """Buy a whole cart in one go (inside a transaction): every line or none. lines = [{key, qty, unit}] (unit = the price the
    buyer saw). The whole cart is paid one way. -> the order lines (dicts), all with the same cart_id. Raises BuyError."""
    if pay not in ("balance", "silver"):
        raise BuyError("bad payment")
    if not isinstance(lines, list) or not lines:
        raise BuyError("Your cart is empty.")
    if len(lines) > CART_MAX:
        raise BuyError(f"At most {CART_MAX} different items per order.")
    clean, seen = [], set()
    for ln in lines:
        if not isinstance(ln, dict):
            raise BuyError("bad cart")
        key = str(ln.get("key") or "")
        if key in seen:
            raise BuyError("The same item is in the cart twice.", key=key)
        seen.add(key)
        unit = ln.get("unit")
        clean.append((key, ln.get("qty"), unit if isinstance(unit, int) and not isinstance(unit, bool) else None))
    total = 0
    for key, qty, unit in sorted(clean):          # lock in key order: two carts with the same items can't deadlock
        _, q, u, _ = await _quote(conn, key, qty, unit)
        total += q * u
    if pay == "balance":
        uid, name = user["user_id"], user.get("display") or user.get("username")
        bal, _ = await ledger._lock(conn, uid, name)
        if total > bal:
            raise BuyError(f"Your balance ({bal:,}) doesn't cover {total:,}. Pay with silver instead.", 402, balance=bal, total=total)
    out, cart = [], None
    for key, qty, unit in clean:
        o = await buy(conn, user, key, qty, unit, pay, hold_hours, cart_id=cart)
        cart = o["cart_id"]
        out.append(o)
    return out


async def my_orders(conn, user_id, limit=50):
    return [dict(r) for r in await conn.fetch("SELECT * FROM market_orders WHERE user_id = $1 ORDER BY id DESC LIMIT $2", user_id, limit)]


async def order_by_message(conn, message_id):
    r = await conn.fetchrow("SELECT * FROM market_orders WHERE message_id = $1", message_id)
    return dict(r) if r else None


async def set_message(conn, order_id, channel_id, message_id):
    await conn.execute("UPDATE market_orders SET message_channel_id = $2, message_id = $3 WHERE id = $1", order_id, channel_id, message_id)


class OrderError(Exception):
    pass


async def _locked(conn, order_id):
    r = await conn.fetchrow("SELECT * FROM market_orders WHERE id = $1 FOR UPDATE", order_id)
    if not r:
        raise OrderError("Order not found.")
    return dict(r)


async def _close(conn, order_id, status, actor):
    r = await conn.fetchrow("""UPDATE market_orders SET status = $2, closed_at = now(), closed_by = $3, closed_by_name = $4, hold_until = NULL
                               WHERE id = $1 RETURNING *""", order_id, status, actor[0] if actor else None, actor[1] if actor else None)
    return dict(r)


async def deliver(conn, order_id, actor):
    o = await _locked(conn, order_id)
    if o["status"] == "held":
        raise OrderError("The silver hasn't been received yet: press Silver received first.")
    if o["status"] != "paid":
        raise OrderError(f"This order is already {o['status']}.")
    return await _close(conn, order_id, "delivered", actor)


async def silver_received(conn, order_id, actor):
    o = await _locked(conn, order_id)
    if o["status"] != "held":
        raise OrderError(f"This order is {o['status']}, not waiting for silver.")
    r = await conn.fetchrow("UPDATE market_orders SET status = 'paid', hold_until = NULL, silver_at = now() WHERE id = $1 RETURNING *", order_id)
    return dict(r)


async def cancel(conn, order_id, actor):
    o = await _locked(conn, order_id)
    if o["status"] != "held":
        raise OrderError("Only orders still waiting for silver can be cancelled.")
    return await _close(conn, order_id, "cancelled", actor)


async def refund(conn, order_id, actor):
    """Item not available: put back exactly what the order took from the balance. Never for silver orders."""
    o = await _locked(conn, order_id)
    if o["pay"] != "balance":
        raise OrderError("This order was paid with silver in game: the bot didn't take any balance, so it can't refund it.")
    if o["status"] != "paid":
        raise OrderError(f"This order is already {o['status']}.")
    uid, name = o["user_id"], o["username"]
    reason = f"Market refund #{o['id']}: {o['qty']} x {o['name']} (item not available)"
    for content, part in (("instant", o["taken_payable"]), ("pve", o["taken_pve"]), ("pvp", o["taken_pvp"])):
        if part:
            await ledger.credit(conn, uid, name, part, content, "market refund", reason, actor)
    return await _close(conn, order_id, "refunded", actor)


async def cart_lines(conn, cart_id, lock=False):
    """Every line of a cart, in pick-up order (tab, then slot)."""
    rows = await conn.fetch("SELECT * FROM market_orders WHERE COALESCE(cart_id, id) = $1 ORDER BY place, tab_name, slot, id"
                            + (" FOR UPDATE" if lock else ""), cart_id)
    return [dict(r) for r in rows]


async def cart_by_message(conn, message_id):
    rows = await conn.fetch("SELECT * FROM market_orders WHERE message_id = $1 ORDER BY place, tab_name, slot, id", message_id)
    return [dict(r) for r in rows]


async def set_cart_message(conn, cart_id, channel_id, message_id):
    await conn.execute("UPDATE market_orders SET message_channel_id = $2, message_id = $3 WHERE COALESCE(cart_id, id) = $1",
                       cart_id, channel_id, message_id)


async def _cart_locked(conn, cart_id):
    lines = await cart_lines(conn, cart_id, lock=True)
    if not lines:
        raise OrderError("Order not found.")
    return lines


async def deliver_cart(conn, cart_id, actor):
    """Delivered: every line still waiting to be handed over (refunded lines stay refunded)."""
    lines = await _cart_locked(conn, cart_id)
    if any(l["status"] == "held" for l in lines):
        raise OrderError("The silver hasn't been received yet: press Silver received first.")
    todo = [l for l in lines if l["status"] == "paid"]
    if not todo:
        raise OrderError("Nothing in this order is waiting to be handed over.")
    for l in todo:
        await _close(conn, l["id"], "delivered", actor)
    return await cart_lines(conn, cart_id)


async def silver_received_cart(conn, cart_id, actor):
    lines = await _cart_locked(conn, cart_id)
    todo = [l for l in lines if l["status"] == "held"]
    if not todo:
        raise OrderError("This order isn't waiting for silver.")
    await conn.execute("UPDATE market_orders SET status = 'paid', hold_until = NULL, silver_at = now() WHERE id = ANY($1::bigint[])",
                       [l["id"] for l in todo])
    return await cart_lines(conn, cart_id)


async def cancel_cart(conn, cart_id, actor):
    lines = await _cart_locked(conn, cart_id)
    todo = [l for l in lines if l["status"] == "held"]
    if not todo:
        raise OrderError("Only orders still waiting for silver can be cancelled.")
    for l in todo:
        await _close(conn, l["id"], "cancelled", actor)
    return await cart_lines(conn, cart_id)


async def refund_lines(conn, cart_id, order_ids, actor):
    """Refund the picked lines of a cart (item not available). -> (refunded lines, all lines). Raises OrderError."""
    lines = {l["id"]: l for l in await _cart_locked(conn, cart_id)}
    ids = list(dict.fromkeys(int(i) for i in order_ids))
    if not ids:
        raise OrderError("Pick at least one item to refund.")
    if any(i not in lines for i in ids):
        raise OrderError("That item isn't part of this order.")
    done = [await refund(conn, i, actor) for i in ids]
    return done, await cart_lines(conn, cart_id)


async def expire_holds(conn):
    """Silver orders past their hold time -> cancelled. -> the cancelled orders."""
    rows = await conn.fetch("""UPDATE market_orders SET status = 'cancelled', closed_at = now(), closed_by_name = 'hold expired', hold_until = NULL
                               WHERE status = 'held' AND hold_until < now() RETURNING *""")
    return [dict(r) for r in rows]
