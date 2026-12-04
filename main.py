import discord
from discord import app_commands
from discord.ext import commands
import asyncpg
import os
import re
import asyncio
import csv
import io
import traceback
from datetime import datetime, timezone

import dashboard_splits  # loot splits sent by the Desync Management Dashboard (see README)
import market_discord    # Guild Marketplace: /market, the shop website, Market Items Sold (see README)
import ledger            # every balance change: balance, PVE / PVP pending, history (see README)

# Bot setup
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Config
ECONOMY_MANAGER_ROLES = ["MR"]
BALANCE_CHANNEL_ID = int(os.getenv("BALANCE_CHANNEL_ID", 0))
USERS_PER_MESSAGE = 20
ADD_CONFIRM_ABOVE = 50_000_000      # /add and /massadd ask "are you sure?" above this amount
REPORT_STATE_KEY = "balance_report"  # bot_state: "<channel id>:<message id>,<message id>,..."
BACKUP_CHANNEL_ID = int(os.getenv("BACKUP_CHANNEL_ID", 0) or 0)  # daily backup; empty = the balance channel
BACKUP_STATE_KEY = "daily_backup"    # bot_state: UTC date of the last daily backup
BACKUP_CHECK_SECONDS = 1800          # look every 30 min whether today's backup was posted

CONTENT_CHOICES = [app_commands.Choice(name="PVE", value="pve"), app_commands.Choice(name="PVP", value="pvp"),
                   app_commands.Choice(name="Instant (other services, payable now)", value="instant")]
SALE_CHOICES = [app_commands.Choice(name="PVE", value="pve"), app_commands.Choice(name="PVP", value="pvp")]

db_pool = None
_started = False          # on_ready runs again after reconnects: start everything only once

# ==================== EVENTS ====================
@bot.event
async def on_ready():
    global db_pool, _started
    print(f'✅ {bot.user} is online!')
    if _started:
        return
    _started = True

    db_pool = await asyncpg.create_pool(os.getenv("DATABASE_URL"))
    async with db_pool.acquire() as conn:
        await ledger.ensure_schema(conn)
    print("✅ Connected to PostgreSQL")

    # Dashboard splits: its tables, the Confirm / Cancel / Undo buttons and the webhook message listener
    await dashboard_splits.setup(bot, lambda: db_pool, has_economy_permission, nickname, request_report)

    # Guild Marketplace: its tables, /market, the order buttons and (with MARKET_SITE_URL) the shop website
    await market_discord.setup(bot, lambda: db_pool, has_economy_permission, nickname, request_report)

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} command(s)")
    except Exception as e:
        print(e)

    # No timed report: every balance change refreshes the one report. Refresh once at startup so it's current after a restart.
    try:
        await send_balance_report()
    except Exception:
        traceback.print_exc()

    if BACKUP_CHANNEL_ID or BALANCE_CHANNEL_ID:
        bot.loop.create_task(daily_backup_task())

async def daily_backup_task():
    while True:
        try:
            await post_daily_backup()
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(BACKUP_CHECK_SECONDS)

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """A clear message instead of "The application did not respond"."""
    if isinstance(error, app_commands.NoPrivateMessage):
        text = "❌ Use this command in the server."
    else:
        err = getattr(error, "original", error)
        traceback.print_exception(type(err), err, err.__traceback__)
        text = f"❌ Something went wrong: {err}"[:1900]
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException:
        pass

# ==================== HELPERS ====================
def nickname(user):
    """Server nickname first, then global Discord display name, then username."""
    return getattr(user, "nick", None) or getattr(user, "global_name", None) or user.name

def has_economy_permission(interaction: discord.Interaction) -> bool:
    user_roles = [role.name for role in getattr(interaction.user, "roles", [])]
    return any(role_name in user_roles for role_name in ECONOMY_MANAGER_ROLES)

def actor(interaction):
    return (interaction.user.id, nickname(interaction.user))

def fmt_line(idx, r):
    extra = ledger.describe(r["balance"], {"pve": r["pve"], "pvp": r["pvp"]})
    return f"`{idx:2d}.` **{r['username']}** — **{r['balance']:,} silver**" + (f" {extra}" if extra else "")

