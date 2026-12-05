# Architecture

The runtime is Python 3.13. `.sandbox/start.sh` supervises main.py on the deployment host; Discord's gateway lifecycle is owned by discord.py. No Node.js, Bun runtime or Chroma server is required. Gemini keys may be supplied through the environment (from a private file on the host) or through the owner-only /aira panel.

- main.py: secure logging, credential prompt, startup and signal handling.
- aira/discord_app.py: Discord gateway, owner-only /aira Control Panel, message dispatch and local health endpoint.
- aira/scheduler.py: per-session debounce and bounded flush queue.
- aira/pipeline.py: speaker selection, shared room context, character turns and isolated memory retrieval.
- aira/gemini.py: social speaker scheduling, character dialogue, structured output, key rotation and prompt parsing.
- aira/memory.py: SQLite semantic and episodic memory with Python cosine similarity.
- aira/store.py: SQLite persistence and atomic/idempotent state updates.
- aira/relationships.py: relationship ladder and permission rules.
- aira/characters.py: character definitions, prompts and selection.
- aira/media.py: safe attachment download, MIME detection and image preprocessing.
- aira/liveness.py: gateway/queue activity and health metrics.
- aira/assistant.py: character tool sessions and workspace operations (file discovery, bounded reads/writes, archive handling, web search and HTTP).
- aira/permissions.py: read/write permission gates; no shell or arbitrary command execution.

SQLite is authoritative for shared room history, per-user state, per-character semantic/episodic memories and directed character-to-character relationship perspectives. Each selected character receives the same public room history but retrieves only its own long-term memories. Autonomous public openings may use only the selected character's memory associated with the last participant in that room; room and character turns never create synthetic user profiles. Runtime settings and secrets are stored under .aira/, which is Git-ignored; the deployment host also keeps a private env file outside the checkout for keys it supplies there. The bot runs as a single process supervised by `.sandbox/start.sh`, and updates are applied with `scripts/aira.sh deploy --force`.
