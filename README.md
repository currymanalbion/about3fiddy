# about3fiddy — guild silver balance bot

A discord.py bot that keeps each member's silver balance in PostgreSQL, with slash commands for managers (role **MR**) and a balance report channel.

## Setup

| Environment variable | Needed | What it is |
|---|---|---|
| `DISCORD_TOKEN` | yes | The bot token |
| `DATABASE_URL` | yes | PostgreSQL connection string |
| `BALANCE_CHANNEL_ID` | no | Channel for the balance report (one report, edited in place after every balance change and once when the bot starts) |
| `BACKUP_CHANNEL_ID` | no | Channel for the daily balance backup (see below). Unset = the balance channel |
| `SPLIT_CHANNEL_ID` | no | Only accept dashboard splits from the webhook in this channel (see below). Unset = any channel the bot can read |
| `PVE_SPLIT_CHANNEL_ID` | no | The **pve Content → #split** channel: PVE splits from the dashboard get their post + thread here |
| `PVP_SPLIT_CHANNEL_ID` | no | The **pvp Content → #split** channel: same for PVP splits |
| `MARKET_SITE_URL` | no | The guild shop's public address (e.g. `https://about3fiddy.up.railway.app`). Unset = no shop website and no `/market` command |
| `MARKET_SECRET` | with the shop | Shared key the dashboard sends when it publishes (the same value as the dashboard's `MARKET_SECRET`) |
| `MARKET_SOLD_CHANNEL_ID` | with the shop | The **Market Items Sold** channel: one post per order with its buttons |
| `MARKET_GUILD_ID` | no | The Desync server's ID (only members may shop). Unset = the bot's first server |
| `MARKET_GRID_COLUMNS` | no | Items per row in a guild bank tab, used for the **Row, Column** in order posts (default 5; a tab has 500 slots = 100 rows) |
| `MARKET_HOLD_HOURS` | no | How long an item waits for in-game silver before the order is cancelled (default 24) |
| `MARKET_PORT` / `PORT`, `MARKET_HOST` | no | Where the website listens (default `PORT`, else 8080; host `0.0.0.0,::` = IPv4 and IPv6: Railway's public domain comes in over IPv4, the private network over IPv6) |
| `AVA_SPLIT_CHANNEL_ID` | no | The **AVA (Avalonian dungeons) #split** channel: same for AVA splits. Their silver counts as **PVE pending** (made payable by `/lootsold pve`) |

In the Discord Developer Portal the bot needs the **Server Members** and **Message Content** intents (both already used). Install with `pip install -r requirements.txt` (versions are pinned so a rebuild can't pull a breaking update), run `python main.py`. All commands work in the server only (not in DMs).

## Commands

| Command | Who | What |
|---|---|---|
| `/balance [user]` | everyone | Show a balance, with what's payable now and what waits for a PVE / PVP loot sale |
| `/give user amount` | everyone | Give your own silver (payable silver moves first; pending silver stays pending for the receiver) |
| `/add user amount content [reason]` | MR | Add silver. **content**: **PVE** / **PVP** = payable after that loot is sold, **Instant** = payable now (other services). Above **50,000,000** it asks "are you sure?" first |
| `/remove user amount` | MR | **Payout.** Refuses more than the balance. Above the payable part it asks "Pay anyway?" first. Logged as a payout |
| `/fixbalance user new_balance reason [content]` | MR | **Correction:** sets the balance to the exact number, with the reason in the history (e.g. `double massadd`) |
| `/clearbalance user` | MR | Set to 0 |
| `/massadd link amount content` | MR | `/add` for everyone mentioned in a message link (asks above 50m each) |
| `/massremove link amount`, `/massclear link` | MR | Remove / clear for everyone mentioned; reports what was really removed |
| `/lootsold pve` / `/lootsold pvp` | MR | The guild sold that loot: all pending silver of that type becomes payable (asks first) |
| `/payable` | everyone | Who can be paid how much right now, plus PVE / PVP pending totals (what each sale has to cover) |
| `/history [user]` | everyone (own) / MR (anyone) | The last 25 balance changes, private reply |
| `/allbalances`, `/leaderboard` | everyone | Lists |
| `/forcebalance` | MR | Refresh the balance report now |
| `/refreshnames` | MR | Update stored names to current nicknames |
| `/leftplayers`, `/purgeleft` | MR | List / delete balances of players who left the server |
| `/market` | members | A one-time sign-in link and a temporary password for the guild shop (private reply + DM). A new `/market` signs out older sessions |
| `/sync` | MR | Re-sync slash commands |

Mass commands only count users really mentioned in the message text: bots and someone only pinged because the message replies to them are skipped. Bots can't receive silver.

## Payable vs pending (PVE / PVP loot sales)

*Added 2026-12-02.* The guild sells loot every few days, separately for PVE and PVP. Silver from content after the last sale isn't in the guild bank yet, so each balance has three parts:

- **Payable**: the bank has it, it can be paid out now (`/remove`).
- **PVE pending**: PVE silver credited after the last `/lootsold pve`.
- **PVP pending**: PVP silver credited after the last `/lootsold pvp`.

Where silver lands: dashboard splits use their Content (PVE / PVP; AVA counts as PVE; a split sent without one counts as Instant), `/add` and `/massadd` ask for PVE / PVP / Instant, `/fixbalance` raises as Instant unless you pick a type. Payouts take payable silver first; undoing or correcting a PVE / PVP credit takes that type's pending silver first.

**Payout day:** `/payable` → pay each player in game → `/remove @player amount`. When the PVE loot is sold: `/lootsold pve` (PVP: `/lootsold pvp`). The balance report shows e.g. `R3FLEX — 3,072,000 silver (1,000,000 payable · PVE pending 1,572,000 · PVP pending 500,000)`; players with everything payable just show the total.

Balances that existed before this update all count as payable.

## Which command when

| Situation | Use |
|---|---|
| Content loot split | Dashboard → **Record & send to bot**, an MR presses **Confirm credit** |
| Forgot someone / one too many in a split | Dashboard → **Edit** → **Save & send to bot** (only the difference is applied) |
| Completely wrong split list | **Undo credit** on the "✅ Added …" message, then send the corrected split |
| Paying someone out in game | `/remove @player amount` |
| Paying for other services | `/add @player amount Instant` |
| Wrong balance not from a dashboard split | `/fixbalance @player correct_amount reason` |
| Loot sold | `/lootsold pve` or `/lootsold pvp` |
| "Why is my balance this?" | `/history` |

## History

Every change is saved in `balance_history`: player, change, balance after, kind (`add`, `payout`, `give`, `correction`, `clear`, `massadd`, `mass remove`, `split`, `split edit`, `split undo`, `loot sold`, `purged`), PVE / PVP / Instant, reason (message link, split title, correction reason), who did it and when (UTC). `/history` shows the last 25.

## Daily balance backup

Once a day (first check after 00:00 UTC, or when the bot starts if today's is missing) the bot posts a **new** message in the backup channel (`BACKUP_CHANNEL_ID`, else the balance channel): "📦 Daily balance backup — date · players · total silver" with `balances_<date>.csv` attached (`user_id, username, balance, payable, pve_pending, pvp_pending`). These messages are never edited or deleted, so Discord keeps one snapshot per day even if the database is lost or a wrong change was made. To restore a player, look up their row in the right day's file and use `/fixbalance` (with the content type for any pending part). `bot_state` remembers the last date, so restarts don't post twice.

## Loot splits from the Desync Management Dashboard

*Added 2026-12-02.* The owner's dashboard (local loot split calculator) can send a finished split to this bot. No more copying mentions and running `/massadd` once per amount.

**How it works**
1. In the dashboard pick **Content** (PVE / PVP / AVA; for PVE and AVA a **map price** can be taken off before dividing), type the **content title** (e.g. `AVA #2 - AFTER RESET - 12/1`), add the loot screenshots, then **Record & send to bot** (or **Send to bot** on a recorded split). It posts a short message through a **channel webhook** (the "inbox" channel) with the screenshots and a `split.json` file with exactly who gets what.
2. The bot does the owner's usual format:
   - **Main post** in the pve Content, pvp Content or AVA **#split** channel: the content title, a blank line, then everyone who gets paid as real **@mentions** (this pings them).
   - A **thread** on that post with the same name, holding the **loot screenshots**, the **split breakdown** (`Loot … − 20% processing fee = …`, silver bags, the map price if any, `… ÷ N players = … each`) and a **preview** with **Confirm credit** / **Cancel**.
   - A short reply in the inbox channel links to the thread.
   The preview lists each part (Main split, Party change 1, …) with its players and amount, the total to credit, and anyone it couldn't find in the server. Players are matched by **Discord ID**, then **username**, then an unambiguous nickname.
3. Someone with the **MR** role presses **Confirm credit** in the thread. Balances are added (like `/add` with the split's PVE / PVP type, AVA as PVE, so it's pending until `/lootsold`), the bot posts "✅ Added **X** silver to **N** users!" and the balance report is refreshed. **Cancel** credits nothing.
4. **Edited splits:** if the split is changed in the dashboard and sent again, the bot edits the same main post's mentions (an edit doesn't ping again) and posts the new pictures, breakdown and preview in the same thread. The preview shows only the differences (e.g. `+100,000 curryman`, `−400,000 eve`) and Confirm applies just those (the players whose amount changed are mentioned). A player removed from the split loses what they got from it (never below 0, like `/remove`). Confirming the same split twice does nothing; the older preview loses its buttons and can't be confirmed.

5. **Undo credit** (a red button on the "✅ Added …" message, MR only): for when the wrong people were credited, too many were added, someone was forgotten or the completely wrong list was sent. It first asks privately "Take back X silver from N users?"; **Yes, take it back** removes everything that split credited (never below 0, like `/remove`; anyone who already spent it is listed), posts "↩️ Undid this split" in the thread and refreshes the balance report. The split is then reset: fix it in the dashboard (**Edit** → **Save & send to bot**) and the bot posts a fresh preview in the same thread, credited from scratch. Old previews can't be confirmed after an undo, and only the newest "✅ Added …" message has the button.
   For a small fix (one player forgotten or one too many) you can also just edit and re-send without undoing: Confirm then applies only the difference.

If the split has no Content type, or that type's channel variable isn't set, or the bot can't post there, the preview is a reply to the webhook message instead (and Confirm mentions the players itself). Works with normal text channels and forum channels.

Unknown players are listed and **not** credited. Fix their username in the dashboard (Bulk edit) and send again: only the missing amounts get credited.

**Setup (once)**
1. Pick an **inbox** channel for the webhook (an officers-only channel is best; the bot must be able to read it): **Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL**.
2. Paste it in the dashboard: **Loot Split → Discord bot → Save**, then **Send test**.
3. Set `PVE_SPLIT_CHANNEL_ID`, `PVP_SPLIT_CHANNEL_ID` and `AVA_SPLIT_CHANNEL_ID` to the IDs of the #split channels (Developer Mode on → right-click the channel → Copy Channel ID) and restart the bot.
4. In those channels the bot needs: View Channel, Send Messages, **Create Public Threads**, **Send Messages in Threads**, **Attach Files**, Embed Links, Read Message History.
5. Optional: set `SPLIT_CHANNEL_ID` to the inbox channel's ID so splits are only accepted from there.

The bot creates and updates its tables on start (no manual SQL).

## What changed in this repo (2026-12-02)

**Fixes**
- **Duplicate balance reports:** `on_ready` runs again whenever Discord reconnects; it used to open another database pool and start another 6-hour report loop each time. Setup now runs once.
- **`/give` could overdraw:** two `/give` at the same moment could both pass the balance check. The check and both updates now happen in one database transaction with the rows locked.
- **Balance column widened** from INTEGER (max ~2.1 billion) to BIGINT, once, on start. Existing values are kept.
- `/massremove` reported the requested amount even when players had less; it now reports what was really removed.
- Errors show "❌ Something went wrong: …" instead of "The application did not respond". Commands are server-only (they used to crash in DMs).

**Changes officers notice**
- `/remove` is the payout command: refuses more than the balance, asks above the payable part, says "💸 Paid out".
- `/add` and `/massadd` need a content type (PVE / PVP / Instant) and ask "are you sure?" above 50,000,000.
- New: `/fixbalance`, `/lootsold`, `/payable`, `/history`.
- The balance report is one set of messages edited in place instead of being reposted after every change. The 6-hour timed report is gone: every balance change already refreshes it, and it's refreshed once when the bot starts.
- New **daily balance backup**: one new message per day with a CSV of every balance (see above), so Discord still holds a history.

**Files**
- `ledger.py` (new): every balance change (balance, PVE / PVP pending, history); used by the commands and dashboard splits.
- `main.py`: commands rebuilt on `ledger.py` (same names and options, plus the new ones above), report edited in place (`bot_state` remembers its message ids), daily backup post, error handler, run-once setup.
- `requirements.txt`: pinned `discord.py==2.7.1`, `asyncpg==0.32.0`.
- New tables (created on start): `balance_pending`, `balance_history`, `bot_state`.

**Dashboard splits (same day)**
- `dashboard_splits.py` (new): webhook message listener, the post + thread in the PVE / PVP #split channel (pictures re-posted, breakdown, preview), persistent **Confirm credit** / **Cancel** and **Undo credit** buttons (they keep working after a restart: the split is stored in the database and found by the preview's message id), crediting.
- `split_logic.py` (new): pure logic: reading `split.json`, matching players to members, the main post text, computing what changes, message chunking.
- `main.py`: calls `dashboard_splits.setup(...)` in `on_ready` after the database pool exists.
- New tables: `dashboard_splits` (one row per split: the split itself, its newest preview, its post and thread, who confirmed, when, the message with Undo credit; missing columns are added on start) and `dashboard_split_credits` (what each user got from each split, which is how re-sends credit only the difference).
- Fix (later the same day): **Yes, take it back** now answers Discord before taking the silver back. Discord drops a reply that comes after 3 seconds, and undoing a split with many players took longer: the silver was taken back, but the "↩️ Undid this split" note and the balance report refresh were skipped, and a second press said "Already undone". **Undo credit** answers first too.

## Guild Marketplace (2026-12-04)

The guild sells items from its bank tabs to members for their balance.

1. An officer opens the guild bank tabs in game with the data client running; the Desync dashboard stores them with the game's Est. Market Value.
2. An admin picks the tabs and sale % on the dashboard's **Guild Market** tab and presses **Publish**. The dashboard POSTs them to `<MARKET_SITE_URL>/api/publish` with `Authorization: Bearer <MARKET_SECRET>`.
3. A member types `/market`, opens the link (or signs in with name + temporary password) and shops: pictures, search, filters (type, category, tier, enchant, quality, **where** (e.g. Hideout / Thetford, shown when there is more than one place), tab, on sale); every card shows **📍 where** the items are (the place set on the dashboard, else Hideout / the city found by the data client, else "Guild bank"), sorting, any quantity from a stack. **Add to cart** on each item; the **Cart** page (kept in the browser until checkout) shows every line with its quantity and total, and one checkout buys the whole cart or nothing (up to 25 different items). Prices are rounded to the nearest 1k. Crafter names are not shown or stored (owner's choice).
4. **Check out:** the whole cart is paid one way, from payable first, then pending (PVE, then PVP). If the balance is too low the member can **pay in game**: the item is held for `MARKET_HOLD_HOURS` and an MR confirms the silver.
5. Each checkout is **one post** in **Market Items Sold** listing every item with where to find it in bold, in pick-up order (by place, then tab, then slot), e.g. **Hideout · SALE 1 · Row 3, Column 2** — 1 × Master's Bow (T6.2, Good) — 246,000 (rows of 5: slot 0 = Row 1, Column 1; as the tab was last read in game):

| Order | Buttons |
|---|---|
| Paid from balance | **Delivered** (every item not refunded), **Refund – item not available**: with several items the MR picks which ones weren't there and only those are refunded (exactly what each took, payable / PVE / PVP); refunded lines are struck through |
| Waiting for in-game silver | **Silver received**, **Cancel order**, Refund (disabled: no balance was taken) |
| Silver received | **Delivered** |
| Closed | none |

Stock left = listing quantity − paid / held orders − orders delivered after that tab was read. Only members of the server can use the shop; someone who leaves is signed out (checked every 10 minutes).

**Security:** passwords PBKDF2 (200k), links and sessions stored as hashes, HttpOnly SameSite cookie (Secure on https), POSTs need `X-Market: 1`, strict CSP, sign-in rate limit (10 failures / 15 min per IP and per name).

**Files:** `market_core.py` (rules + database), `market_web.py` (aiohttp website + JSON API, `POST /api/checkout {lines, pay}` for a cart; `python market_web.py` runs a local demo on port 8090), `market_discord.py` (`/market`, order posts and buttons, hold expiry every 5 min, starts the website), `market_site/` (pages), `main.py` (calls `market_discord.setup`). `market_orders` has one row per cart line, grouped by `cart_id`, with the tab's `place` (both added on start; `market_tabs.place` too). Buying locks the listing row before counting its stock, so two buyers can't both get the last item. New tables: `market_accounts`, `market_links`, `market_sessions`, `market_tabs`, `market_listings`, `market_orders`. Purchases and refunds are in `/history` as "market purchase" / "market refund".

**Railway:** the bot's service needs a public domain for the website (set `MARKET_SITE_URL` to it); the dashboard reaches it over the private network (`MARKET_URL=http://about3fiddy.railway.internal:<port>`).

## Tests

`tests/`: `test_split_logic.py`, `test_ledger.py` (payable / pending rules; database functions incl. two `/give` at once), `test_commands.py` (the commands with a fake Discord) and `test_dashboard_flow.py` (post + thread, confirm, edited re-send, undo + corrected re-send, replaced preview, reply fallback) and `test_market.py` (Guild Marketplace: sign-in link / password / sessions, publish, stock, buy from payable then pending, held orders, deliver / refund / cancel, hold expiry, the website's routes and security, place in posts, 5 buyers racing for the last item). 56 tests in all.

The database tests need a **throwaway** PostgreSQL (every test wipes it; never the bot's real database):
```
set TEST_DATABASE_URL=postgresql://test@127.0.0.1:55432/bottest
python -m unittest discover -s tests -v
```
Without `TEST_DATABASE_URL` they're skipped and only the pure logic tests run.

**`split.json` format (version 1)**
```json
{
  "type": "desync-split", "version": 1,
  "key": "<dashboard install id>-<split id>",
  "note": "Example dungeon", "taxPct": 20, "loot": 7500000, "silver": 700000, "map": 450000,
  "parts":   [{"name": "Main split", "perPlayer": 900000,
               "players": [{"name": "curryman", "username": "currymanrust", "id": null}]}],
  "payouts": [{"name": "curryman", "username": "currymanrust", "id": null, "amount": 1800000}],
  "contentType": "pve",
  "title": "AVA #2 - AFTER RESET - 12/1",
  "breakdown": "**Loot split**\nLoot 12,800,000 − 20% processing fee = 10,240,000\n..."
}
```
`payouts` is what gets credited (each player's total for the split); `parts` is only shown. `contentType` (`pve` / `pvp` / `ava`, optional) picks the #split channel (and the pending type: `ava` counts as `pve`), `map` (optional) is the dungeon map price already taken off the payouts (shown only), `title` is the post text and thread name (falls back to `note`), `breakdown` is posted in the thread. Pictures come as the webhook message's other attachments (up to 9). The same `key` means the same split (a re-send after an edit).
