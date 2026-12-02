"""Loot splits sent by the Desync Management Dashboard.

How it works:
1. The dashboard posts a message through a channel webhook, with a `split.json` attachment (format in split_logic.py).
2. The bot replies with a preview: who gets what (players are found by Discord username) and Confirm / Cancel buttons.
3. Someone with an economy-manager role (MR) presses Confirm: balances are credited and the bot posts the result
   with real @mentions (which ping the players).
4. If the same split is edited in the dashboard and sent again, confirming credits only the difference.

Tables: dashboard_splits (one row per split key, remembers the newest message) and dashboard_split_credits
(what each user has been credited for each split). The existing balances table is updated the same way /add does.
"""
import os

import discord

from split_logic import chunk_lines, compute_changes, fmt, match_member, parse_payload, resolve_payouts

SPLIT_CHANNEL_ID = int(os.getenv("SPLIT_CHANNEL_ID", 0) or 0)   # optional: only accept dashboard splits in this channel
MAX_FILE = 256 * 1024

_ctx = {}   # filled by setup(): get_pool, is_manager, nickname, after_credit


async def setup(bot, get_pool, is_manager, nickname, after_credit):
    """Call once the database pool exists (in on_ready)."""
    first = not _ctx
    _ctx.update(get_pool=get_pool, is_manager=is_manager, nickname=nickname, after_credit=after_credit)
    async with get_pool().acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_splits (
                split_key TEXT PRIMARY KEY,
                note TEXT,
                last_message_id BIGINT,
                credited_at TIMESTAMPTZ,
                credited_by BIGINT
            )""")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_split_credits (
                split_key TEXT NOT NULL,
                user_id BIGINT NOT NULL,
                amount BIGINT NOT NULL,
                PRIMARY KEY (split_key, user_id)
            )""")
    if first:   # on_ready can run again after a reconnect
        bot.add_view(SplitView())
        bot.add_listener(on_message, "on_message")
    print("✅ Dashboard splits ready")


def _split_attachment(message):
    for a in message.attachments:
        if a.filename.lower() == "split.json" and a.size <= MAX_FILE:
            return a
    return None


async def _load(message):
    """Read + validate the split attached to a dashboard message."""
    att = _split_attachment(message)
    if att is None:
        raise ValueError("the split file is missing")
    return parse_payload(await att.read())


async def _members(guild, payouts):
    """Members cache plus a lookup for anyone not cached yet (by username or name)."""
    members = {m.id: m for m in guild.members}
    for p in payouts:
        if p.get("id") and p["id"] not in members:
            try:
                members[p["id"]] = await guild.fetch_member(p["id"])
            except discord.HTTPException:
                pass
        q = p.get("username") or p.get("name")
        if q and not any(m.name.lower() == (p.get("username") or "") for m in members.values()):
            try:
                for m in await guild.query_members(query=q[:32], limit=10):
                    members[m.id] = m
            except (discord.HTTPException, TimeoutError, ValueError):
                pass
    return list(members.values())


async def _old_credits(conn, key):
    rows = await conn.fetch("SELECT user_id, amount FROM dashboard_split_credits WHERE split_key = $1", key)
    return {r["user_id"]: r["amount"] for r in rows}


def _names(part, who_by_player, nickname):
    out = []
    for p in part["players"]:
        m = who_by_player(p)
        out.append(nickname(m) if m else f"{p['name']} ⚠")
    return ", ".join(out)


def _preview_embed(split, amounts, who, missing, changes, old, members):
    nickname = _ctx["nickname"]
    title = "💰 Loot split" + (f" — {split['note']}" if split["note"] else "")
    lines = []
    for part in split["parts"]:
        lines.append(f"**{part['name']}** — {fmt(part['perPlayer'])} each")
        lines.append(_names(part, lambda p: match_member(p, members), nickname))
    if old:
        lines.append("")
        lines.append("**Already credited before.** Confirming applies only these changes:")
        for uid, a, b, d in changes[:40]:
            m = who.get(uid)
            lines.append(f"`{'+' if d > 0 else '−'}{fmt(abs(d)):>12}` {nickname(m) if m else uid} ({fmt(a)} → {fmt(b)})")
        if len(changes) > 40:
            lines.append(f"… and {len(changes) - 40} more")
    desc = "\n".join(lines)
    if len(desc) > 4000:
        desc = desc[:3990] + "\n…"
    embed = discord.Embed(title=title, description=desc, color=0xC9A227)
    total = sum(amounts.values())
    embed.add_field(name="To credit", value=f"**{fmt(total)} silver** to **{len(amounts)}** players"
                    + (f"\n(net change {'+' if sum(c[3] for c in changes) >= 0 else '−'}{fmt(abs(sum(c[3] for c in changes)))})" if old else ""), inline=False)
    if missing:
        embed.add_field(name="⚠ Not found in this server (won't be credited)", value=", ".join(missing)[:1000], inline=False)
    embed.set_footer(text="An MR must press Confirm credit. Fix wrong usernames in the dashboard and send again.")
    return embed


