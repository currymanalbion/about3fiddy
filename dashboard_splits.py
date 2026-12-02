"""Loot splits sent by the Desync Management Dashboard.

How it works:
1. The dashboard posts a message through a channel webhook (the "inbox" channel) with a `split.json` attachment
   (format in split_logic.py) and the loot screenshots.
2. If the split says PVE, PVP or AVA and that #split channel is set (PVE_SPLIT_CHANNEL_ID / PVP_SPLIT_CHANNEL_ID /
   AVA_SPLIT_CHANNEL_ID), the bot
   posts the owner's format there:
     - main post: the content title, then @mentions of everyone paid (this pings them)
     - a thread on that post (same name) with the loot screenshots, the split breakdown and a preview with
       Confirm credit / Cancel buttons.
   Otherwise the preview is a reply to the webhook message.
3. Someone with an economy-manager role (MR) presses Confirm: balances are credited ("✅ Added X silver to N users!").
   PVE and AVA silver is PVE pending, PVP silver PVP pending (until /lootsold); a split with no type is payable at once.
4. If the same split is edited in the dashboard and sent again, the same post is updated (mentions edited, no new
   pings), the new breakdown and preview go in the same thread, and confirming credits only the difference.

Tables: dashboard_splits (one row per split key: the split itself, its newest preview, its post and thread) and
dashboard_split_credits (what each user has been credited for each split). The existing balances table is updated the
same way /add does.
"""
import json
import os

import discord

import ledger
from split_logic import LABEL, LEDGER_CONTENT, chunk_lines, compute_changes, fmt, match_member, parse_payload, post_text, resolve_payouts

SPLIT_CHANNEL_ID = int(os.getenv("SPLIT_CHANNEL_ID", 0) or 0)   # optional: only accept dashboard webhooks in this channel
CONTENT_CHANNELS = {                                             # where the post + thread go, per content type
    "pve": int(os.getenv("PVE_SPLIT_CHANNEL_ID", 0) or 0),
    "pvp": int(os.getenv("PVP_SPLIT_CHANNEL_ID", 0) or 0),
    "ava": int(os.getenv("AVA_SPLIT_CHANNEL_ID", 0) or 0),
}
MAX_FILE = 256 * 1024
NO_PINGS = discord.AllowedMentions.none()
USER_PINGS = discord.AllowedMentions(users=True, roles=False, everyone=False)

_ctx = {}   # filled by setup(): get_pool, is_manager, nickname, after_credit

COLUMNS = {"note": "TEXT", "payload": "TEXT", "preview_message_id": "BIGINT", "preview_channel_id": "BIGINT",
           "post_channel_id": "BIGINT", "post_message_id": "BIGINT", "thread_id": "BIGINT",
           "credited_at": "TIMESTAMPTZ", "credited_by": "BIGINT",
           "result_message_id": "BIGINT", "result_channel_id": "BIGINT"}   # the "✅ Added …" message with Undo credit


