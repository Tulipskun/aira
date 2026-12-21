# Character

Aira has exactly one character: Lily. Her definition lives in `lily.json` and her
personality, voice, background and boundaries live in `prompts/lily.md`.

```json
{
  "id": "lily",
  "name": "Lily",
  "color": "#C7A8E8",
  "promptFile": "prompts/lily.md"
}
```

Lily answers people directly in her response channel under the bot's own Discord account.
There is no cast beside her, no webhook of her own and no scene she starts by herself: she
speaks when a person speaks to her.

Her memories and relationships with people live in her own SQLite namespace
(`<room>:character:lily`). The Discord Control Panel can rewrite her name and prompt while
Aira is running; the definition is read again on every turn, so an edit applies to the next
message without a restart.
