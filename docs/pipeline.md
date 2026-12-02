# Conversation pipeline

1. Discord receives a message in the configured response channel. Nearby messages are batched and stored as individual room-history rows.
2. The AI Conversation Orchestrator receives the room transcript, the incoming event, the enabled cast, and each character's actual personality prompt.
3. The orchestrator selects exactly one first speaker, or returns an empty speaker ID when silence is appropriate. There is no score threshold, name-matching fallback, least-recently-spoken rule, rotation, or local speaker ranking.
4. The selected Character AI generates the character's dialogue and its own memory, relationship, mood, and expression metadata. It does not choose whether to participate or choose the next speaker; it is instructed to produce the assigned turn.
5. After that character turn is stored, the AI Conversation Orchestrator is called again with the updated room transcript and the previous speaker's identity. It selects the next character or ends the exchange.
6. This repeats without a fixed turn-count ceiling. The orchestrator owns conversational continuation and stopping. The runtime only interrupts the exchange when new human activity arrives, or when a generation fails; it does not use a local speaker fallback or cycle/turn heuristic.
7. Idle openings use the same AI orchestrator. It receives the room history and quiet-time context, then chooses whether anyone should open the conversation and who. No separate opening selector or idle-speaker rotation is used.
8. Character-to-character turns are handled through the same character reply pipeline as human-facing turns. Each character sees the shared room history and its own memories and relationship context. User profile facts remain scoped to their actual owner.
9. Semantic memory and per-character episodes are persisted in the background. The user's new messages retain priority and interrupt an ongoing character exchange.

## Separation of responsibilities

- **Conversation Orchestrator:** all speaker selection, continuation, and conversational stopping decisions.
- **Character AI:** character dialogue and character-owned state updates only.
- **Runtime:** message persistence, delivery, tool execution, token budgeting, and interruption on new room activity. Runtime code does not decide who should speak.

The conversation orchestrator uses the configured Gemini Live generation model. The separate decision-model configuration remains available for the independent tool-assistant routing flow; it is not used for character conversation speaker selection or continuation.
