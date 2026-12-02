import asyncio
import unittest

from aira.scheduler import MessageScheduler


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_debounce_and_flush(self):
        flushed = []
        async def on_flush(messages):
            flushed.append(messages)
        scheduler = MessageScheduler(on_flush, debounce_ms=20, max_wait_ms=200)
        scheduler.push({"session_key": "a", "text": "one"})
        scheduler.push({"session_key": "a", "text": "two"})
        self.assertEqual(scheduler.pending_count(), 1)
        for _ in range(40):
            if flushed:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(len(flushed), 1)
        self.assertEqual([m["text"] for m in flushed[0]], ["one", "two"])
        await scheduler.close()

    async def test_immediate_flush(self):
        flushed = []
        async def on_flush(messages):
            flushed.append(messages)
        scheduler = MessageScheduler(on_flush, debounce_ms=1000)
        scheduler.push({"session_key": "a", "text": "queued"})
        scheduler.push({"session_key": "a", "text": "now", "immediate": True})
        await asyncio.sleep(0.01)
        self.assertEqual([x["text"] for x in flushed[0]], ["queued", "now"])
        await scheduler.close()


if __name__ == "__main__":
    unittest.main()


class TakePendingTests(unittest.IsolatedAsyncioTestCase):
    async def test_waiting_messages_are_handed_over_in_arrival_order(self):
        from aira.scheduler import MessageScheduler
        flushed = []

        async def on_flush(messages):
            flushed.append(messages)

        scheduler = MessageScheduler(on_flush, debounce_ms=50, max_wait_ms=100)
        scheduler.push({"session_key": "a", "channel_id": "9", "text": "first"})
        scheduler.push({"session_key": "b", "channel_id": "9", "text": "second"})
        taken = scheduler.take_pending("9")
        self.assertEqual([item["text"] for item in taken], ["first", "second"])
        self.assertEqual(scheduler.pending_count(), 0)
        await asyncio.sleep(0.2)
        self.assertEqual(flushed, [])
        await scheduler.close()

    async def test_another_channels_messages_are_not_taken(self):
        from aira.scheduler import MessageScheduler

        async def on_flush(messages):
            return None

        scheduler = MessageScheduler(on_flush, debounce_ms=50, max_wait_ms=100)
        scheduler.push({"session_key": "a", "channel_id": "10", "text": "other"})
        self.assertEqual(scheduler.take_pending("9"), [])
        self.assertEqual(scheduler.pending_count(), 1)
        await scheduler.close()
