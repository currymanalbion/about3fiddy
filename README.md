# about3fiddy — guild silver balance bot

A discord.py bot that keeps each member's silver balance in PostgreSQL, with slash commands for managers (role **MR**) and a balance report channel.

## Setup

| Environment variable | Needed | What it is |
|---|---|---|
| `DISCORD_TOKEN` | yes | The bot token |
| `DATABASE_URL` | yes | PostgreSQL connection string |
| `BALANCE_CHANNEL_ID` | no | Channel for the balance report (every 6 hours and after changes) |
| `SPLIT_CHANNEL_ID` | no | Only accept dashboard splits in this channel (see below). Unset = any channel the bot can read |

In the Discord Developer Portal the bot needs the **Server Members** and **Message Content** intents (both already used). Install with `pip install -r requirements.txt`, run `python main.py`.

## Commands

| Command | Who | What |
|---|---|---|
| `/balance [user]` | everyone | Show a balance |
| `/give user amount` | everyone | Give your own silver |
| `/add`, `/remove`, `/clearbalance` | MR | Change one user's balance |
| `/massadd link amount`, `/massremove`, `/massclear` | MR | Same for everyone mentioned in a message link |
| `/allbalances`, `/leaderboard` | everyone | Lists |
| `/forcebalance` | MR | Post the balance report now |
| `/refreshnames` | MR | Update stored names to current nicknames |
| `/leftplayers`, `/purgeleft` | MR | List / delete balances of players who left the server |
| `/sync` | MR | Re-sync slash commands |

## Loot splits from the Desync Management Dashboard

*Added 2026-12-02.* The owner's dashboard (local loot split calculator) can send a finished split to this bot. No more copying mentions and running `/massadd` once per amount.

**How it works**
1. In the dashboard, **Record & send to bot** (or **Send to bot** on a recorded split) posts a message through a **channel webhook**: a readable summary plus a `split.json` file with exactly who gets what.
2. The bot sees that webhook message and replies with a **preview**: each part (Main split, Party change 1, …) with its players and amount, the total to credit, and anyone it couldn't find in the server. Players are matched by **Discord ID**, then **username**, then an unambiguous nickname.
3. Someone with the **MR** role presses **Confirm credit**. Balances are added (same as `/add`), the bot posts the result with real **@mentions** (this pings the players), and the balance report is refreshed. **Cancel** credits nothing.
4. **Edited splits:** if the split is changed in the dashboard and sent again, the preview shows only the differences (e.g. `+100,000 curryman`, `−400,000 eve`) and Confirm applies just those. A player removed from the split loses what they got from it (never below 0, like `/remove`). Confirming the same split twice does nothing; an older preview can't be confirmed once a newer version was sent.

Unknown players are listed and **not** credited. Fix their username in the dashboard (Bulk edit) and send again: only the missing amounts get credited.

**Setup (once)**
1. In the channel the bot should read: **Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL**.
2. Paste it in the dashboard: **Loot Split → Discord bot → Save**, then **Send test**.
3. Optional: set `SPLIT_CHANNEL_ID` to that channel's ID so splits are only accepted there.

Nothing else is needed: the bot creates its two new tables on start.

**What changed in this repo**
- `dashboard_splits.py` (new): webhook message listener, preview, persistent **Confirm credit** / **Cancel** buttons (they keep working after a restart), crediting.
- `split_logic.py` (new): pure logic: reading `split.json`, matching players to members, computing what changes, message chunking.
- `main.py`: imports `dashboard_splits` and calls `dashboard_splits.setup(...)` in `on_ready` after the database pool exists. No existing command changed.
- New tables: `dashboard_splits` (one row per split: newest message, who confirmed, when) and `dashboard_split_credits` (what each user got from each split, which is how re-sends credit only the difference).
- `tests/`: `test_split_logic.py` and `test_dashboard_flow.py` (full message → preview → confirm → edited re-send flow against a fake Discord and database). Run with `python -m unittest discover -s tests -v` (the flow test needs discord.py installed).

**`split.json` format (version 1)**
```json
{
  "type": "desync-split", "version": 1,
  "key": "<dashboard install id>-<split id>",
  "note": "Example dungeon", "taxPct": 20, "loot": 7500000, "silver": 700000,
  "parts":   [{"name": "Main split", "perPlayer": 900000,
               "players": [{"name": "curryman", "username": "currymanrust", "id": null}]}],
  "payouts": [{"name": "curryman", "username": "currymanrust", "id": null, "amount": 1800000}]
}
```
`payouts` is what gets credited (each player's total for the split); `parts` is only shown. The same `key` means the same split (a re-send after an edit).