def balance_pages(rows, title="📋 All Player Balances", footer_time=False):
    """Embeds of USERS_PER_MESSAGE players each (payable / pending shown when not everything is payable)."""
    if not rows:
        return [discord.Embed(title=title, description="No balances yet.", color=0x00AAFF)]
    pages = []
    total_pages = (len(rows) + USERS_PER_MESSAGE - 1) // USERS_PER_MESSAGE
    for i in range(0, len(rows), USERS_PER_MESSAGE):
        desc = "\n".join(fmt_line(idx, r) for idx, r in enumerate(rows[i:i + USERS_PER_MESSAGE], i + 1))
        embed = discord.Embed(title=f"{title} (Page {i // USERS_PER_MESSAGE + 1}/{total_pages})", description=desc[:4096], color=0x00AAFF)
        foot = f"Total users: {len(rows)} | Total silver: {sum(r['balance'] for r in rows):,}"
        if footer_time:
            foot += f" | Updated {datetime.now().strftime('%Y-%m-%d %H:%M')} UTC"
        embed.set_footer(text=foot)
        pages.append(embed)
    return pages

async def get_all_balances():
    async with db_pool.acquire() as conn:
        return await ledger.all_breakdowns(conn)

_report_lock = asyncio.Lock()
_report_task = None

async def send_balance_report():
    """Keep ONE report in the balance channel and edit it in place (re-posted only if it was deleted or needs more pages)."""
    if not BALANCE_CHANNEL_ID:
        return
    channel = bot.get_channel(BALANCE_CHANNEL_ID)
    if not channel:
        return
    async with _report_lock:
        pages = balance_pages(await get_all_balances(), footer_time=True)
        async with db_pool.acquire() as conn:
            saved = await ledger.get_state(conn, REPORT_STATE_KEY) or ""
        ch_id, _, ids = saved.partition(":")
        ids = [int(x) for x in ids.split(",") if x.isdigit()] if ch_id == str(channel.id) else []
        msgs = []
        for mid in ids:
            try:
                msgs.append(await channel.fetch_message(mid))
            except discord.HTTPException:
                msgs = None
                break
        if msgs is not None and len(msgs) == len(pages):
            for msg, embed in zip(msgs, pages):
                await msg.edit(embed=embed)
            return
        for msg in msgs or []:   # page count changed or a page was deleted: post a fresh report
            try:
                await msg.delete()
            except discord.HTTPException:
                pass
        new_ids = []
        for embed in pages:
            new_ids.append((await channel.send(embed=embed)).id)
            await asyncio.sleep(0.5)
        async with db_pool.acquire() as conn:
            await ledger.set_state(conn, REPORT_STATE_KEY, f"{channel.id}:" + ",".join(map(str, new_ids)))

