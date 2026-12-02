import discord
from discord import app_commands
from discord.ext import commands
import asyncpg
import os
import re
import asyncio
import csv
import io
from datetime import datetime

import dashboard_splits  # loot splits sent by the Desync Management Dashboard (see README)

# Bot setup
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Config
ECONOMY_MANAGER_ROLES = ["MR"]
BALANCE_CHANNEL_ID = int(os.getenv("BALANCE_CHANNEL_ID", 0))
USERS_PER_MESSAGE = 20

db_pool = None

# ==================== EVENTS ====================
@bot.event
async def on_ready():
    global db_pool
    print(f'✅ {bot.user} is online!')

    db_pool = await asyncpg.create_pool(os.getenv("DATABASE_URL"))

    async with db_pool.acquire() as conn:
        await conn.execute('''
            CREATE TABLE IF NOT EXISTS balances (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                balance INTEGER DEFAULT 0
            )
        ''')
    print("✅ Connected to PostgreSQL")

    # Dashboard splits: its tables, the Confirm / Cancel buttons and the webhook message listener
    await dashboard_splits.setup(bot, lambda: db_pool, has_economy_permission, nickname, send_balance_report)

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} command(s)")
    except Exception as e:
        print(e)

    if BALANCE_CHANNEL_ID:
        bot.loop.create_task(balance_report_task())

async def balance_report_task():
    await bot.wait_until_ready()
    while True:
        await send_balance_report()
        await asyncio.sleep(6 * 3600)  # Every 6 hours

# ==================== HELPERS ====================
async def get_balance(user_id):
    async with db_pool.acquire() as conn:
        return await conn.fetchval("SELECT balance FROM balances WHERE user_id = $1", user_id) or 0