async def setup(bot, get_pool, is_manager, nickname, after_credit):
    """Call once the database pool exists (in on_ready)."""
    first = not _ctx
    _ctx.update(get_pool=get_pool, is_manager=is_manager, nickname=nickname, after_credit=after_credit)
    async with get_pool().acquire() as conn:
        await conn.execute("CREATE TABLE IF NOT EXISTS dashboard_splits (split_key TEXT PRIMARY KEY)")
        for col, typ in COLUMNS.items():
            await conn.execute(f"ALTER TABLE dashboard_splits ADD COLUMN IF NOT EXISTS {col} {typ}")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS dashboard_split_credits (
                split_key TEXT NOT NULL,
                user_id BIGINT NOT NULL,
                amount BIGINT NOT NULL,
                PRIMARY KEY (split_key, user_id)
            )""")
    if first:   # on_ready can run again after a reconnect
        bot.add_view(SplitView())
        bot.add_view(UndoView())
        bot.add_listener(on_message, "on_message")
    print("✅ Dashboard splits ready")


def _content(split):
    """The ledger content type of a split: pve / pvp (pending until /lootsold; AVA counts as pve) or instant when the
    dashboard set none."""
    return LEDGER_CONTENT.get(split.get("contentType") or "", "instant")


def _split_attachment(message):
    for a in message.attachments:
        if a.filename.lower() == "split.json" and a.size <= MAX_FILE:
            return a
    return None


def _pictures(message):
    """The loot screenshots that came with the split (re-posted in the thread)."""
    return [a for a in message.attachments
            if a.filename.lower() != "split.json" and (a.content_type or "").startswith("image/")][:9]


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


async def _channel(guild, cid):
    """A channel or thread by id (cache first, then the API), or None."""
    if not cid:
        return None
    ch = guild.get_channel_or_thread(cid)
    if ch is None:
        try:
            ch = await guild.fetch_channel(cid)
        except discord.HTTPException:
            return None
    return ch


def _names(part, who_by_player, nickname):
    out = []
    for p in part["players"]:
        m = who_by_player(p)
        out.append(nickname(m) if m else f"{p['name']} ⚠")
    return ", ".join(out)


def _preview_embed(split, amounts, who, missing, changes, old, members):
    nickname = _ctx["nickname"]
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
    embed = discord.Embed(title=f"💰 {split['title']}"[:250], description=desc, color=0xC9A227)
    total = sum(amounts.values())
    net = sum(c[3] for c in changes)
    embed.add_field(name="To credit", value=f"**{fmt(total)} silver** to **{len(amounts)}** players"
                    + (f"\n(net change {'+' if net >= 0 else '−'}{fmt(abs(net))})" if old else ""), inline=False)
    if missing:
        embed.add_field(name="⚠ Not found in this server (won't be credited)", value=", ".join(missing)[:1000], inline=False)
    embed.set_footer(text="An MR must press Confirm credit. Fix wrong usernames in the dashboard and send again.")
    return embed


async def _post_and_thread(guild, split, row, members):
    """The owner's format: main post (title + mentions) in the PVE / PVP / AVA #split channel and a thread on it.
    A re-sent split reuses its post (mentions edited, no new pings) and thread. -> (thread, post); (None, None) when
    the split has no content type or that channel isn't set."""
    cid = CONTENT_CHANNELS.get(split["contentType"])
    if not cid:
        return None, None
    chunks = chunk_lines(post_text(split["title"], split["payouts"], members).split("\n"))
    head, extra = chunks[0], chunks[1:]
    if row and row.get("thread_id"):
        thread = await _channel(guild, row["thread_id"])
        if thread is not None:
            post = None
            ch = await _channel(guild, row.get("post_channel_id"))
            if ch is not None and row.get("post_message_id"):
                try:
                    post = await ch.fetch_message(row["post_message_id"])
                    if post.content != head:
                        await post.edit(content=head, allowed_mentions=NO_PINGS)
                except discord.HTTPException:
                    post = None
            if getattr(thread, "archived", False):
                try:
                    await thread.edit(archived=False)
                except discord.HTTPException:
                    pass
            return thread, post
    channel = await _channel(guild, cid)
    if channel is None:
        raise ValueError(f"the {LABEL[split['contentType']]} split channel ({cid}) wasn't found")
    if isinstance(channel, discord.ForumChannel):
        made = await channel.create_thread(name=split["title"], content=head, allowed_mentions=USER_PINGS)
        thread, post = made.thread, made.message
    else:
        post = await channel.send(head, allowed_mentions=USER_PINGS)
        thread = await post.create_thread(name=split["title"])
    for t in extra:   # very big groups: the rest of the mentions
        await thread.send(t, allowed_mentions=USER_PINGS)
    return thread, post