async def on_message(message):
    if message.webhook_id is None or message.guild is None:
        return
    if SPLIT_CHANNEL_ID and message.channel.id != SPLIT_CHANNEL_ID:
        return
    if _split_attachment(message) is None:
        return
    try:
        split = await _load(message)
    except ValueError as e:
        await message.reply(f"❌ Couldn't read this split: {e}", mention_author=False)
        return
    members = await _members(message.guild, split["payouts"])
    amounts, who, missing = resolve_payouts(split["payouts"], members)
    async with _ctx["get_pool"]().acquire() as conn:
        await conn.execute("""
            INSERT INTO dashboard_splits (split_key, note, last_message_id) VALUES ($1, $2, $3)
            ON CONFLICT (split_key) DO UPDATE SET note = $2, last_message_id = $3""", split["key"], split["note"], message.id)
        old = await _old_credits(conn, split["key"])
    changes = compute_changes(amounts, old)
    if old and not changes:
        await message.reply("✅ Nothing changed since this split was credited.", mention_author=False)
        return
    if not amounts:
        await message.reply(embed=_preview_embed(split, amounts, who, missing, changes, old, members), mention_author=False)
        return
    await message.reply(embed=_preview_embed(split, amounts, who, missing, changes, old, members),
                        view=SplitView(), mention_author=False)


async def _source(interaction):
    ref = interaction.message.reference
    if ref is None or ref.message_id is None:
        raise ValueError("the dashboard message this preview belongs to is gone")
    try:
        return await interaction.channel.fetch_message(ref.message_id)
    except discord.NotFound:
        raise ValueError("the dashboard message this preview belongs to was deleted")


async def confirm(interaction):
    nickname = _ctx["nickname"]
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer()
    try:
        source = await _source(interaction)
        split = await _load(source)
    except ValueError as e:
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
        return
    members = await _members(interaction.guild, split["payouts"])
    amounts, who, missing = resolve_payouts(split["payouts"], members)
    applied = []
    async with _ctx["get_pool"]().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT last_message_id FROM dashboard_splits WHERE split_key = $1 FOR UPDATE", split["key"])
            if row is None or row["last_message_id"] != source.id:
                await interaction.followup.send("❌ A newer version of this split was sent. Confirm that one instead.", ephemeral=True)
                return
            old = await _old_credits(conn, split["key"])
            for uid, a, b, d in compute_changes(amounts, old):
                bal = await conn.fetchval("SELECT balance FROM balances WHERE user_id = $1", uid) or 0
                real = d if d > 0 else max(d, -bal)          # never below 0, same as /remove
                m = who.get(uid)
                if m is not None:
                    await conn.execute("""
                        INSERT INTO balances (user_id, username, balance) VALUES ($1, $2, $3)
                        ON CONFLICT (user_id) DO UPDATE SET balance = balances.balance + $3, username = $2""", uid, nickname(m), real)
                else:
                    await conn.execute("UPDATE balances SET balance = balance + $2 WHERE user_id = $1", uid, real)
                kept = a + real
                if kept:
                    await conn.execute("""
                        INSERT INTO dashboard_split_credits (split_key, user_id, amount) VALUES ($1, $2, $3)
                        ON CONFLICT (split_key, user_id) DO UPDATE SET amount = $3""", split["key"], uid, kept)
                else:
                    await conn.execute("DELETE FROM dashboard_split_credits WHERE split_key = $1 AND user_id = $2", split["key"], uid)
                applied.append((uid, a, kept, real))
            await conn.execute("UPDATE dashboard_splits SET credited_at = now(), credited_by = $2 WHERE split_key = $1",
                               split["key"], interaction.user.id)
    # preview: buttons off, say who confirmed
    embed = interaction.message.embeds[0] if interaction.message.embeds else None
    if embed:
        embed.set_footer(text=f"✅ Credited by {nickname(interaction.user)}")
        embed.color = 0x2ECC71
    await interaction.message.edit(embed=embed, view=None)
    if not applied:
        await interaction.followup.send("✅ Nothing to change: this split is already credited.")
        return
    # result with real mentions (pings the players)
    head = "✅ **Loot split" + (f" — {split['note']}" if split["note"] else "") + f"** credited by {interaction.user.mention}"
    lines = [head]
    if any(a for _, a, _, _ in applied):   # an edited split: show the changes
        for uid, a, kept, real in applied:
            lines.append(f"<@{uid}> {'+' if real >= 0 else '−'}{fmt(abs(real))} (now {fmt(kept)} for this split)")
    else:
        for part in split["parts"]:
            ids = [m.id for m in (match_member(p, members) for p in part["players"]) if m is not None and m.id in amounts]
            if ids:
                lines.append(f"{part['name']} — {' '.join(f'<@{i}>' for i in ids)} — {fmt(part['perPlayer'])}")
    if missing:
        lines.append("⚠ Not credited (not found): " + ", ".join(missing))
    for text in chunk_lines(lines):
        await interaction.followup.send(text, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
    await _ctx["after_credit"]()


async def cancel(interaction):
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    embed = interaction.message.embeds[0] if interaction.message.embeds else None
    if embed:
        embed.set_footer(text=f"❎ Not credited (cancelled by {_ctx['nickname'](interaction.user)}). Send it again from the dashboard to credit it.")
        embed.color = 0x777777
    await interaction.response.edit_message(embed=embed, view=None)


class SplitView(discord.ui.View):
    """Persistent buttons (keep working after a bot restart): the split is re-read from the message they reply to."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Confirm credit", style=discord.ButtonStyle.success, custom_id="dsplit:confirm")
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await confirm(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, custom_id="dsplit:cancel")
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await cancel(interaction)