def backup_file(rows, day):
    """CSV of every balance, enough to rebuild the database by hand."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["user_id", "username", "balance", "payable", "pve_pending", "pvp_pending"])
    for r in rows:
        writer.writerow([r["user_id"], r["username"], r["balance"], r["payable"], r["pve"], r["pvp"]])
    return discord.File(io.BytesIO(buf.getvalue().encode("utf-8")), filename=f"balances_{day}.csv")

async def post_daily_backup(today=None):
    """Post ONE new balance snapshot per UTC day (never edited or deleted), so Discord keeps a daily history
    even if the database is lost. Returns True when it posted."""
    channel_id = BACKUP_CHANNEL_ID or BALANCE_CHANNEL_ID
    channel = bot.get_channel(channel_id) if channel_id else None
    if not channel:
        return False
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    async with db_pool.acquire() as conn:
        if await ledger.get_state(conn, BACKUP_STATE_KEY) == today:
            return False
    rows = await get_all_balances()
    total = sum(r["balance"] for r in rows)
    await channel.send(
        f"📦 **Daily balance backup — {today}** · {len(rows)} players · **{total:,} silver** in total. "
        "Full list attached (user id, name, balance, payable, PVE / PVP pending).",
        file=backup_file(rows, today),
    )
    async with db_pool.acquire() as conn:
        await ledger.set_state(conn, BACKUP_STATE_KEY, today)
    return True

async def request_report():
    """Refresh the report a moment after a change (several quick changes = one refresh)."""
    global _report_task
    if _report_task and not _report_task.done():
        return

    async def later():
        await asyncio.sleep(3)
        try:
            await send_balance_report()
        except Exception:
            traceback.print_exc()
    _report_task = asyncio.create_task(later())

class ConfirmView(discord.ui.View):
    """Yes / Cancel that only the person who ran the command can press."""

    def __init__(self, author_id, yes_label="Yes", timeout=60):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.confirmed = False
        self.yes.label = yes_label

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ Only the person who ran the command can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = True
        await interaction.response.edit_message(view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="❎ Cancelled. Nothing was changed.", view=None)
        self.stop()

async def ask(interaction, text, yes_label="Yes"):
    """Private "are you sure?" -> True when the command's author presses Yes within 60 seconds."""
    view = ConfirmView(interaction.user.id, yes_label)
    if interaction.response.is_done():
        msg = await interaction.followup.send(text, view=view, ephemeral=True, wait=True)
    else:
        await interaction.response.send_message(text, view=view, ephemeral=True)
        msg = None
    timed_out = await view.wait()
    if timed_out and not view.confirmed:
        try:
            if msg is not None:
                await msg.edit(content="⌛ Timed out. Nothing was changed.", view=None)
            else:
                await interaction.edit_original_response(content="⌛ Timed out. Nothing was changed.", view=None)
        except discord.HTTPException:
            pass
    return view.confirmed

async def reply(interaction, text, **kw):
    """Public answer, whether or not the command already responded (e.g. after an "are you sure?")."""
    if interaction.response.is_done():
        await interaction.followup.send(text, **kw)
    else:
        await interaction.response.send_message(text, **kw)

async def mr_only(interaction):
    if has_economy_permission(interaction):
        return True
    await interaction.response.send_message("❌ MR only.", ephemeral=True)
    return False

async def positive(interaction, amount):
    if amount > 0:
        return True
    await interaction.response.send_message("❌ Amount must be positive!", ephemeral=True)
    return False

async def not_bot(interaction, user):
    if not user.bot:
        return True
    await interaction.response.send_message("❌ Bots can't hold silver.", ephemeral=True)
    return False

def explicit_mentions(message):
    """Users really mentioned in the message text: no bots, and not someone only pinged because the message replies to them."""
    out = []
    for u in message.mentions:
        if u.bot:
            continue
        if f"<@{u.id}>" in message.content or f"<@!{u.id}>" in message.content:
            out.append(u)
    return out

async def mentioned_users(interaction, message_link):
    """-> (message, users) from a message link, or (None, None) after telling the MR what's wrong."""
    match = re.search(r'/channels/(\d+)/(\d+)/(\d+)', message_link)
    if not match:
        await interaction.followup.send("❌ Invalid link.")
        return None, None
    _, channel_id, message_id = match.groups()
    try:
        channel = await bot.fetch_channel(int(channel_id))
        message = await channel.fetch_message(int(message_id))
    except discord.HTTPException as e:
        await interaction.followup.send(f"❌ Couldn't open that message: {e}")
        return None, None
    users = explicit_mentions(message)
    if not users:
        await interaction.followup.send("❌ No users mentioned.")
        return None, None
    return message, users

# ==================== COMMANDS ====================

@bot.tree.command(name="balance", description="Check balance")
@app_commands.guild_only()
@app_commands.describe(user="User (optional)")
async def balance(interaction: discord.Interaction, user: discord.Member = None):
    target = user or interaction.user
    async with db_pool.acquire() as conn:
        b = await ledger.breakdown(conn, target.id)
    extra = ""
    if b["pve"] or b["pvp"]:
        later = " · ".join(f"{ledger.LABEL[c]} {b[c]:,} after the next {ledger.LABEL[c]} loot sale" for c in ledger.PENDING if b[c])
        extra = f"\n**{b['payable']:,}** payable now · {later}"
    if target == interaction.user:
        await interaction.response.send_message(f"💰 **{nickname(target)}**, your balance is **{b['balance']:,} silver**.{extra}")
    else:
        await interaction.response.send_message(f"💰 **{nickname(target)}** has **{b['balance']:,} silver**.{extra}")

