"""Guild Marketplace, Discord side: /market (sign-in link + temporary password), the "Market Items Sold" posts with their
buttons, the expiry of silver holds, and starting the website (market_web.py). Rules and data: market_core.py.

Environment
  MARKET_SITE_URL         the shop's public address, e.g. https://desync-market.up.railway.app (unset = no shop)
  MARKET_SOLD_CHANNEL_ID  the "Market Items Sold" channel
  MARKET_SECRET           shared with the Desync dashboard (its MARKET_SECRET): lets "Publish to market" in
  MARKET_GUILD_ID         optional: the Desync server (default: the server /market is used in)
  MARKET_HOLD_HOURS       how long "Pay with silver" holds an item (default 24)
  MARKET_GRID_COLUMNS     items per row in a guild bank tab, for Row / Column (default 5; a tab has 500 slots = 100 rows)
  MARKET_PORT / PORT      the website's port (default 8080); MARKET_HOST (default "0.0.0.0,::": IPv4 and IPv6; Python binds "::" IPv6-only)

One post per checkout (cart): every item with its tab and **Row, Column** (market_core.GRID_COLUMNS per row), in pick-up order.
Buttons on a post (MR only; the cart is found by the post's message id, so they keep working after a restart):
  paid with balance  -> Delivered (every item not refunded) · Refund - item not available (pick which items; one item: yes / no)
  waiting for silver -> Silver received · Cancel order · (Refund, greyed out: no balance was taken)
  silver received    -> Delivered · (Refund, greyed out)
"""
import asyncio
import os
import time
import traceback
from datetime import datetime, timezone

import discord
from discord import app_commands

import market_core as core
import market_web

SITE_URL = os.getenv("MARKET_SITE_URL", "").strip().rstrip("/")
SOLD_CHANNEL_ID = int(os.getenv("MARKET_SOLD_CHANNEL_ID", 0) or 0)
SECRET = os.getenv("MARKET_SECRET", "").strip()
GUILD_ID = int(os.getenv("MARKET_GUILD_ID", 0) or 0)
HOLD_HOURS = max(1, int(os.getenv("MARKET_HOLD_HOURS", 24) or 24))
EXPIRE_CHECK_SECONDS = 300
MEMBER_CACHE_SECONDS = 600
NO_PINGS = discord.AllowedMentions.none()
QUALITY = {1: "Normal", 2: "Good", 3: "Outstanding", 4: "Excellent", 5: "Masterpiece"}
COLOR = {"paid": 0x3BA55D, "held": 0xFAA61A, "delivered": 0x5865F2, "refunded": 0xED4245, "cancelled": 0x747F8D}

_ctx = {}
_members = {}   # (guild, user) -> (display or None, checked at)


def money(n):
    return f"{int(n):,}"


def item_text(o):
    bits = [f"T{o['tier']}.{o['enchant']}" if o.get("tier") else None, QUALITY.get(o.get("quality"))]
    extra = ", ".join(b for b in bits if b)
    return f"{o['qty']} × {o['name']}" + (f" ({extra})" if extra else "")


def where(o):
    """Bold pick-up spot: **Hideout · SALE 1 · Row 3, Column 2** (place = where that guild bank is)."""
    spot = core.location(o["slot"]) if o.get("slot") is not None else "?"
    place = f"{o['place']} · " if o.get("place") else ""
    return f"**{place}{o.get('tab_name') or '?'} · {spot}**"


def cart_items_text(lines):
    """Short list for DMs: '2 × Hammer, 1 × Bag'."""
    t = ", ".join(item_text(l) for l in lines[:5])
    return t + (f" and {len(lines) - 5} more" if len(lines) > 5 else "")


LINE_MARK = {"delivered": "✅ ", "refunded": "↩️ ", "cancelled": "❎ "}


def line_text(l):
    t = f"{where(l)} — {item_text(l)} — {money(l['total'])}"
    if l["status"] in ("refunded", "cancelled"):
        t = f"~~{t}~~ ({'refunded' if l['status'] == 'refunded' else 'cancelled'})"
    return LINE_MARK.get(l["status"], "") + t


