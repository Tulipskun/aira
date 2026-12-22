# Discord integration

Aira uses `discord.py` with guild, guild-message and message-content intents. Enable Message Content Intent in the Discord Developer Portal.

## Routing

Only normal messages in the configured response channel enter the scheduler. Unknown prefix commands are ignored. Messages beginning with `!` are ignored; administration is available only through `/aira`. Bot-authored messages, other bots and webhooks are discarded: Lily talks with people, under the bot's own account. No webhook is created or used.

## Control Panel

The bot does not publish a public panel. The exact Discord user ID entered in Console is the sole owner. `/aira` opens an ephemeral private admin panel, and every component checks the same owner ID. It provides:

- Gemini API-key pool configuration.
- Live model and embedding model configuration.
- Response-channel selection.
- Lily's display name and prompt editing.

Settings are written under `.aira/` with restrictive file permissions. Do not upload that folder to GitHub.

## Slash commands

- `/aira` opens the private owner-only admin panel.

After a command schema update, the next startup replaces the global slash-command list with exactly `/aira`; other global commands are removed. The schema version is stored under `.aira/` to avoid syncing on every restart.

Each channel selected as Aira's response channel has its own conversation history and semantic/episodic memory. Everyone speaking in that channel shares its context automatically; users do not need to join or leave a group. When the owner changes the response channel, that channel uses its own isolated history.

## Message processing

Message batches are grouped by session, not by user alone. Attachments are downloaded only from Discord CDN hosts over HTTPS, with redirects disabled and a byte limit. Images are EXIF-corrected and resized to a maximum 1500-pixel edge before Gemini processing. The reply is sent as a plain text message that uses Discord's reply arrow for the message it answers (or another message the model explicitly chose from the room). When a person replies to a message, the referenced message is read from Discord even if it is older than the room window, so Lily sees what they answered. A turn may also choose to stay silent: nothing is posted and no relationship or memory state changes. A frame from her image folder is attached only when one clearly fits the moment; ordinary turns have no image. While she thinks the channel shows Discord's own typing indicator; nothing else is posted.

## Health endpoint

The bot exposes `GET /health` on `127.0.0.1:8091`. It is loopback-only and returns gateway readiness, uptime, selected channel, queue state and message counters.

## Secrets

The Gemini key and the Discord token are read from the environment first
(`AIRA_GEMINI_KEYS`, `GEMINI_API_KEY`, `AIRA_DISCORD_TOKEN`) and only then from
`.aira/settings.json` and `.aira/discord.token`. `scripts/aira.sh keycheck` says which
source is in use without printing a value. The workspace tools run without a shell and
refuse paths outside the workspace; there is no arbitrary command execution.