@bot.tree.command(name="give", description="Give silver")
@app_commands.guild_only()
@app_commands.describe(user="Recipient", amount="Amount")
async def give(interaction: discord.Interaction, user: discord.Member, amount: int):
    if not await positive(interaction, amount) or not await not_bot(interaction, user):
        return
    if user.id == interaction.user.id:
        await interaction.response.send_message("❌ You can't give silver to yourself.", ephemeral=True)
        return
    try:
        async with db_pool.acquire() as conn:
            async with conn.transaction():   # check + both updates in one step: two /give at once can't overdraw
                await ledger.transfer(conn, interaction.user.id, nickname(interaction.user), user.id, nickname(user), amount, actor(interaction))
    except ledger.NotEnough:
        await interaction.response.send_message("❌ Not enough silver!", ephemeral=True)
        return
    await interaction.response.send_message(f"✅ Gave **{amount:,} silver** to **{nickname(user)}**!")
    await request_report()

@bot.tree.command(name="add", description="Add silver (MR only)")
@app_commands.guild_only()
@app_commands.describe(user="Target", amount="Amount", content="PVE / PVP: payable after that loot is sold. Instant: payable now (other services)",
                       reason="Optional note for the history")
@app_commands.choices(content=CONTENT_CHOICES)
async def add(interaction: discord.Interaction, user: discord.Member, amount: int, content: app_commands.Choice[str], reason: str = None):
    if not await mr_only(interaction) or not await positive(interaction, amount) or not await not_bot(interaction, user):
        return
    if amount > ADD_CONFIRM_ABOVE and not await ask(interaction, f"⚠️ Add **{amount:,} silver** ({content.name}) to **{nickname(user)}**? That's more than {ADD_CONFIRM_ABOVE:,}.", "Yes, add it"):
        return
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await ledger.credit(conn, user.id, nickname(user), amount, content.value, "add", reason, actor(interaction))
    when = " (payable now)" if content.value == "instant" else f" ({ledger.LABEL[content.value]}: payable after the next {ledger.LABEL[content.value]} loot sale)"
    await reply(interaction, f"✅ Added **{amount:,} silver** to **{nickname(user)}**{when}.")
    await request_report()

@bot.tree.command(name="remove", description="Pay out / remove silver (MR only)")
@app_commands.guild_only()
@app_commands.describe(user="Target", amount="Amount paid out")
async def remove(interaction: discord.Interaction, user: discord.Member, amount: int):
    if not await mr_only(interaction) or not await positive(interaction, amount):
        return
    async with db_pool.acquire() as conn:
        b = await ledger.breakdown(conn, user.id)
    if amount > b["balance"]:
        await interaction.response.send_message(f"❌ **{nickname(user)}** only has **{b['balance']:,} silver**. Nothing was paid out.", ephemeral=True)
        return
    if amount > b["payable"]:
        waiting = " · ".join(f"{ledger.LABEL[c]} pending {b[c]:,}" for c in ledger.PENDING if b[c])
        if not await ask(interaction, f"⚠️ Only **{b['payable']:,}** of **{nickname(user)}**'s silver is payable ({waiting}: from content after the last loot sale). "
                                      f"Pay out **{amount:,}** anyway?", "Pay anyway"):
            return
    try:
        async with db_pool.acquire() as conn:
            async with conn.transaction():
                _, left = await ledger.debit(conn, user.id, nickname(user), amount, "payout", None, actor(interaction), exact=True)
    except ledger.NotEnough as e:
        await reply(interaction, f"❌ **{nickname(user)}** only has **{e.have:,} silver** now. Nothing was paid out.")
        return
    await reply(interaction, f"💸 Paid out **{amount:,} silver** to **{nickname(user)}** ({left:,} left).")
    await request_report()

