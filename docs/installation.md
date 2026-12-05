# Installation and deployment

## Runtime

Python 3.13 with a virtual environment. The bot runs `main.py` in the foreground; no
separate vector database or Node.js runtime is involved.

    python -m venv .venv
    . .venv/bin/activate
    python -m pip install -r requirements.txt
    python main.py

## Deployment host

The running bot lives on the operator's remote Linux host. Connect over SSH with the
host, port and credentials supplied by the operator; those details are not stored in
this repository.

- Checkout: `/root/aira` (the `main` branch).
- Virtual environment: `/root/aira/.venv`.
- Runtime file: `/root/.aira.env`, readable only by the owner. It may export
  `AIRA_GEMINI_KEYS` and `AIRA_OWNER_ID`. Never commit its values.
- Bot log: `/root/aira-live.log` (and its `.offset` file).
- Health endpoint: `http://127.0.0.1:8091/health`, bound to loopback only.

`main.py` asks for the Discord bot token and owner ID in Console on first start and
saves them under `.aira/discord.token` and `.aira/owner.id`. Later starts reuse both.
Gemini keys may come from the environment or be set in the owner-only `/aira` panel;
the environment takes precedence.

## Discord setup

Enable Message Content Intent in the Discord Developer Portal. Invite the bot with the
`bot` and `applications.commands` scopes and grant View Channels, Send Messages, Read
Message History, Embed Links, Attach Files and Manage Webhooks. Aira uses one reusable
webhook per character and response channel.

## Process supervision

`.sandbox/start.sh` is the supervisor. It loads `.aira.env`, starts
`.venv/bin/python -u main.py` detached, appends to the log, and checks every 30 seconds
that the process is still alive. It does not go through `scripts/aira.sh`, so an update
can restart the bot without stopping the supervisor itself.

## Deploying an update

Push the change to `main`, then on the deployment host run:

    cd /root/aira
    bash scripts/aira.sh deploy --force

The script fetches and fast-forwards to `origin/main`, runs the test suite, stops the
current bot gracefully, starts it again, and verifies both the process and the health
endpoint. Without `--force` it skips the restart when the local commit did not change.
If the tests fail, the running bot is left untouched.

## Persistent storage and upgrades

Keep these paths across restarts and code updates:

- `.aira/aira.db` — conversation history, structured state, semantic and episodic memories.
- `.aira/settings.json` — settings saved from `/aira`, when that panel is used.
- `.aira/discord-config.json` — selected response channel.
- `.aira/discord.token` and `.aira/owner.id` — verified credentials with owner-only permissions.
- `.aira/gemini-tpm.json`, `.aira/decision-tpm.json`, `.aira/assistant-tpm.json` — token ledgers.

Do not delete or replace `.aira/` during an update.

Older installations may have `.aira/chroma/`. The new runtime tries to import the old
Chroma collections once if the Chroma Python package is still present. It retains the
old files after a successful import. If the package is unavailable, it logs a warning
and leaves the legacy files untouched; SQLite memory then starts empty. Keep the legacy
directory until migration is confirmed or the data is no longer needed.

## Troubleshooting

- Token prompt repeats: ensure `.aira/discord.token` persists across restarts.
- Bot connects but ignores messages: select the response channel in `/aira` and enable Message Content Intent.
- Gemini API key missing: set `AIRA_GEMINI_KEYS` in the private env file or add one through `/aira`.
- Health check fails: inspect `/root/aira-live.log` and confirm `.sandbox/start.sh` is running.
- Memory appears empty: check startup logs for the legacy Chroma migration warning. Do not delete `.aira/chroma/` until old records are imported.
- Data disappears after redeploy: preserve `.aira/` on the host's persistent storage.