def paid_text(lines):
    pay = lines[0]["pay"]
    live = [l for l in lines if l["status"] not in ("refunded", "cancelled")]
    total = sum(l["total"] for l in lines)
    back = sum(l["total"] for l in lines if l["status"] == "refunded")
    tail = f"\n↩️ {money(back)} refunded" if back else ""
    if pay == "balance":
        parts = [(sum(l["taken_payable"] for l in lines), "payable"), (sum(l["taken_pve"] for l in lines), "PVE pending"),
                 (sum(l["taken_pvp"] for l in lines), "PVP pending")]
        split = " · ".join(f"{name} {money(v)}" for v, name in parts if v)
        return f"**{money(total)}** silver from balance ({split}){tail}"
    if any(l["status"] == "held" for l in lines):
        until = lines[0].get("hold_until")
        u = int(until.timestamp()) if until else None
        return (f"🪙 **{money(sum(l['total'] for l in live))}** silver **in game** — waiting for payment"
                + (f", held until <t:{u}:f> (<t:{u}:R>)" if u else ""))
    if all(l["status"] == "cancelled" for l in lines):
        return f"🪙 {money(total)} silver in game — not paid"
    return f"🪙 **{money(total)}** silver in game — received{tail}"


def status_text(lines):
    st = [l["status"] for l in lines]
    refunded = st.count("refunded")
    note = f" ({refunded} item{'s' if refunded != 1 else ''} refunded)" if refunded and refunded < len(st) else ""
    if "held" in st:
        return "Waiting for the silver"
    if "paid" in st:
        return "Waiting to be handed over" + note
    last = next((l for l in reversed(lines) if l.get("closed_by_name")), lines[-1])
    who = last.get("closed_by_name") or "?"
    if "delivered" in st:
        d = next(l for l in lines if l["status"] == "delivered")
        return f"✅ Delivered by {d.get('closed_by_name') or '?'}" + note
    if refunded == len(st):
        return f"↩️ Refunded by {who} (not available)"
    return "⌛ Cancelled: the silver didn't arrive in time" if who == "hold expired" else f"❎ Cancelled by {who}"


def cart_color(lines):
    st = {l["status"] for l in lines}
    for k in ("held", "paid", "delivered", "refunded"):
        if k in st:
            return COLOR[k]
    return COLOR["cancelled"]


def order_embed(lines):
    """One post per cart: every item with its bold tab / row / column, in pick-up order."""
    first = lines[0]
    cart = core.cart_of(first)
    title = f"🛒 Order #{cart} — " + (first["name"] if len(lines) == 1 else f"{len(lines)} items")
    head = f"**Pick up from the guild bank** (rows of {core.GRID_COLUMNS}, as the tab was last read):\n"
    e = discord.Embed(title=title, description=head + "\n".join(line_text(l) for l in lines), color=cart_color(lines))
    e.add_field(name="Buyer", value=f"<@{first['user_id']}> ({first['username']})", inline=False)
    sale = sorted({l["sale_pct"] for l in lines if l["sale_pct"]})
    e.add_field(name="Paid", value=paid_text(lines) + (f"\nSale: {', '.join(f'{p}%' for p in sale)} off" if sale else ""), inline=False)
    e.add_field(name="Status", value=status_text(lines), inline=False)
    if first.get("unique_name"):
        e.set_thumbnail(url=f"https://render.albiononline.com/v1/item/{first['unique_name']}.png?quality={first.get('quality') or 1}&size=128")
    e.timestamp = first["created_at"]
    return e


def refundable(lines):
    return [l for l in lines if l["pay"] == "balance" and l["status"] == "paid"]


class OrderView(discord.ui.View):
    """Persistent: one instance is registered at startup; posts carry the buttons that fit their cart's state."""

    def __init__(self, lines=None):
        super().__init__(timeout=None)
        if lines is None:
            return
        st = {l["status"] for l in lines}
        pay = lines[0]["pay"]
        keep = {"mkt:silver", "mkt:cancel", "mkt:refund"} if "held" in st else {"mkt:deliver", "mkt:refund"} if "paid" in st else set()
        for item in list(self.children):
            if item.custom_id not in keep:
                self.remove_item(item)
            elif item.custom_id == "mkt:refund" and (pay != "balance" or not refundable(lines)):
                item.disabled = True

    @discord.ui.button(label="Delivered", style=discord.ButtonStyle.success, custom_id="mkt:deliver")
    async def deliver_btn(self, interaction, button):
        await _act(interaction, "deliver")

    @discord.ui.button(label="Silver received", style=discord.ButtonStyle.primary, custom_id="mkt:silver")
    async def silver_btn(self, interaction, button):
        await _act(interaction, "silver")

    @discord.ui.button(label="Cancel order", style=discord.ButtonStyle.secondary, custom_id="mkt:cancel")
    async def cancel_btn(self, interaction, button):
        await _act(interaction, "cancel")

    @discord.ui.button(label="Refund – item not available", style=discord.ButtonStyle.danger, custom_id="mkt:refund")
    async def refund_btn(self, interaction, button):
        await _ask_refund(interaction)


