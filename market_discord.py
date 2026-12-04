"""Guild Marketplace, Discord side: /market (sign-in link + temporary password), the "Market Items Sold" posts with their
buttons, the expiry of silver holds, and starting the website (market_web.py). Rules and data: market_core.py.

Environment
  MARKET_SITE_URL         the shop's public address, e.g. https://desync-market.up.railway.app (unset = no shop)
  MARKET_SOLD_CHANNEL_ID  the "Market Items Sold" channel
  MARKET_SECRET           shared with the Desync dashboard (its MARKET_SECRET): lets "Publish to market" in
  MARKET_GUILD_ID         optional: the Desync server (default: the server /market is used in)
  MARKET_HOLD_HOURS       how long "Pay with silver" holds an item (default 24)
  MARKET_PORT / PORT      the website's port (default 8080); MARKET_HOST (default "0.0.0.0,::": IPv4 and IPv6; Python binds "::" IPv6-only)

Buttons on a post (MR only; found by the post's message id, so they keep working after a restart):
  paid with balance  -> Delivered · Refund - item not available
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


def paid_text(o):
    sale = f" — {o['sale_pct']}% off {money(o['full_unit'])} each" if o["sale_pct"] else ""
    if o["pay"] == "balance":
        parts = [f"payable {money(o['taken_payable'])}" if o["taken_payable"] else None,
                 f"PVE pending {money(o['taken_pve'])}" if o["taken_pve"] else None,
                 f"PVP pending {money(o['taken_pvp'])}" if o["taken_pvp"] else None]
        return f"**{money(o['total'])}** silver from balance ({' · '.join(p for p in parts if p)}){sale}"
    if o["status"] == "held":
        until = int(o["hold_until"].timestamp()) if o.get("hold_until") else None
        return f"🪙 **{money(o['total'])}** silver **in game** — waiting for payment" + (f", held until <t:{until}:f> (<t:{until}:R>)" if until else "") + sale
    return f"🪙 **{money(o['total'])}** silver in game — received{sale}"


def status_text(o):
    who = o.get("closed_by_name") or "?"
    return {"paid": "Waiting to be handed over" if o["pay"] == "balance" or o.get("silver_at") else "Waiting to be handed over",
            "held": "Waiting for the silver",
            "delivered": f"✅ Delivered by {who}",
            "refunded": f"↩️ Refunded by {who} (item not available)",
            "cancelled": "⌛ Cancelled: the silver didn't arrive in time" if who == "hold expired" else f"❎ Cancelled by {who}"}[o["status"]]


def order_embed(o):
    e = discord.Embed(title=f"🛒 Order #{o['id']} — {o['name']}", color=COLOR.get(o["status"], 0x5865F2))
    e.add_field(name="Buyer", value=f"<@{o['user_id']}> ({o['username']})", inline=False)
    e.add_field(name="Give", value=item_text(o), inline=False)
    e.add_field(name="From", value=f"{o['tab_name']} · slot {o['slot'] + 1}", inline=False)
    e.add_field(name="Paid", value=paid_text(o), inline=False)
    e.add_field(name="Status", value=status_text(o), inline=False)
    if o.get("unique_name"):
        e.set_thumbnail(url=f"https://render.albiononline.com/v1/item/{o['unique_name']}.png?quality={o.get('quality') or 1}&size=128")
    e.timestamp = o["created_at"]
    return e


class OrderView(discord.ui.View):
    """Persistent: one instance is registered at startup; posts carry the buttons that fit their order's state."""

    def __init__(self, order=None):
        super().__init__(timeout=None)
        if order is None:
            return
        st, pay = order["status"], order["pay"]
        keep = {"paid": {"mkt:deliver", "mkt:refund"}, "held": {"mkt:silver", "mkt:cancel", "mkt:refund"}}.get(st, set())
        for item in list(self.children):
            if item.custom_id not in keep:
                self.remove_item(item)
            elif item.custom_id == "mkt:refund" and pay != "balance":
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


def view_for(o):
    v = OrderView(o)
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


async def post_order(o):
    """New order -> post in Market Items Sold (and tell the buyer in a DM)."""
    if SOLD_CHANNEL_ID:
        ch = await _channel(SOLD_CHANNEL_ID)
        if ch is None:
            print(f"[market] Market Items Sold channel {SOLD_CHANNEL_ID} not found")
        else:
            msg = await ch.send(embed=order_embed(o), view=view_for(o), allowed_mentions=NO_PINGS)
            async with _ctx["get_pool"]().acquire() as conn:
                await core.set_message(conn, o["id"], ch.id, msg.id)
    if o["status"] == "held":
        until = int(o["hold_until"].timestamp())
        await _dm(o["user_id"], f"🛒 Order #{o['id']}: **{item_text(o)}** is held for you until <t:{until}:f>. "
                                f"Pay **{money(o['total'])}** silver to an officer in game; they'll confirm it and hand you the item.")
    else:
        await _dm(o["user_id"], f"🛒 Order #{o['id']}: you bought **{item_text(o)}** for **{money(o['total'])}** silver from your balance. "
                                "An officer will hand it to you in game.")


