# Aira

Discord AI character bot powered by Gemini and SQLite. Runtime: Python 3.13.

## Features

- One Discord bot with one character: Lily, speaking under the bot's own account. No webhooks.
- Lily answers people who talk to her in the selected response channel, in a group room with a shared per-channel history, per-user relationships and SQLite long-term memory (semantic and episodic, isolated to her own namespace).
- She behaves like a person in the room rather than a product: Discord's own typing indicator while she thinks, a reply length and a way of telling it drawn fresh each turn, no repeated openings, a plain text answer sent as a Discord reply pointing at the message she answers (or the one she picks), a face frame only when one clearly fits the moment, and no work log or bookkeeping posted into the chat. She reads the room's reply arrows, can stay silent when a message is not for her, and can read older room messages than the context window through the read_history tool.
- No character-to-character conversation and no autonomous openings: she speaks when a person speaks to her.
- Coding workspace tools: discover files, read numbered line ranges, write/edit files, unpack/pack archives, read older room history, search the web and make HTTP requests. There is deliberately no shell or arbitrary command execution.
- Owner-only Discord Control Panel for Gemini keys/models, response channel and Lily's prompt.
- Attachment understanding for images, audio, video, PDF and text.

## Deployment

The bot runs on the operator's remote Linux host from `/root/aira` with Python 3.13 in `.venv`. SSH access details are supplied by the operator and are not stored in this repository. `.sandbox/start.sh` supervises `main.py`; the health endpoint listens on `127.0.0.1:8091`.

To deploy an update, push it to main and run on the host:

    cd /root/aira
    bash scripts/aira.sh deploy --force

The script fast-forwards to origin/main, runs the tests, restarts the bot and checks its health. A failing test leaves the running bot untouched.

On first start, paste the Discord bot token and Discord owner user ID into Console. Aira validates and saves them under .aira/discord.token and .aira/owner.id; later starts reuse them. Gemini keys may come from a private env file outside the checkout (`AIRA_GEMINI_KEYS`) or be set below. Never commit credentials.

After login, run /aira to open the private owner-only panel. Configure Gemini API keys, model names, response channel and Lily's prompt there. Panel settings are stored privately in .aira/settings.json.

Invite the bot with bot and applications.commands OAuth scopes. Grant View Channels, Send Messages, Read Message History and Attach Files. Enable Message Content Intent in the Discord Developer Portal.

## Persistent data

Keep .aira/ persistent across restarts and code updates. It contains aira.db, credentials, API keys, model settings, selected channel and key state. Do not delete or replace it during deployment.

On the first startup of this release, Aira performs the approved one-time fresh-memory reset before importing any legacy memory: conversation history, user profiles/facts, character-to-user and character-pair relationships, profile updates, scenes, openings, image usage, semantic/episodic memories, legacy Chroma vectors and saved Gemini thought signatures are erased. Discord credentials, owner ID, API keys, model settings and selected response channel are preserved. The .aira/fresh-memory-v2 marker makes the reset idempotent, and the time recorded in it is the room's history floor: Discord channel lines older than that are never rebuilt into the room, so old memory cannot come back on a later restart. Later restarts do not erase memories created after deployment.

Aira stores conversation history, semantic embeddings and episodic embeddings in the same SQLite database at .aira/aira.db. Semantic search uses cosine similarity in Python; no separate vector database, Chroma server, native extension, Node.js or Bun runtime is required.

Legacy .aira/chroma/ files are intentionally deleted by the approved fresh-memory reset before the legacy importer can run. The reset also creates the Chroma migration marker so erased vectors cannot be imported again.

## Local run

    python -m venv .venv
    . .venv/bin/activate
    python -m pip install -r requirements.txt
    python main.py

On first launch, enter the Discord bot token and owner ID in Console. Gemini keys can be supplied through the environment or added in /aira after the bot connects.

## Discord command

- /aira — open the private owner-only admin panel.

After a slash-command schema change, the next startup replaces the global slash-command list with exactly /aira. Unknown prefix commands are ignored.

## Data and admin commands

Inspect history and memory with aira.cli. Destructive commands are dry-run by default; add --yes to execute.

Aira is licensed under AGPL-3.0-only.