def view_for(lines):
    v = OrderView(lines)
    return v if v.children else None


async def _channel(cid):
    bot = _ctx["bot"]
    ch = bot.get_channel(cid)
    if ch is None:
        try:
            ch = await bot.fetch_channel(cid)
        except discord.HTTPException:
            return None
    return ch


async def post_order(lines):
    """New cart -> one post in Market Items Sold (and tell the buyer in a DM)."""
    cart = core.cart_of(lines[0])
    async with _ctx["get_pool"]().acquire() as conn:
        lines = await core.cart_lines(conn, cart)      # pick-up order
    if SOLD_CHANNEL_ID:
        ch = await _channel(SOLD_CHANNEL_ID)
        if ch is None:
            print(f"[market] Market Items Sold channel {SOLD_CHANNEL_ID} not found")
        else:
            msg = await ch.send(embed=order_embed(lines), view=view_for(lines), allowed_mentions=NO_PINGS)
            async with _ctx["get_pool"]().acquire() as conn:
                await core.set_cart_message(conn, cart, ch.id, msg.id)
    total = sum(l["total"] for l in lines)
    if lines[0]["status"] == "held":
        until = int(lines[0]["hold_until"].timestamp())
        await _dm(lines[0]["user_id"], f"🛒 Order #{cart}: **{cart_items_text(lines)}** is held for you until <t:{until}:f>. "
                                       f"Pay **{money(total)}** silver to an officer in game; they'll confirm it and hand you the items.")
    else:
        await _dm(lines[0]["user_id"], f"🛒 Order #{cart}: you bought **{cart_items_text(lines)}** for **{money(total)}** silver from your balance. "
                                       "An officer will hand it to you in game.")


async def _refresh_post(lines):
    o = next((l for l in lines if l.get("message_id")), None)
    if not o:
        return
    ch = await _channel(o["message_channel_id"])
    if ch is None:
        return
    try:
        msg = await ch.fetch_message(o["message_id"])
        await msg.edit(embed=order_embed(lines), view=view_for(lines))
    except discord.HTTPException as e:
        print(f"[market] couldn't update the post of order #{core.cart_of(o)}: {e}")


async def _dm(uid, text):
    try:
        user = _ctx["bot"].get_user(uid) or await _ctx["bot"].fetch_user(uid)
        await user.send(text)
    except (discord.HTTPException, AttributeError):
        pass   # DMs closed: the post in the channel is the record


async def _cart_here(interaction):
    async with _ctx["get_pool"]().acquire() as conn:
        return await core.cart_by_message(conn, interaction.message.id)


async def _act(interaction, what):
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)   # answer Discord within 3 seconds
    lines = await _cart_here(interaction)
    if not lines:
        await interaction.followup.send("❌ This order isn't in the database.", ephemeral=True)
        return
    cart = core.cart_of(lines[0])
    actor = (interaction.user.id, _ctx["nickname"](interaction.user))
    fn = {"deliver": core.deliver_cart, "silver": core.silver_received_cart, "cancel": core.cancel_cart}[what]
    try:
        async with _ctx["get_pool"]().acquire() as conn:
            async with conn.transaction():
                lines = await fn(conn, cart, actor)
    except core.OrderError as e:
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
        return
    try:
        await interaction.message.edit(embed=order_embed(lines), view=view_for(lines))
    except discord.HTTPException:
        pass
    done = {"deliver": "✅ Marked as delivered.", "silver": "✅ Silver received: now hand over the items and press Delivered.",
            "cancel": "❎ Order cancelled: the items are back on the market."}[what]
    await interaction.followup.send(done, ephemeral=True)
    uid = lines[0]["user_id"]
    if what == "cancel":
        await _dm(uid, f"❎ Order #{cart} ({cart_items_text(lines)}) was cancelled by an officer.")
    elif what == "deliver":
        given = [l for l in lines if l["status"] == "delivered"]
        await _dm(uid, f"✅ Order #{cart}: {cart_items_text(given)} handed over to you in game.")


