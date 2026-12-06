# Exports

Exports provides moderator commands for CSV snapshots of server members and ZIP exports of Discord channel history. All three commands are server-only and require Manage Messages.

## Installation

Install on Red 3.5.23 or newer. Give the Red service account Git read access to this private repository, for example through a read-only SSH deploy key. Use a configured Git credential helper or SSH identity with the service account. Keep credentials out of Discord commands.

```text
[p]load downloader
[p]repo add NHCogsExports git@github.com:Pxx500/NHCogsExports.git
[p]cog install NHCogsExports exports
[p]load exports
```

`[p]` represents your server's prefix. Unload the cog with `[p]unload exports`. Each command is registered at the top level. The cog has no per-server settings.

## Commands

| Command | What it does |
|---|---|
| `[p]userdump` | Export a current member roster |
| `[p]channeldump <channel_id> [channel_ids...] [--limit N] [--after DATE or ID] [--before DATE or ID] [--order newest or oldest] [--author ID] [--has attachments, images, videos, embeds or links] [--attachments]` | Export history from text channels or individual forum posts |
| `[p]channeldumpcancel` | Cancel the server's active channel dump from a private moderator channel |

Enable **Message Content Intent** on the bot application and in the bot's intent settings for prefix commands and access to message content, embeds and attachments. Enable **Server Members Intent** for `[p]userdump`. A channel dump needs the **Guilds** intent for server and channel data.

## Server member export

Moderators use the CSV from `[p]userdump` to automate the analysis of suspected bot
waves and the banning of confirmed bots. Account creation and server join times help
identify groups for review, and the exported user IDs identify which accounts to ban.

Run `[p]userdump` in a channel hidden from `@everyone` or a private thread to download a UTF-8 CSV of
all current server members, including bot accounts. It requires Manage Messages,
the Server Members intent, and permission for the bot to view the channel, send
messages and attach files in that destination. It can run independently of role analytics.
If Discord does not return the member list within two minutes, no partial file is sent.

Each row contains `user_id`, `handle`, `display_name` (the name shown on the server),
`server_nickname` (blank if unset), `account_created_at` and `joined_at`. Both dates
are ISO timestamps in UTC. The latter is the current membership's join time and is
blank if unavailable. A CSV above the server upload limit is compressed into a ZIP.

A materially incomplete member list produces no file. A completed Gateway chunk can tolerate small count drift due to joins or departures. The command can run once every 30 seconds per server. When neither CSV nor ZIP fits the upload limit, the cog sends an error and no file.

## Channel history export

Run `[p]channeldump` without arguments in a private moderator channel to see the full syntax and available options.

To start an export, provide one or more text channel or forum post IDs separated by spaces. For a forum post, use the post's own ID, including for archived posts. The export reads its opening message and replies. Without options, every source is exported from oldest to newest, including all authors and message formats, up to the run's start time. Duplicate IDs are scanned once. Run it in a private moderator channel. The bot needs View Channel and Read Message History in every source, plus permission to view, speak and attach files in the destination. Only one dump can run per server.

| Option | Selection |
|---|---|
| `--limit N` | Export up to N matching messages per channel. Defaults to newest first when a limit is supplied |
| `--after DATE/ID` | Messages strictly after an ISO date/time or message ID |
| `--before DATE/ID` | Messages strictly before an ISO date/time or message ID |
| `--order newest/oldest` | Choose export order explicitly |
| `--author ID` | Match the actual message sender, including bot senders. Does not interpret account IDs inside log embeds |
| `--has attachments/images/videos/embeds/links` | Select one content filter. Images and videos include attachments and embeds. Links include URLs in message text and embed URLs |
| `--attachments` | Download attachment files from selected messages into the ZIPs |

Options can appear before or after the channel IDs and combine. Dates without a timezone use UTC. For example, `2026-10-01` means midnight UTC, and `2026-10-01T12:00:00+02:00` includes an explicit offset. The run's start time remains the upper bound even when a later `--before` is supplied. Filters apply before the per-channel limit, so finding matching messages can require reading more history than the exported count.

Progress is always active. One status message updates every 30 seconds with the current channel, exported message count, current message date, and elapsed time. Downloads also show completed and failed files and bytes received. Temporary API failures wait and resume after the last fetched message. Permanent history failures and unavailable attachment files produce explicitly incomplete exports containing the data collected so far.

ZIPs contain one `channel-<id>.jsonl` per source and `metadata.json` with channel names, counts, selection, completeness, and format version 3. Records preserve IDs, dates, authors, text, embeds, attachment metadata, reply references, and source links. Forwarded text, embeds, attachment metadata and original timestamps appear under `message_snapshots`. The record author is the person who forwarded the message. The `--has` filters also check each snapshot. Cached names and role labels are current observations, not historical snapshots. Keep exports private.

Without `--attachments`, attachment records contain metadata and URLs only. With it, downloaded files live under `attachments/` and their names start with the source message ID and attachment index, followed by a sanitized original filename. For forwarded files, the filename also includes the snapshot index. The record keeps Discord's reported `size` and stores the received byte count in `downloaded_size`. Each JSONL attachment record adds `download_status`, an ordered `local_files` list, and the original file's `sha256` checksum. Failed downloads have an empty list and `download_error` instead. Avatars and external media referenced by embeds are not downloaded.

ZIP sizes use the current server upload limit reported by Discord. A large export becomes numbered, independently readable ZIPs. Concatenate matching JSONL filenames in numbered ZIP order. An attachment too large for one archive is divided into raw `.part001`, `.part002`, and later parts. Extract them, concatenate their bytes in the exact `local_files` order, and verify the resulting file against `sha256`. Parts are not individually usable copies of the original file.

```text
[p]channeldump 123456789012345678
[p]channeldump 123456789012345678 234567890123456789
[p]channeldump 123456789012345678 --limit 500
[p]channeldump 123456789012345678 --after 2026-10-01 --before 2026-10-15 --order oldest
[p]channeldump 123456789012345678 --author 345678901234567890 --has attachments --attachments
[p]channeldumpcancel
```

Use `[p]channeldumpcancel` to stop the active run. Any ZIPs already uploaded stay in Discord.

## Export data and retention

The roster is built in memory. Channel history, attachment downloads and ZIPs use a temporary directory in the cog's Red data directory. Completion, failure, cancellation and graceful unload clean that directory. A process killed during an export can leave temporary files on disk. Check for abandoned `channel-dump-*` directories after an unclean shutdown.

Files sent to Discord remain in the destination until removed there. Unloading or cancelling the cog does not delete files already sent. People who can view the destination can access its files. The cog keeps no user database.
