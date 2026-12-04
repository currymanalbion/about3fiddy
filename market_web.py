"""Guild Marketplace website (aiohttp, comes with discord.py). Pages in ./market_site; data and rules in market_core.py.

Routes
  GET  /                  the shop (signed in) or the sign-in page
  GET  /login/<token>     one-time link from /market: signs in and goes to the shop
  POST /api/login         {name, password} (temporary password from /market)
  POST /api/logout
  GET  /api/me            name + balance (balance, payable, PVE / PVP pending)
  GET  /api/items         everything buyable, with prices (sale applied) and what is left
  POST /api/checkout      {lines: [{key, qty, unit}], pay: 'balance' | 'silver'}: the whole cart, all or nothing
  POST /api/buy           {key, qty, unit, pay}: a cart of one (same as checkout)
  GET  /api/orders        your last 50 orders
  POST /api/publish       the dashboard's "Publish to market" (Authorization: Bearer MARKET_SECRET)
  GET  /healthz

Every signed-in request checks that the person is still in the Desync Discord server (ctx.member); someone who left is
signed out everywhere. POSTs from the page need the header X-Market: 1 (and the cookie is SameSite=Lax), so other sites
can't make a signed-in browser buy anything.
"""
import asyncio
import hmac
import json
import time
from pathlib import Path

from aiohttp import web

import ledger
import market_core as core