async def _do_refund(interaction, cart, ids, post_id):
    actor = (interaction.user.id, _ctx["nickname"](interaction.user))
    try:
        async with _ctx["get_pool"]().acquire() as conn:
            async with conn.transaction():
                done, lines = await core.refund_lines(conn, cart, ids, actor)
    except core.OrderError as e:
        await interaction.edit_original_response(content=f"❌ {e}", view=None)
        return
    await _refresh_post(lines)
    back = sum(l["total"] for l in done)
    await interaction.edit_original_response(
        content=f"↩️ Refunded **{money(back)}** silver to {done[0]['username']} for {cart_items_text(done)}. "
                "Those items are off the market until the tab is published again.", view=None)
    await _dm(done[0]["user_id"], f"↩️ Order #{cart}: {cart_items_text(done)} wasn't available, so **{money(back)}** silver went back to your balance.")
    try:
        await _ctx["after_balance"]()
    except Exception:
        pass


class RefundConfirm(discord.ui.View):
    """One item left to refund: yes / no."""

    def __init__(self, cart, order_id, post_id):
        super().__init__(timeout=120)
        self.cart, self.order_id, self.post_id = cart, order_id, post_id

    @discord.ui.button(label="Yes, refund", style=discord.ButtonStyle.danger)
    async def yes(self, interaction, button):
        await interaction.response.defer()
        await _do_refund(interaction, self.cart, [self.order_id], self.post_id)

    @discord.ui.button(label="Keep the order", style=discord.ButtonStyle.secondary)
    async def no(self, interaction, button):
        await interaction.response.edit_message(content="Kept: nothing was changed.", view=None)


class RefundPick(discord.ui.View):
    """Several items: pick the ones that weren't in the bank, then Refund selected."""

    def __init__(self, cart, lines, post_id):
        super().__init__(timeout=180)
        self.cart, self.post_id, self.ids = cart, post_id, []
        opts = [discord.SelectOption(label=f"{l['place'] + ' · ' if l.get('place') else ''}{l['tab_name']} · {core.location(l['slot'])}"[:100],
                                     description=f"{item_text(l)} — {money(l['total'])}"[:100], value=str(l["id"])) for l in lines]
        sel = discord.ui.Select(placeholder="Which items weren't available?", min_values=1, max_values=len(opts), options=opts)
        sel.callback = self.picked
        self.sel = sel
        self.add_item(sel)

    async def picked(self, interaction):
        self.ids = [int(v) for v in self.sel.values]
        await interaction.response.defer()

    @discord.ui.button(label="Refund selected", style=discord.ButtonStyle.danger, row=1)
    async def go(self, interaction, button):
        if not self.ids:
            await interaction.response.send_message("Pick the items first.", ephemeral=True)
            return
        await interaction.response.defer()
        await _do_refund(interaction, self.cart, self.ids, self.post_id)

    @discord.ui.button(label="Keep the order", style=discord.ButtonStyle.secondary, row=1)
    async def no(self, interaction, button):
        await interaction.response.edit_message(content="Kept: nothing was changed.", view=None)


async def _ask_refund(interaction):
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    lines = await _cart_here(interaction)
    if not lines:
        await interaction.followup.send("❌ This order isn't in the database.", ephemeral=True)
        return
    if lines[0]["pay"] != "balance":
        await interaction.followup.send("❌ This order was paid with silver in game: no balance was taken, so the bot can't refund it.", ephemeral=True)
        return
    can = refundable(lines)
    if not can:
        await interaction.followup.send("❌ Nothing in this order can be refunded any more.", ephemeral=True)
        return
    cart = core.cart_of(lines[0])
    if len(can) == 1:
        l = can[0]
        await interaction.followup.send(f"Refund **{money(l['total'])}** silver to **{l['username']}** for {item_text(l)} "
                                        f"({l['place'] + ' · ' if l.get('place') else ''}{l['tab_name']} · {core.location(l['slot'])}, not available)?",
                                        view=RefundConfirm(cart, l["id"], interaction.message.id), ephemeral=True)
        return
    await interaction.followup.send(f"Order #{cart}: pick the items that weren't in the bank. Only those are refunded to **{can[0]['username']}**.",
                                    view=RefundPick(cart, can, interaction.message.id), ephemeral=True)