async def _refresh_post(o):
    if not o.get("message_id"):
        return
    ch = await _channel(o["message_channel_id"])
    if ch is None:
        return
    try:
        msg = await ch.fetch_message(o["message_id"])
        await msg.edit(embed=order_embed(o), view=view_for(o))
    except discord.HTTPException as e:
        print(f"[market] couldn't update the post of order #{o['id']}: {e}")


async def _dm(uid, text):
    try:
        user = _ctx["bot"].get_user(uid) or await _ctx["bot"].fetch_user(uid)
        await user.send(text)
    except (discord.HTTPException, AttributeError):
        pass   # DMs closed: the post in the channel is the record


async def _order_here(interaction):
    async with _ctx["get_pool"]().acquire() as conn:
        return await core.order_by_message(conn, interaction.message.id)


async def _act(interaction, what):
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)   # answer Discord within 3 seconds
    o = await _order_here(interaction)
    if not o:
        await interaction.followup.send("❌ This order isn't in the database.", ephemeral=True)
        return
    actor = (interaction.user.id, _ctx["nickname"](interaction.user))
    fn = {"deliver": core.deliver, "silver": core.silver_received, "cancel": core.cancel}[what]
    try:
        async with _ctx["get_pool"]().acquire() as conn:
            async with conn.transaction():
                o = await fn(conn, o["id"], actor)
    except core.OrderError as e:
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
        return
    try:
        await interaction.message.edit(embed=order_embed(o), view=view_for(o))
    except discord.HTTPException:
        pass
    done = {"deliver": "✅ Marked as delivered.", "silver": "✅ Silver received: now hand over the item and press Delivered.",
            "cancel": "❎ Order cancelled: the item is back on the market."}[what]
    await interaction.followup.send(done, ephemeral=True)
    if what == "cancel":
        await _dm(o["user_id"], f"❎ Order #{o['id']} ({item_text(o)}) was cancelled by an officer.")
    elif what == "deliver":
        await _dm(o["user_id"], f"✅ Order #{o['id']}: {item_text(o)} was handed over to you in game.")


class RefundConfirm(discord.ui.View):
    def __init__(self, order_id, post_id):
        super().__init__(timeout=120)
        self.order_id, self.post_id = order_id, post_id

    @discord.ui.button(label="Yes, refund", style=discord.ButtonStyle.danger)
    async def yes(self, interaction, button):
        await interaction.response.defer()
        actor = (interaction.user.id, _ctx["nickname"](interaction.user))
        try:
            async with _ctx["get_pool"]().acquire() as conn:
                async with conn.transaction():
                    o = await core.refund(conn, self.order_id, actor)
        except core.OrderError as e:
            await interaction.edit_original_response(content=f"❌ {e}", view=None)
            return
        await _refresh_post(o)
        await interaction.edit_original_response(content=f"↩️ Refunded **{money(o['total'])}** silver to {o['username']}. The item is off the market until the tab is published again.", view=None)
        await _dm(o["user_id"], f"↩️ Order #{o['id']} ({item_text(o)}): the item wasn't available, so **{money(o['total'])}** silver went back to your balance.")
        try:
            await _ctx["after_balance"]()
        except Exception:
            pass

    @discord.ui.button(label="Keep the order", style=discord.ButtonStyle.secondary)
    async def no(self, interaction, button):
        await interaction.response.edit_message(content="Kept: nothing was changed.", view=None)


async def _ask_refund(interaction):
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    o = await _order_here(interaction)
    if not o:
        await interaction.followup.send("❌ This order isn't in the database.", ephemeral=True)
        return
    if o["pay"] != "balance":
        await interaction.followup.send("❌ This order was paid with silver in game: no balance was taken, so the bot can't refund it.", ephemeral=True)
        return
    if o["status"] != "paid":
        await interaction.followup.send(f"❌ This order is already {o['status']}.", ephemeral=True)
        return
    await interaction.followup.send(f"Refund **{money(o['total'])}** silver to **{o['username']}** for {item_text(o)} (item not available)?",
                                    view=RefundConfirm(o["id"], interaction.message.id), ephemeral=True)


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
            for o in gone:
                await _refresh_post(o)
                await _dm(o["user_id"], f"⌛ Order #{o['id']} ({item_text(o)}) was cancelled: the silver didn't arrive in time.")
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
