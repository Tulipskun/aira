# Conversation pipeline

1. Discord receives a message in the configured response channel. Nearby messages are batched and stored as individual room-history rows.
2. The batch is handed to Lily, the only character. There is no speaker selection: a message from a person is always hers to answer.
3. Lily's turn reads the shared room history, her own semantic and episodic memories, the sender's profile facts and nicknames, and her relationship with that sender. The turn is built from the room context, her prompt and one fresh delivery instruction.
4. The Live model generates the dialogue and its own memory, relationship, mood and summary metadata. Tool calls run on the same open session and are logged, never posted into the chat.
5. Once the answer exists, a face frame is chosen from her folder only if one clearly fits the moment (otherwise none is sent), the reply is stored as a room-history row, and the profile, relationship, memory and episode updates are written.
6. Semantic memory and episodes are persisted in the background. A message that arrives while the turn is working joins that turn instead of waiting for the next one.

## Human-like delivery

- Discord's own typing indicator is shown while she thinks; nothing is posted in the meantime.
- The pause before the reply lands grows with the length of the reply, within a believable range, so a long answer is not delivered in the same instant as a short one.
- Every turn draws a reply-length budget and a way of telling it, and is told which openings she has already used, so consecutive turns do not sound the same.
- The answer is one plain text message, not an embed.
- There is no work log, no queue reaction and no bookkeeping message in the channel.

## Separation of responsibilities

- **Lily:** dialogue and her own state updates.
- **Runtime:** message persistence, delivery, tool execution, token budgeting and the human-like presentation.