SITE = Path(__file__).resolve().parent / "market_site"
COOKIE = "desync_market"
CSP = ("default-src 'self'; img-src 'self' data: https://render.albiononline.com; style-src 'self'; script-src 'self'; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
LOGIN_FAILS = 10           # per IP and per name ...
LOGIN_WINDOW = 15 * 60     # ... in this many seconds


class Ctx:
    """What the site needs from the bot.
    get_pool()                  -> asyncpg pool
    member(user_id, guild_id)   -> async: display name if they are still in that server, None if not
    on_order(order)             -> async: post it in Market Items Sold
    after_balance()             -> async: refresh the balance report
    secret                      -> MARKET_SECRET (the dashboard's publish key; empty = publishing off)
    secure                      -> cookies only over https (MARKET_SITE_URL starts with https)
    hold_hours                  -> how long a "pay with silver" order holds the item"""

    def __init__(self, get_pool, member, on_order, after_balance, secret="", secure=True, hold_hours=24, iterations=None):
        self.get_pool, self.member, self.on_order, self.after_balance = get_pool, member, on_order, after_balance
        self.secret, self.secure, self.hold_hours = secret, secure, hold_hours
        self.iterations = iterations or core.PBKDF2_ITERATIONS
        self.fails = {}


def _json(obj, status=200, **kw):
    return web.json_response(obj, status=status, dumps=lambda o: json.dumps(o, default=str), **kw)


def _ip(request):
    xff = request.headers.get("X-Forwarded-For")
    return xff.split(",")[-1].strip() if xff else (request.remote or "?")


def make_app(ctx: Ctx) -> web.Application:
    def secure_headers(h):
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("Referrer-Policy", "no-referrer")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Content-Security-Policy", CSP)
        h.setdefault("Cache-Control", "no-store")
        if ctx.secure:
            h.setdefault("Strict-Transport-Security", "max-age=31536000")

    @web.middleware
    async def headers(request, handler):
        try:
            resp = await handler(request)
        except web.HTTPException as e:
            secure_headers(e.headers)
            raise
        secure_headers(resp.headers)
        return resp

    app = web.Application(middlewares=[headers], client_max_size=8 * 1024 * 1024)

    def set_cookie(resp, token):
        resp.set_cookie(COOKIE, token, max_age=core.SESSION_DAYS * 86400, httponly=True, secure=ctx.secure, samesite="Lax", path="/")

    async def current(request):
        """-> session dict (still a server member) or None."""
        if "user" in request:
            return request["user"]
        tok = request.cookies.get(COOKIE)
        user = None
        if tok:
            async with ctx.get_pool().acquire() as conn:
                user = await core.session(conn, tok)
            if user:
                display = await ctx.member(user["user_id"], user["guild_id"])
                if display is None:
                    async with ctx.get_pool().acquire() as conn:
                        await core.forget_sessions(conn, user["user_id"])
                    user = None
                else:
                    user["display"] = display
        request["user"] = user
        return user

    async def need_user(request, post=False):
        if post and request.headers.get("X-Market") != "1":
            raise web.HTTPForbidden(text=json.dumps({"error": "missing X-Market header"}), content_type="application/json")
        user = await current(request)
        if not user:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "Sign in first: type /market in the Desync Discord"}),
                                       content_type="application/json")
        return user

    async def body(request):
        try:
            d = await request.json()
        except (ValueError, UnicodeDecodeError):
            d = None
        return d if isinstance(d, dict) else {}

    # ---- pages
    async def index(request):
        page = "index.html" if await current(request) else "login.html"
        return web.FileResponse(SITE / page)

    async def static(request):
        name = request.match_info["name"]
        path = (SITE / name).resolve()
        if path.parent != SITE.resolve() or not path.is_file() or path.suffix not in (".js", ".css", ".png", ".svg", ".ico"):
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    async def link_login(request):
        async with ctx.get_pool().acquire() as conn:
            tok = await core.use_link(conn, request.match_info["token"])
        resp = web.Response(status=302, headers={"Location": "/" if tok else "/?link=expired"})
        if tok:
            set_cookie(resp, tok)
        return resp

    # ---- sign-in
    def too_many(key):
        now = time.time()
        hits = [t for t in ctx.fails.get(key, []) if now - t < LOGIN_WINDOW]
        ctx.fails[key] = hits
        return len(hits) >= LOGIN_FAILS

    async def login(request):
        if request.headers.get("X-Market") != "1":
            return _json({"error": "missing X-Market header"}, 403)
        d = await body(request)
        name, pw = str(d.get("name") or "").strip().lstrip("@").lower()[:80], str(d.get("password") or "")[:200]
        ip = _ip(request)
        if too_many("ip:" + ip) or too_many("name:" + name):
            return _json({"error": "Too many tries. Wait 15 minutes, or type /market in Discord for a sign-in link."}, 429)
        async with ctx.get_pool().acquire() as conn:
            tok = await core.password_login(conn, name, pw.strip())
        if not tok:
            ctx.fails.setdefault("ip:" + ip, []).append(time.time())
            ctx.fails.setdefault("name:" + name, []).append(time.time())
            print(f"[market] failed sign-in for {name!r} from {ip}")
            return _json({"error": "Wrong username or password (passwords last 7 days: type /market in Discord for a new one)."}, 401)
        resp = _json({"ok": True})
        set_cookie(resp, tok)
        return resp

    async def logout(request):
        if request.headers.get("X-Market") != "1":
            return _json({"error": "missing X-Market header"}, 403)
        async with ctx.get_pool().acquire() as conn:
            await core.logout(conn, request.cookies.get(COOKIE))
        resp = _json({"ok": True})
        resp.del_cookie(COOKIE, path="/")
        return resp

    # ---- shop
    async def me(request):
        user = await need_user(request)
        async with ctx.get_pool().acquire() as conn:
            bal = await ledger.breakdown(conn, user["user_id"])
        return _json({"user": {"name": user["username"], "display": user["display"]}, "balance": bal, "holdHours": ctx.hold_hours})

    async def items(request):
        await need_user(request)
        async with ctx.get_pool().acquire() as conn:
            its = await core.listings(conn)
            tabs = await conn.fetch("SELECT tab_id, name, COALESCE(place, 'Guild bank') AS place, published_at FROM market_tabs ORDER BY place, name")
        return _json({"items": its, "tabs": [{"id": t["tab_id"], "name": t["name"], "place": t["place"]} for t in tabs],
                      "publishedAt": max((t["published_at"] for t in tabs), default=None)})

    async def place(user, lines, pay):
        try:
            async with ctx.get_pool().acquire() as conn:
                async with conn.transaction():
                    orders = await core.checkout(conn, user, lines, pay, ctx.hold_hours)
        except core.BuyError as e:
            return _json({"error": str(e), **e.extra}, e.code)
        try:
            await ctx.on_order(orders)
        except Exception as e:   # the order stands even if the Discord post failed
            print(f"[market] couldn't post order #{core.cart_of(orders[0])}: {e}")
        if pay == "balance":
            try:
                await ctx.after_balance()
            except Exception:
                pass
        return _json({"ok": True, "cart": core.cart_of(orders[0]), "pay": pay, "total": sum(o["total"] for o in orders),
                      "holdUntil": orders[0]["hold_until"], "orders": [public_order(o) for o in orders]})

    async def checkout(request):
        user = await need_user(request, post=True)
        d = await body(request)
        return await place(user, d.get("lines"), d.get("pay"))

    async def buy(request):
        user = await need_user(request, post=True)
        d = await body(request)
        r = await place(user, [{"key": d.get("key"), "qty": d.get("qty"), "unit": d.get("unit")}], d.get("pay"))
        if r.status == 200:   # older pages read "order"
            j = json.loads(r.text)
            r = _json({**j, "order": j["orders"][0]})
        return r

    async def orders(request):
        user = await need_user(request)
        async with ctx.get_pool().acquire() as conn:
            rows = await core.my_orders(conn, user["user_id"])
        return _json({"orders": [public_order(o) for o in rows]})

    async def publish(request):
        auth = request.headers.get("Authorization", "")
        if not ctx.secret or not hmac.compare_digest(auth, f"Bearer {ctx.secret}"):
            return _json({"error": "wrong publish key"}, 401)
        try:
            d = await request.json()
        except (ValueError, UnicodeDecodeError):
            return _json({"error": "not JSON"}, 400)
        try:
            async with ctx.get_pool().acquire() as conn:
                async with conn.transaction():
                    n = await core.publish(conn, d)
        except ValueError as e:
            return _json({"error": str(e)}, 400)
        print(f"[market] published: {n} listings")
        return _json({"ok": True, "listings": n})

    async def health(request):
        return web.Response(text="ok")

    app.add_routes([
        web.get("/", index), web.get("/login/{token}", link_login), web.get("/healthz", health),
        web.post("/api/login", login), web.post("/api/logout", logout), web.get("/api/me", me), web.get("/api/items", items),
        web.post("/api/checkout", checkout), web.post("/api/buy", buy), web.get("/api/orders", orders), web.post("/api/publish", publish),
        web.get("/{name}", static),
    ])
    return app