async def update_balance(user_id, username, amount):
    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO balances (user_id, username, balance)
            VALUES ($1, $2, $3)
            ON CONFLICT(user_id) DO UPDATE SET 
            balance = balances.balance + $3,
            username = $2
        """, user_id, username, amount)

async def get_all_balances():
    async with db_pool.acquire() as conn:
        return await conn.fetch("SELECT username, balance FROM balances WHERE balance > 0 ORDER BY balance DESC")

async def send_balance_report():
    """Send full balance report as multiple messages (no pagination)"""
    if not BALANCE_CHANNEL_ID:
        return
    channel = bot.get_channel(BALANCE_CHANNEL_ID)
    if not channel:
        return

    data = await get_all_balances()
    if not data:
        return

    # Split into chunks of USERS_PER_MESSAGE
    for i in range(0, len(data), USERS_PER_MESSAGE):
        chunk = data[i:i + USERS_PER_MESSAGE]
        desc = ""
        for idx, (name, bal) in enumerate(chunk, i + 1):
            desc += f"`{idx:2d}.` **{name}** — **{bal:,} silver**\n"

        page_num = (i // USERS_PER_MESSAGE) + 1
        total_pages = (len(data) + USERS_PER_MESSAGE - 1) // USERS_PER_MESSAGE

        embed = discord.Embed(
            title=f"📋 All Player Balances (Page {page_num}/{total_pages})",
            description=desc,
            color=0x00AAFF
        )
        embed.set_footer(text=f"Total users: {len(data)} | {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        await channel.send(embed=embed)
        await asyncio.sleep(0.5)  # Small delay to avoid rate limits

def nickname(user):
    """Server nickname first, then global Discord display name, then username."""
    return getattr(user, "nick", None) or getattr(user, "global_name", None) or user.name

def has_economy_permission(interaction: discord.Interaction) -> bool:
    user_roles = [role.name for role in interaction.user.roles]
    return any(role_name in user_roles for role_name in ECONOMY_MANAGER_ROLES)

# ==================== COMMANDS ====================

@bot.tree.command(name="balance", description="Check balance")
@app_commands.describe(user="User (optional)")
async def balance(interaction: discord.Interaction, user: discord.Member = None):
    target = user or interaction.user
    bal = await get_balance(target.id)
    if target == interaction.user:
        await interaction.response.send_message(f"💰 **{nickname(target)}**, your balance is **{bal:,} silver**.")
    else:
        await interaction.response.send_message(f"💰 **{nickname(target)}** has **{bal:,} silver**.")

@bot.tree.command(name="give", description="Give silver")
@app_commands.describe(user="Recipient", amount="Amount")
async def give(interaction: discord.Interaction, user: discord.Member, amount: int):
    if amount <= 0:
        await interaction.response.send_message("❌ Amount must be positive!", ephemeral=True)
        return
    if await get_balance(interaction.user.id) < amount:
        await interaction.response.send_message("❌ Not enough silver!", ephemeral=True)
        return
    await update_balance(interaction.user.id, nickname(interaction.user), -amount)
    await update_balance(user.id, nickname(user), amount)
    await interaction.response.send_message(f"✅ Gave **{amount:,} silver** to **{nickname(user)}**!")
    await send_balance_report()

@bot.tree.command(name="add", description="Add silver (MR only)")
@app_commands.describe(user="Target", amount="Amount")
async def add(interaction: discord.Interaction, user: discord.Member, amount: int):
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    if amount <= 0:
        await interaction.response.send_message("❌ Amount must be positive!", ephemeral=True)
        return
    await update_balance(user.id, nickname(user), amount)
    await interaction.response.send_message(f"✅ Added **{amount:,} silver** to **{nickname(user)}**.")
    await send_balance_report()

@bot.tree.command(name="remove", description="Remove silver (MR only)")
@app_commands.describe(user="Target", amount="Amount")
async def remove(interaction: discord.Interaction, user: discord.Member, amount: int):
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    if amount <= 0:
        await interaction.response.send_message("❌ Amount must be positive!", ephemeral=True)
        return
    current = await get_balance(user.id)
    to_remove = min(amount, current)
    await update_balance(user.id, nickname(user), -to_remove)
    await interaction.response.send_message(f"✅ Removed **{to_remove:,} silver** from **{nickname(user)}**.")
    await send_balance_report()

@bot.tree.command(name="clearbalance", description="Clear balance to 0 (MR only)")
@app_commands.describe(user="Target")
async def clearbalance(interaction: discord.Interaction, user: discord.Member):
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await update_balance(user.id, nickname(user), -await get_balance(user.id))
    await interaction.response.send_message(f"✅ Cleared **{nickname(user)}**'s balance to 0.")
    await send_balance_report()

@bot.tree.command(name="allbalances", description="Show all balances")
async def allbalances(interaction: discord.Interaction):
    await interaction.response.defer()
    data = await get_all_balances()
    if not data:
        await interaction.followup.send("No balances yet!")
        return

    for i in range(0, len(data), USERS_PER_MESSAGE):
        chunk = data[i:i + USERS_PER_MESSAGE]
        desc = ""
        for idx, (name, bal) in enumerate(chunk, i + 1):
            desc += f"`{idx:2d}.` **{name}** — **{bal:,} silver**\n"

        page_num = (i // USERS_PER_MESSAGE) + 1
        total_pages = (len(data) + USERS_PER_MESSAGE - 1) // USERS_PER_MESSAGE

        embed = discord.Embed(
            title=f"📋 All Player Balances (Page {page_num}/{total_pages})",
            description=desc,
            color=0x00AAFF
        )
        embed.set_footer(text=f"Total users: {len(data)}")
        await interaction.followup.send(embed=embed)
        await asyncio.sleep(0.5)

@bot.tree.command(name="forcebalance", description="Force balance report to channel (MR only)")
async def forcebalance(interaction: discord.Interaction):
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer()
    await send_balance_report()
    await interaction.followup.send("✅ Full balance report sent to the channel!")

@bot.tree.command(name="massadd", description="Add silver to ALL mentioned users (MR only)")
@app_commands.describe(message_link="Discord message link", amount="Amount of silver")
async def massadd(interaction: discord.Interaction, message_link: str, amount: int):
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    if amount <= 0:
        await interaction.response.send_message("❌ Amount must be positive!", ephemeral=True)
        return
    await interaction.response.defer()
    match = re.search(r'/channels/(\d+)/(\d+)/(\d+)', message_link)
    if not match:
        await interaction.followup.send("❌ Invalid link.")
        return
    _, channel_id, message_id = match.groups()
    try:
        channel = await bot.fetch_channel(int(channel_id))
        message = await channel.fetch_message(int(message_id))
        if not message.mentions:
            await interaction.followup.send("❌ No users mentioned.")
            return
        for user in message.mentions:
            await update_balance(user.id, nickname(user), amount)
        await interaction.followup.send(f"✅ Added **{amount:,} silver** to **{len(message.mentions)}** users!")
        await send_balance_report()
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {str(e)}")

@bot.tree.command(name="massremove", description="Remove silver from ALL mentioned users (MR only)")
@app_commands.describe(message_link="Discord message link", amount="Amount of silver to remove")
async def massremove(interaction: discord.Interaction, message_link: str, amount: int):
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    if amount <= 0:
        await interaction.response.send_message("❌ Amount must be positive!", ephemeral=True)
        return
    await interaction.response.defer()
    match = re.search(r'/channels/(\d+)/(\d+)/(\d+)', message_link)
    if not match:
        await interaction.followup.send("❌ Invalid link.")
        return
    _, channel_id, message_id = match.groups()
    try:
        channel = await bot.fetch_channel(int(channel_id))
        message = await channel.fetch_message(int(message_id))
        if not message.mentions:
            await interaction.followup.send("❌ No users mentioned.")
            return
        removed = 0
        for user in message.mentions:
            current = await get_balance(user.id)
            to_remove = min(amount, current)
            if to_remove > 0:
                await update_balance(user.id, nickname(user), -to_remove)
                removed += 1
        await interaction.followup.send(f"✅ Removed **{amount:,} silver** from **{removed}** users!")
        await send_balance_report()
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {str(e)}")

@bot.tree.command(name="massclear", description="Clear balance for ALL mentioned users (MR only)")
@app_commands.describe(message_link="Discord message link")
async def massclear(interaction: discord.Interaction, message_link: str):
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer()
    match = re.search(r'/channels/(\d+)/(\d+)/(\d+)', message_link)
    if not match:
        await interaction.followup.send("❌ Invalid link.")
        return
    _, channel_id, message_id = match.groups()
    try:
        channel = await bot.fetch_channel(int(channel_id))
        message = await channel.fetch_message(int(message_id))
        if not message.mentions:
            await interaction.followup.send("❌ No users mentioned.")
            return
        cleared = 0
        for user in message.mentions:
            current = await get_balance(user.id)
            if current > 0:
                await update_balance(user.id, nickname(user), -current)
                cleared += 1
        await interaction.followup.send(f"✅ Cleared balance for **{cleared}** users.")
        await send_balance_report()
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {str(e)}")

@bot.tree.command(name="leaderboard", description="Show top 10 richest players")
async def leaderboard(interaction: discord.Interaction):
    data = await get_all_balances()
    if not data:
        await interaction.response.send_message("No data yet!")
        return
    desc = "\n".join([f"`{i:2d}.` **{name}** — **{bal:,} silver**" for i, (name, bal) in enumerate(data[:10], 1)])
    embed = discord.Embed(title="🏆 Richest Players", description=desc, color=0xFFD700)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="refreshnames", description="Update saved names to current nicknames (MR only)")
async def refreshnames(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("❌ Run this in your server, not in DMs.", ephemeral=True)
        return
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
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

class ConfirmPurgeView(discord.ui.View):
    def __init__(self, author_id):
        super().__init__(timeout=60)
        self.author_id = author_id
        self.confirmed = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ Only the person who ran the command can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Delete these balances", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.confirmed = True
        await interaction.response.edit_message(view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="❎ Cancelled. Nothing was deleted.", view=None)
        self.stop()

@bot.tree.command(name="leftplayers", description="List players no longer in this server and their total silver (MR only)")
async def leftplayers(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("❌ Run this in your server, not in DMs.", ephemeral=True)
        return
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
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
async def purgeleft(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("❌ Run this in your server, not in DMs.", ephemeral=True)
        return
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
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
    view = ConfirmPurgeView(interaction.user.id)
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
        await conn.execute("DELETE FROM balances WHERE user_id = ANY($1::bigint[])", ids)

    await interaction.followup.send(
        f"✅ Deleted balances for **{len(ids)}** player(s) (**{total:,} silver**). Record attached.",
        file=left_players_file(left),
    )
    await send_balance_report()

@bot.tree.command(name="sync", description="Force sync commands (MR only)")
async def sync(interaction: discord.Interaction):
    if not has_economy_permission(interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await bot.tree.sync()
    await interaction.response.send_message("✅ Commands synced!")

# Run the bot
if __name__ == "__main__":
    TOKEN = os.getenv("DISCORD_TOKEN")
    if not TOKEN:
        TOKEN = input("Enter your Discord Bot Token: ")
    bot.run(TOKEN)