async def _retire_preview(guild, row, new_id):
    """The previous preview of a re-sent split can't be confirmed any more: take its buttons off."""
    if not row or not row.get("preview_message_id") or row["preview_message_id"] == new_id:
        return
    ch = await _channel(guild, row.get("preview_channel_id"))
    if ch is None:
        return
    try:
        msg = await ch.fetch_message(row["preview_message_id"])
        if msg.components:
            e = msg.embeds[0] if msg.embeds else None
            if e:
                e.set_footer(text="Replaced by a newer version of this split.")
                e.color = 0x777777
            await msg.edit(embed=e, view=None)
    except discord.HTTPException:
        pass


async def on_message(message):
    if message.webhook_id is None or message.guild is None:
        return
    if SPLIT_CHANNEL_ID and message.channel.id != SPLIT_CHANNEL_ID:
        return
    att = _split_attachment(message)
    if att is None:
        return
    try:
        split = parse_payload(await att.read())
    except ValueError as e:
        await message.reply(f"❌ Couldn't read this split: {e}", mention_author=False)
        return
    members = await _members(message.guild, split["payouts"])
    amounts, who, missing = resolve_payouts(split["payouts"], members)
    async with _ctx["get_pool"]().acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM dashboard_splits WHERE split_key = $1", split["key"])
        old = await _old_credits(conn, split["key"])
    row = dict(row) if row else None
    changes = compute_changes(amounts, old)
    if old and not changes:
        await message.reply("✅ Nothing changed since this split was credited.", mention_author=False)
        return

    thread = post = None
    try:
        thread, post = await _post_and_thread(message.guild, split, row, members)
    except (ValueError, discord.HTTPException) as e:
        await message.reply(f"⚠ Couldn't make the post: {e}. Check the bot can send messages, create threads and attach "
                            "files there. The preview is below instead.", mention_author=False)

    embed = _preview_embed(split, amounts, who, missing, changes, old, members)
    extra = {"view": SplitView()} if amounts else {}
    if thread is not None:
        pics = _pictures(message)
        if pics:
            await thread.send(files=[await a.to_file() for a in pics])
        if split["breakdown"].strip():
            for text in chunk_lines(split["breakdown"].split("\n")):
                await thread.send(text, allowed_mentions=NO_PINGS)
        preview = await thread.send(embed=embed, **extra)
        await message.reply(f"📌 Posted in {thread.mention}. An MR confirms the credit there.", mention_author=False)
    else:
        preview = await message.reply(embed=embed, mention_author=False, **extra)

    async with _ctx["get_pool"]().acquire() as conn:
        await conn.execute("""
            INSERT INTO dashboard_splits (split_key, note, payload, preview_message_id, preview_channel_id,
                                          post_channel_id, post_message_id, thread_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (split_key) DO UPDATE SET note = $2, payload = $3, preview_message_id = $4, preview_channel_id = $5,
                post_channel_id = COALESCE($6, dashboard_splits.post_channel_id),
                post_message_id = COALESCE($7, dashboard_splits.post_message_id),
                thread_id = COALESCE($8, dashboard_splits.thread_id)""",
            split["key"], split["title"], json.dumps(split), preview.id, preview.channel.id,
            post.channel.id if post is not None else None, post.id if post is not None else None,
            thread.id if thread is not None else None)
    await _retire_preview(message.guild, row, preview.id)