@bot.tree.command(name="fixbalance", description="Correct a balance to an exact amount (MR only)")
@app_commands.guild_only()
@app_commands.describe(user="Target", new_balance="What their balance should be", reason="Why (saved in the history)",
                       content="Raising: which kind of silver is added (default Instant). Lowering: that kind's pending is corrected first")
@app_commands.choices(content=CONTENT_CHOICES)
async def fixbalance(interaction: discord.Interaction, user: discord.Member, new_balance: int, reason: str,
                     content: app_commands.Choice[str] = None):
    if not await mr_only(interaction) or not await not_bot(interaction, user):
        return
    if new_balance < 0:
        await interaction.response.send_message("❌ A balance can't be negative.", ephemeral=True)
        return
    kind = content.value if content else "instant"
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            old, new = await ledger.set_balance(conn, user.id, nickname(user), new_balance, "correction", reason, actor(interaction), kind)
    if old == new:
        await interaction.response.send_message(f"ℹ️ **{nickname(user)}** already has **{new:,} silver**. Nothing changed.", ephemeral=True)
        return
    await interaction.response.send_message(f"🛠️ Corrected **{nickname(user)}**: **{old:,}** → **{new:,} silver** ({reason}).")
    await request_report()

@bot.tree.command(name="clearbalance", description="Clear balance to 0 (MR only)")
@app_commands.guild_only()
@app_commands.describe(user="Target")
async def clearbalance(interaction: discord.Interaction, user: discord.Member):
    if not await mr_only(interaction):
        return
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await ledger.set_balance(conn, user.id, nickname(user), 0, "clear", None, actor(interaction))
    await interaction.response.send_message(f"✅ Cleared **{nickname(user)}**'s balance to 0.")
    await request_report()

@bot.tree.command(name="allbalances", description="Show all balances")
@app_commands.guild_only()
async def allbalances(interaction: discord.Interaction):
    await interaction.response.defer()
    data = await get_all_balances()
    if not data:
        await interaction.followup.send("No balances yet!")
        return
    for embed in balance_pages(data):
        await interaction.followup.send(embed=embed)
        await asyncio.sleep(0.5)

@bot.tree.command(name="forcebalance", description="Refresh the balance report in the channel (MR only)")
@app_commands.guild_only()
async def forcebalance(interaction: discord.Interaction):
    if not await mr_only(interaction):
        return
    await interaction.response.defer()
    await send_balance_report()
    await interaction.followup.send("✅ Balance report refreshed in the channel!")

@bot.tree.command(name="massadd", description="Add silver to ALL mentioned users (MR only)")
@app_commands.guild_only()
@app_commands.describe(message_link="Discord message link", amount="Amount of silver",
                       content="PVE / PVP: payable after that loot is sold. Instant: payable now")
@app_commands.choices(content=CONTENT_CHOICES)
async def massadd(interaction: discord.Interaction, message_link: str, amount: int, content: app_commands.Choice[str]):
    if not await mr_only(interaction) or not await positive(interaction, amount):
        return
    await interaction.response.defer()
    message, users = await mentioned_users(interaction, message_link)
    if not users:
        return
    if amount > ADD_CONFIRM_ABOVE and not await ask(interaction, f"⚠️ Add **{amount:,} silver** ({content.name}) to each of **{len(users)}** users? That's more than {ADD_CONFIRM_ABOVE:,} each.", "Yes, add it"):
        return
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            for user in users:
                await ledger.credit(conn, user.id, nickname(user), amount, content.value, "massadd", message.jump_url, actor(interaction))
    await interaction.followup.send(f"✅ Added **{amount:,} silver** to **{len(users)}** users!")
    await request_report()