# ---------------------------------------------------------------- /market

@app_commands.command(name="market", description="Open the Desync guild market (sign-in link and password, only you see it)")
@app_commands.guild_only()
async def market_cmd(interaction: discord.Interaction):
    if not SITE_URL:
        await interaction.response.send_message("❌ The market isn't open yet.", ephemeral=True)
        return
    if GUILD_ID and interaction.guild_id != GUILD_ID:
        await interaction.response.send_message("❌ Use this in the Desync server.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    u = interaction.user
    async with _ctx["get_pool"]().acquire() as conn:
        tok, pw = await core.issue_access(conn, u.id, interaction.guild_id, u.name, _ctx["nickname"](u))
    link = f"{SITE_URL}/login/{tok}"
    text = (f"🛒 **Desync market**\n"
            f"Press **Open the market** below (the link works once, for {core.LINK_MINUTES} minutes). "
            f"You stay signed in for {core.SESSION_DAYS} days on that device.\n\n"
            f"On another device, go to {SITE_URL} and sign in with\n"
            f"username: `{u.name}`\npassword: `{pw}`\n(the password works for {core.PASSWORD_DAYS} days; run /market again any time for a new one)")
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Open the market", url=link))
    await interaction.followup.send(text, view=view, ephemeral=True)
    try:
        dm_view = discord.ui.View()
        dm_view.add_item(discord.ui.Button(label="Open the market", url=link))
        await u.send(text, view=dm_view)
    except discord.HTTPException:
        pass


# ---------------------------------------------------------------- setup

async def _member(uid, gid):
    """Display name if still in the server, else None (cached 10 minutes)."""
    hit = _members.get((gid, uid))
    if hit and time.time() - hit[1] < MEMBER_CACHE_SECONDS:
        return hit[0]
    guild = _ctx["bot"].get_guild(gid)
    m = guild.get_member(uid) if guild else None
    if guild and m is None:
        try:
            m = await guild.fetch_member(uid)
        except discord.HTTPException:
            m = None
    name = _ctx["nickname"](m) if m else None
    _members[(gid, uid)] = (name, time.time())
    return name


async def _expire_loop():
    while True:
        await asyncio.sleep(EXPIRE_CHECK_SECONDS)
        try:
            async with _ctx["get_pool"]().acquire() as conn:
                gone = await core.expire_holds(conn)
            carts = {}
            for o in gone:
                carts.setdefault(core.cart_of(o), []).append(o)
            for cart, part in carts.items():
                async with _ctx["get_pool"]().acquire() as conn:
                    lines = await core.cart_lines(conn, cart)
                await _refresh_post(lines)
                await _dm(part[0]["user_id"], f"⌛ Order #{cart} ({cart_items_text(part)}) was cancelled: the silver didn't arrive in time.")
        except Exception:
            traceback.print_exc()


async def setup(bot, get_pool, is_manager, nickname, after_balance):
    """Call once the database pool exists (in on_ready, before the commands are synced)."""
    first = not _ctx
    _ctx.update(bot=bot, get_pool=get_pool, is_manager=is_manager, nickname=nickname, after_balance=after_balance)
    async with get_pool().acquire() as conn:
        await core.ensure_schema(conn)
    if not first:
        return
    bot.add_view(OrderView())
    if bot.tree.get_command("market") is None:
        bot.tree.add_command(market_cmd)
    if SITE_URL:
        port = int(os.getenv("MARKET_PORT") or os.getenv("PORT") or 8080)
        ctx = market_web.Ctx(get_pool, _member, post_order, after_balance, SECRET, secure=SITE_URL.startswith("https://"),
                             hold_hours=HOLD_HOURS)
        _ctx["runner"] = await market_web.start(ctx, os.getenv("MARKET_HOST", "0.0.0.0,::"), port)
        bot.loop.create_task(_expire_loop())
    else:
        print("ℹ️ Market website off (MARKET_SITE_URL not set)")
    print("✅ Market ready")