async def confirm(interaction):
    nickname = _ctx["nickname"]
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer()
    async with _ctx["get_pool"]().acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM dashboard_splits WHERE preview_message_id = $1", interaction.message.id)
    if row is None or not row["payload"]:
        await interaction.followup.send("❌ A newer version of this split was sent. Confirm that one instead.", ephemeral=True)
        return
    try:
        split = parse_payload(row["payload"])
    except ValueError as e:
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
        return
    in_thread = bool(row["thread_id"])
    members = await _members(interaction.guild, split["payouts"])
    amounts, who, missing = resolve_payouts(split["payouts"], members)
    applied = []
    async with _ctx["get_pool"]().acquire() as conn:
        async with conn.transaction():
            cur = await conn.fetchrow("SELECT preview_message_id FROM dashboard_splits WHERE split_key = $1 FOR UPDATE", split["key"])
            if cur is None or cur["preview_message_id"] != interaction.message.id:
                await interaction.followup.send("❌ A newer version of this split was sent. Confirm that one instead.", ephemeral=True)
                return
            old = await _old_credits(conn, split["key"])
            content = _content(split)
            by = (interaction.user.id, nickname(interaction.user))
            for uid, a, b, d in compute_changes(amounts, old):
                m = who.get(uid)
                name = nickname(m) if m is not None else None
                if d > 0:   # PVE / AVA / PVP silver stays pending until /lootsold; untyped splits are payable right away
                    await ledger.credit(conn, uid, name, d, content, "split", split["title"], by)
                    real = d
                else:       # edited split: take that type's pending silver first, never below 0 (same as /remove)
                    taken, _ = await ledger.debit(conn, uid, name, -d, "split edit", split["title"], by,
                                                  prefer=content if content in ledger.PENDING else None)
                    real = -taken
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
    lines = []
    if any(a for _, a, _, _ in applied):   # an edited split: show the changes (pings the players whose amount changed)
        lines.append(f"✅ **Split updated** (confirmed by {interaction.user.mention}):")
        for uid, a, kept, real in applied:
            lines.append(f"<@{uid}> {'+' if real >= 0 else '−'}{fmt(abs(real))} (now {fmt(kept)} for this split)")
    else:
        total = sum(real for _, _, _, real in applied)
        lines.append(f"✅ Added **{fmt(total)}** silver to **{len(applied)}** users! (confirmed by {interaction.user.mention})")
        if not in_thread:   # no main post pinged them: mention them here
            for part in split["parts"]:
                ids = [m.id for m in (match_member(p, members) for p in part["players"]) if m is not None and m.id in amounts]
                if ids:
                    lines.append(f"{part['name']} — {' '.join(f'<@{i}>' for i in ids)} — {fmt(part['perPlayer'])}")
    if missing:
        lines.append("⚠ Not credited (not found): " + ", ".join(missing))
    sent = []
    for n, text in enumerate(chunk_lines(lines)):
        if n == 0:   # the first message carries Undo credit (takes back everything this split credited)
            sent.append(await interaction.followup.send(text, allowed_mentions=USER_PINGS, view=UndoView(), wait=True))
        else:
            await interaction.followup.send(text, allowed_mentions=USER_PINGS)
    result = sent[0] if sent else None
    if result is not None:
        await _set_result(interaction.guild, split["key"], row, result)
    await _ctx["after_credit"]()


async def _set_result(guild, key, row, result):
    """Remember the newest "✅ Added …" message (its Undo credit button); an older one loses its button."""
    async with _ctx["get_pool"]().acquire() as conn:
        await conn.execute("UPDATE dashboard_splits SET result_message_id = $2, result_channel_id = $3 WHERE split_key = $1",
                           key, result.id, result.channel.id)
    if row["result_message_id"] and row["result_message_id"] != result.id:
        await _drop_buttons(guild, row["result_channel_id"], row["result_message_id"])


async def _drop_buttons(guild, cid, mid):
    ch = await _channel(guild, cid)
    if ch is None or not mid:
        return
    try:
        msg = await ch.fetch_message(mid)
        await msg.edit(view=None)
    except discord.HTTPException:
        pass


