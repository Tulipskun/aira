# Message scheduler

The scheduler holds a queue per session key. A message waits a short settle window
(320 ms, adjusted a little by message length and the sender's pause) so a burst of
fragments is answered as one turn instead of one request each. The maximum wait is
1.5 seconds from the first message in the batch, so a continuously active channel never
delays an answer forever.

Activity in another session flushes that session's pending messages. Messages that
arrive while a turn is already being prepared ride along with it: `take_pending` hands
them over so one request answers everything, and any that arrive while the model is
still working are passed into the running turn. On process shutdown, queued batches are
flushed and active background tasks are drained for a bounded period.

Session keys are `group:<Discord channel id>`. All users in the same Discord channel
share one queue and conversation session; different channels remain isolated.