def public_order(o):
    return {"id": o["id"], "cart": core.cart_of(o), "name": o["name"], "uniqueName": o["unique_name"], "quality": o["quality"], "qty": o["qty"],
            "unit": o["unit_price"], "total": o["total"], "salePct": o["sale_pct"], "pay": o["pay"], "status": o["status"],
            "tabName": o["tab_name"], "place": o.get("place") or "Guild bank", "slot": o["slot"], "where": core.location(o["slot"]) if o["slot"] is not None else None, "createdAt": o["created_at"], "holdUntil": o["hold_until"],
            "closedAt": o["closed_at"]}


async def start(ctx, host, port):
    """host may list several addresses, comma separated ("0.0.0.0,::"). Python binds an IPv6 address IPv6-only, so
    Railway needs both: its public edge connects over IPv4, the private network (the dashboard) over IPv6."""
    runner = web.AppRunner(make_app(ctx), access_log=None)
    await runner.setup()
    hosts = [h.strip() for h in str(host).split(",") if h.strip()] or ["0.0.0.0"]
    for h in hosts:
        await web.TCPSite(runner, h, port).start()
    print(f"✅ Market website on {', '.join(hosts)} port {port}")
    return runner


async def _demo():  # pragma: no cover - manual check without Discord: python market_web.py
    import os
    import asyncpg
    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"])
    async with pool.acquire() as c:
        await ledger.ensure_schema(c)
        await core.ensure_schema(c)

    async def member(uid, gid):
        return "Tester"

    async def noop(*a):
        return None
    await start(Ctx(lambda: pool, member, noop, noop, os.environ.get("MARKET_SECRET", ""), secure=False), "127.0.0.1", 8090)
    await asyncio.Event().wait()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(_demo())