async def undo(interaction):
    """Undo credit pressed: MR only, then an "are you sure?" (only the presser sees it)."""
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)   # answer Discord within its 3 s, then look it up
    async with _ctx["get_pool"]().acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM dashboard_splits WHERE result_message_id = $1", interaction.message.id)
        old = await _old_credits(conn, row["split_key"]) if row else {}
    if row is None or not old:
        await interaction.followup.send("Nothing to undo: this split has no credited silver (already undone, or a newer "
                                        "credit message has the Undo button).", ephemeral=True)
        return
    await interaction.followup.send(
        f"Take back **{fmt(sum(old.values()))}** silver from **{len(old)}** users credited by **{row['note'] or 'this split'}**?\n"
        "Afterwards fix the split in the dashboard and send it again: it gets a fresh preview and is credited from scratch.",
        view=UndoConfirmView(row["split_key"], interaction.message.id), ephemeral=True, wait=True)


async def do_undo(interaction, key, result_message_id):
    """Take back everything a split credited (never below 0, like /remove) and reset it so a corrected version can be
    sent and confirmed from scratch. The old previews can't be confirmed any more."""
    nickname = _ctx["nickname"]
    if not _ctx["is_manager"](interaction):
        await interaction.response.send_message("❌ MR only.", ephemeral=True)
        return
    # Answer Discord first: it drops a reply that comes after 3 s, and taking silver back from many players can take
    # longer (that once stopped the undo note and the balance report refresh after the silver was already taken back).
    await interaction.response.defer()
    taken, short = [], []
    async with _ctx["get_pool"]().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("SELECT * FROM dashboard_splits WHERE split_key = $1 FOR UPDATE", key)
            if row is None or row["result_message_id"] != result_message_id:
                await interaction.edit_original_response(content="❌ Already undone, or the split changed since. Nothing was taken back.", view=None)
                return
            content = _content(parse_payload(row["payload"])) if row["payload"] else "instant"
            by = (interaction.user.id, nickname(interaction.user))
            for uid, amount in sorted((await _old_credits(conn, key)).items()):
                # that type's pending silver first (it's what the split added), then payable; never below 0
                real, _ = await ledger.debit(conn, uid, None, amount, "split undo", row["note"], by,
                                             prefer=content if content in ledger.PENDING else None)
                taken.append((uid, real))
                if real < amount:
                    short.append((uid, amount, real))
            await conn.execute("DELETE FROM dashboard_split_credits WHERE split_key = $1", key)
            await conn.execute("""UPDATE dashboard_splits SET credited_at = NULL, credited_by = NULL, preview_message_id = NULL,
                                  result_message_id = NULL, result_channel_id = NULL WHERE split_key = $1""", key)
    await interaction.edit_original_response(content="↩️ Done.", view=None)
    await _drop_buttons(interaction.guild, row["result_channel_id"], result_message_id)
    lines = [f"↩️ **Undid this split** ({nickname(interaction.user)}): took back **{fmt(sum(r for _, r in taken))}** silver "
             f"from **{len(taken)}** users. Fix it in the dashboard and send it again to credit the right people."]
    for uid, amount, real in short:
        lines.append(f"⚠ <@{uid}> only had {fmt(real)} of the {fmt(amount)} left, so only that was taken back.")
    for text in chunk_lines(lines):
        await interaction.channel.send(text, allowed_mentions=NO_PINGS)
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
    """Persistent buttons (keep working after a bot restart): the split is found by the preview message's id."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Confirm credit", style=discord.ButtonStyle.success, custom_id="dsplit:confirm")
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await confirm(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, custom_id="dsplit:cancel")
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await cancel(interaction)


class UndoView(discord.ui.View):
    """Persistent Undo credit button on the "✅ Added …" message (found by that message's id)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Undo credit", style=discord.ButtonStyle.danger, custom_id="dsplit:undo")
    async def undo_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await undo(interaction)


class UndoConfirmView(discord.ui.View):
    """The private "are you sure?" after Undo credit (expires after 2 minutes)."""

    def __init__(self, key, result_message_id):
        super().__init__(timeout=120)
        self.key, self.result_message_id = key, result_message_id

    @discord.ui.button(label="Yes, take it back", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        await do_undo(interaction, self.key, self.result_message_id)

    @discord.ui.button(label="Keep it", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Kept: nothing was changed.", view=None)
