# Aira

Discord AI character bot powered by Gemini and SQLite. Runtime: Python 3.13.

## Features

- One Discord bot with Isla and multiple configurable characters.
- Gemini 1 generates character dialogue; Gemini 2 selects speakers and analyzes relationship state, facts and memory.
- Multi-user group chats where each character independently decides whether to join; ordinary messages can receive no reply, direct address can draw a response, and room-wide questions can invite several voices.
- The speaker decision model (`gemini-decision-1`) scores each character's willingness to speak independently. It distinguishes direct address from a passing mention, permits silence, and allows multiple characters to join when each has something natural to add.
- Each character has isolated semantic/episodic memories and its own perspective on other characters.
- Autonomous room openings can resume an unanswered thread, make a once-per-day greeting, or start a new topic from that character's memory of the last participant. Personal memories are never sampled across other users.
- Shared per-channel conversation history, per-user relationship state and SQLite long-term memory.
- Coding workspace tools: discover files, read numbered line ranges, write/edit files, unpack/pack archives, search the web and make HTTP requests. There is deliberately no shell or arbitrary command execution.
- Owner-only Discord Control Panel for Gemini keys/models, response channel and character prompts.
- Attachment understanding for images, audio, video, PDF and text.

## Deployment

The bot runs on the operator's remote Linux host from `/root/aira` with Python 3.13 in `.venv`. SSH access details are supplied by the operator and are not stored in this repository. `.sandbox/start.sh` supervises `main.py`; the health endpoint listens on `127.0.0.1:8091`.

To deploy an update, push it to main and run on the host:

    cd /root/aira
    bash scripts/aira.sh deploy --force

The script fast-forwards to origin/main, runs the tests, restarts the bot and checks its health. A failing test leaves the running bot untouched.

On first start, paste the Discord bot token and Discord owner user ID into Console. Aira validates and saves them under .aira/discord.token and .aira/owner.id; later starts reuse them. Gemini keys may come from a private env file outside the checkout (`AIRA_GEMINI_KEYS`) or be set below. Never commit credentials.

After login, run /aira to open the private owner-only panel. Configure Gemini API keys, model names, response channel and characters there. Panel settings are stored privately in .aira/settings.json.

Invite the bot with bot and applications.commands OAuth scopes. Grant View Channels, Send Messages, Read Message History, Embed Links, Attach Files and Manage Webhooks. Aira uses one reusable webhook per character and response channel so each character has its own display name and avatar. Enable Message Content Intent in the Discord Developer Portal.

## Persistent data

Keep .aira/ persistent across restarts and code updates. It contains aira.db, credentials, API keys, model settings, selected channel and key state. Do not delete or replace it during deployment.

On the first startup of this release, Aira performs the approved one-time fresh-memory reset before importing any legacy memory: conversation history, user profiles/facts, character-to-user and character-to-character relationships, semantic/episodic memories, legacy Chroma vectors and saved Gemini thought signatures are erased. Discord credentials, owner ID, API keys, model settings and selected response channel are preserved. The .aira/fresh-memory-v1 marker makes the reset idempotent; later restarts do not erase newly created memories.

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
