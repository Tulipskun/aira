# Gemini integration

The dialogue model (`gemini-3.8-live-extended-thinking`, thinking level MEDIUM) generates Lily's replies, summaries, relationship notes and memory candidates. It runs at MEDIUM because HIGH finishes thinking after the turn closes and only a preamble is spoken; HIGH also stops the reply being valid JSON. The answer may carry `reply_to` (a Discord message id from the room) to pick which message its Discord reply points at, and an empty `reply` means she chose not to answer. Her tool turns run on `gemini-3.8-live` with their own allowance (`assistant_token_budget`, `AIRA_ASSISTANT_TPM_LIMIT`) because only that model emits Live function calls; the tool list includes `read_history` for room messages older than the prompt window. The configured Gemini embedding model creates query and document vectors.

The integration uses the Google Gen AI Python SDK Interactions API. Requests are asynchronous and use structured JSON output. API keys come from the environment first (on the deployment host, from a private env file outside the checkout) and otherwise from the owner-only Discord /aira panel, which stores them in .aira/settings.json. Keys are pooled and rotated after rate-limit responses.

Lily's prompt is characters/prompts/lily.md and is re-read on every turn, so a change made in the Control Panel applies to the next message.

The face frame is chosen after the reply by a small text model from the manifest of her image folder. It returns `none` unless a frame clearly matches the situation, so most turns carry no image.

Payload diagnostics are disabled by default. Request and response payloads may contain conversation history, attached media, system prompts and personal information.