@bot.tree.command(name="massremove", description="Remove silver from ALL mentioned users (MR only)")
@app_commands.guild_only()
@app_commands.describe(message_link="Discord message link", amount="Amount of silver to remove")
async def massremove(interaction: discord.Interaction, message_link: str, amount: int):
    if not await mr_only(interaction) or not await positive(interaction, amount):
        return
    await interaction.response.defer()
    message, users = await mentioned_users(interaction, message_link)
    if not users:
        return
    removed, total, short = 0, 0, []
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            for user in users:
                taken, _ = await ledger.debit(conn, user.id, nickname(user), amount, "mass remove", message.jump_url, actor(interaction))
                if taken:
                    removed += 1
                    total += taken
                if taken < amount:
                    short.append(f"{nickname(user)} ({taken:,})")
    text = f"✅ Removed **{total:,} silver** in total from **{removed}** users."
    if short:
        text += f"\nHad less than {amount:,}: " + ", ".join(short)
    await interaction.followup.send(text[:2000])
    await request_report()

@bot.tree.command(name="massclear", description="Clear balance for ALL mentioned users (MR only)")
@app_commands.guild_only()
@app_commands.describe(message_link="Discord message link")
async def massclear(interaction: discord.Interaction, message_link: str):
    if not await mr_only(interaction):
        return
    await interaction.response.defer()
    message, users = await mentioned_users(interaction, message_link)
    if not users:
        return
    cleared = 0
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            for user in users:
                old, _ = await ledger.set_balance(conn, user.id, nickname(user), 0, "clear", message.jump_url, actor(interaction))
                cleared += bool(old)
    await interaction.followup.send(f"✅ Cleared balance for **{cleared}** users.")
    await request_report()

@bot.tree.command(name="leaderboard", description="Show top 10 richest players")
@app_commands.guild_only()
async def leaderboard(interaction: discord.Interaction):
    data = await get_all_balances()
    if not data:
        await interaction.response.send_message("No data yet!")
        return
    desc = "\n".join([f"`{i:2d}.` **{r['username']}** — **{r['balance']:,} silver**" for i, r in enumerate(data[:10], 1)])
    embed = discord.Embed(title="🏆 Richest Players", description=desc, color=0xFFD700)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="history", description="A player's last 25 balance changes (yours, or anyone's for MR)")
@app_commands.guild_only()
@app_commands.describe(user="Player (MR only for someone else)")
async def history(interaction: discord.Interaction, user: discord.Member = None):
    target = user or interaction.user
    if target.id != interaction.user.id and not has_economy_permission(interaction):
        await interaction.response.send_message("❌ You can only see your own history (MR can see anyone's).", ephemeral=True)
        return
    async with db_pool.acquire() as conn:
        rows = await ledger.history(conn, target.id)
    if not rows:
        await interaction.response.send_message(f"No history for **{nickname(target)}** yet.", ephemeral=True)
        return
    lines = []
    for r in rows:
        what = r["kind"] + (f" {ledger.LABEL.get(r['content'], r['content'])}" if r["content"] else "")
        bits = [b for b in (r["reason"], f"by {r['actor_name']}" if r["actor_name"] else None) if b]
        delta = "  ±0" if r["delta"] == 0 else f"{r['delta']:+,}"
        lines.append(f"`{r['created_at'].strftime('%m/%d %H:%M')}` **{delta}** {what}" + (f" — {', '.join(bits)}" if bits else "")
                     + f" → {r['balance_after']:,}")
    embed = discord.Embed(title=f"📜 {nickname(target)} — last {len(rows)} changes", description="\n".join(lines)[:4096], color=0x8899AA)
    embed.set_footer(text="Times in UTC")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="payable", description="What can be paid out now, and what waits for the next PVE / PVP loot sale")
@app_commands.guild_only()
async def payable_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    data = await get_all_balances()
    pay = [r for r in data if r["payable"] > 0]
    pay.sort(key=lambda r: -r["payable"])
    totals = {k: sum(r[k] for r in data) for k in ("payable", "pve", "pvp")}
    head = (f"💰 Payable now: **{totals['payable']:,}** silver to **{len(pay)}** players\n"
            f"⏳ PVE pending: **{totals['pve']:,}** · PVP pending: **{totals['pvp']:,}** (payable after `/lootsold pve` / `/lootsold pvp`)")
    if not pay:
        await interaction.followup.send(head)
        return
    for i in range(0, len(pay), USERS_PER_MESSAGE):
        chunk = pay[i:i + USERS_PER_MESSAGE]
        desc = "\n".join(f"`{idx:2d}.` **{r['username']}** — **{r['payable']:,}**" + (f" (of {r['balance']:,})" if r["balance"] != r["payable"] else "")
                         for idx, r in enumerate(chunk, i + 1))
        await interaction.followup.send(head if i == 0 else None, embed=discord.Embed(title="💸 Payable now", description=desc, color=0x2ECC71))
        await asyncio.sleep(0.5)

@bot.tree.command(name="lootsold", description="The guild sold this loot: its pending silver becomes payable (MR only)")
@app_commands.guild_only()
@app_commands.describe(content="Which loot was sold")
@app_commands.choices(content=SALE_CHOICES)
async def lootsold(interaction: discord.Interaction, content: app_commands.Choice[str]):
    if not await mr_only(interaction):
        return
    async with db_pool.acquire() as conn:
        n, total = await ledger.pending_totals(conn, content.value)
    if not n:
        await interaction.response.send_message(f"ℹ️ No {content.name} silver is pending. Nothing to do.", ephemeral=True)
        return
    if not await ask(interaction, f"Mark **{total:,}** {content.name} silver for **{n}** players as payable (the {content.name} loot was sold)?", "Yes, it's sold"):
        return
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            n, total = await ledger.loot_sold(conn, content.value, actor(interaction))
    await reply(interaction, f"✅ {content.name} loot sold: **{total:,} silver** for **{n}** players is now payable.")
    await request_report()

@bot.tree.command(name="refreshnames", description="Update saved names to current nicknames (MR only)")
@app_commands.guild_only()
async def refreshnames(interaction: discord.Interaction):
    if not await mr_only(interaction):
        return
    await interaction.response.defer()
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id, username FROM balances")
    updated = 0
    not_in_server = 0
    for row in rows:
        member = interaction.guild.get_member(row["user_id"])
        if member is None:
            try:
                member = await interaction.guild.fetch_member(row["user_id"])
            except discord.HTTPException:
                not_in_server += 1
                continue
        new_name = nickname(member)
        if new_name != row["username"]:
            # Only the name label changes; balances are never touched here.
            async with db_pool.acquire() as conn:
                await conn.execute("UPDATE balances SET username = $1 WHERE user_id = $2", new_name, row["user_id"])
            updated += 1
    await interaction.followup.send(
        f"✅ Updated **{updated}** of **{len(rows)}** names."
        + (f" {not_in_server} user(s) are no longer in this server and kept their old name." if not_in_server else "")
    )
    await request_report()

async def find_left_players(guild):
    """Balance rows whose Discord user is no longer a member of this server."""
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id, username, balance FROM balances ORDER BY balance DESC")
    left = []
    for row in rows:
        if guild.get_member(row["user_id"]):
            continue
        try:
            await guild.fetch_member(row["user_id"])
        except discord.NotFound:
            left.append(row)  # Discord confirms they're not in the server
        except discord.HTTPException:
            pass  # Discord hiccup: never treat an unknown as "left"
    return left

def left_players_file(rows):
    """CSV record (user_id, username, balance) so removed balances can be restored."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["user_id", "username", "balance"])
    for row in rows:
        writer.writerow([row["user_id"], row["username"], row["balance"]])
    data = io.BytesIO(buf.getvalue().encode("utf-8"))
    return discord.File(data, filename=f"removed_balances_{datetime.now().strftime('%Y-%m-%d_%H%M')}.csv")

def left_players_embeds(left):
    """Every player no longer in the server, 20 per page, with the total silver."""
    total = sum(r["balance"] for r in left)
    pages = []
    total_pages = (len(left) + USERS_PER_MESSAGE - 1) // USERS_PER_MESSAGE
    for i in range(0, len(left), USERS_PER_MESSAGE):
        chunk = left[i:i + USERS_PER_MESSAGE]
        desc = ""
        for idx, row in enumerate(chunk, i + 1):
            desc += f"`{idx:2d}.` **{row['username']}** — **{row['balance']:,} silver**\n"
        embed = discord.Embed(
            title=f"🚪 Players No Longer in Server (Page {i // USERS_PER_MESSAGE + 1}/{total_pages})",
            description=desc,
            color=0xFF5555,
        )
        embed.set_footer(text=f"Players: {len(left)} | Total silver: {total:,}")
        pages.append(embed)
    return pages

@bot.tree.command(name="leftplayers", description="List players no longer in this server and their total silver (MR only)")
@app_commands.guild_only()
async def leftplayers(interaction: discord.Interaction):
    if not await mr_only(interaction):
        return
    await interaction.response.defer()
    left = await find_left_players(interaction.guild)
    if not left:
        await interaction.followup.send("✅ Everyone in the balance list is still in this server.")
        return
    for embed in left_players_embeds(left):
        await interaction.followup.send(embed=embed)
        await asyncio.sleep(0.5)
    total = sum(r["balance"] for r in left)
    await interaction.followup.send(
        f"🚪 **{len(left)}** player(s) no longer in this server, holding **{total:,} silver** in total. "
        "Full list attached. Nothing was deleted.",
        file=left_players_file(left),
    )

@bot.tree.command(name="purgeleft", description="List and delete balances of players no longer in this server (MR only)")
@app_commands.guild_only()
async def purgeleft(interaction: discord.Interaction):
    if not await mr_only(interaction):
        return
    await interaction.response.defer()

    left = await find_left_players(interaction.guild)
    if not left:
        await interaction.followup.send("✅ Everyone in the balance list is still in this server. Nothing to delete.")
        return

    total = sum(r["balance"] for r in left)
    for embed in left_players_embeds(left):
        await interaction.followup.send(embed=embed)
        await asyncio.sleep(0.5)
    view = ConfirmView(interaction.user.id, "Delete these balances")
    msg = await interaction.followup.send(
        content=(
            f"⚠️ **{len(left)}** player(s) no longer in this server, holding **{total:,} silver** in total.\n"
            "Press **Delete these balances** within 60 seconds to remove them. This can't be undone, "
            "so a record is attached and will also go to the backup channel."
        ),
        file=left_players_file(left), view=view, wait=True,
    )

    timed_out = await view.wait()
    if not view.confirmed:
        if timed_out:
            await msg.edit(content="⌛ Timed out. Nothing was deleted.", view=None)
        return

    # Check again right before deleting, in case someone rejoined meanwhile.
    left = await find_left_players(interaction.guild)
    if not left:
        await interaction.followup.send("✅ Everyone has rejoined since the preview. Nothing was deleted.")
        return
    ids = [r["user_id"] for r in left]
    total = sum(r["balance"] for r in left)

    channel = bot.get_channel(BALANCE_CHANNEL_ID) if BALANCE_CHANNEL_ID else None
    if channel:
        try:
            await channel.send(
                f"🗑️ **{nickname(interaction.user)}** removed balances for **{len(ids)}** player(s) no longer in the server (**{total:,} silver**). Record attached.",
                file=left_players_file(left),
            )
        except discord.HTTPException:
            pass  # The record is still attached to the reply below.

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await ledger.forget(conn, ids, actor(interaction))

    await interaction.followup.send(
        f"✅ Deleted balances for **{len(ids)}** player(s) (**{total:,} silver**). Record attached.",
        file=left_players_file(left),
    )
    await request_report()

@bot.tree.command(name="sync", description="Force sync commands (MR only)")
@app_commands.guild_only()
async def sync(interaction: discord.Interaction):
    if not await mr_only(interaction):
        return
    await bot.tree.sync()
    await interaction.response.send_message("✅ Commands synced!")

# Run the bot
if __name__ == "__main__":
    TOKEN = os.getenv("DISCORD_TOKEN")
    if not TOKEN:
        TOKEN = input("Enter your Discord Bot Token: ")
    bot.run(TOKEN)
