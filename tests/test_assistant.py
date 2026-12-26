import asyncio
import getpass
import os
import tempfile
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira import assistant, assistant_tools
from aira.characters import load_character
from aira.store import Store, utc_now


def writer():
    return load_character()









class LiveInputTests(unittest.IsolatedAsyncioTestCase):
    """A message that arrives mid-turn joins the turn that is running."""

    async def test_new_text_is_sent_into_the_open_session(self):
        sent: list[str] = []
        replies = asyncio.Queue()

        class FakeSession:
            async def send_client_content(self, turns, turn_complete=True):
                sent.append(turns.parts[0].text)

            def receive(self):
                return self

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await replies.get()

        class FakeLive:
            def connect(self, model=None, config=None):
                session = FakeSession()

                class Cm:
                    async def __aenter__(self_inner):
                        return session

                    async def __aexit__(self_inner, *exc):
                        return False
                return Cm()

        class FakeClient:
            aio = type("Aio", (), {"live": FakeLive()})()

        async def produce():
            await asyncio.sleep(0.05)
            await replies.put(type("Msg", (), {"server_content": type(
                "C", (), {"output_transcription": type("T", (), {"text": "ตอบแล้วค่ะ"})()})()})())
            await replies.put(StopAsyncIteration())

        queue = ["มีข้อความใหม่: ทำไมรันไม่ได้?"]

        def next_input() -> str:
            return queue.pop() if queue else ""

        with patch.object(assistant.gemini, "live_client", new=lambda *a, **k: FakeClient()), \
             patch.object(assistant, "INPUT_CHECK_SECONDS", 0.01), \
             patch.object(assistant, "QUIET_SECONDS", 0.2), \
             patch.object(assistant, "assistant_token_budget") as budget, \
             patch.object(assistant.store, "record_usage", new=lambda *a, **k: None):
            budget.reserve = AsyncMock(return_value=object())
            budget.settle = AsyncMock()
            task = asyncio.create_task(produce())
            reply = await assistant.respond("ทำงานนี้ให้หน่อย", "group:1", writer(),
                                            next_input=next_input)
            await task
        self.assertIn("ทำไมรันไม่ได้", " ".join(sent))
        self.assertIn("ตอบแล้วค่ะ", reply)


class FastTurnCompleteTests(unittest.IsolatedAsyncioTestCase):
    """A finished answer does not sit idle for the tool-call grace period."""

    async def test_turn_complete_returns_the_answer_without_waiting(self):
        replies = asyncio.Queue()

        class FakeSession:
            async def send_client_content(self, turns, turn_complete=True):
                pass

            def receive(self):
                return self

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await replies.get()

        class FakeLive:
            def connect(self, model=None, config=None):
                session = FakeSession()

                class Cm:
                    async def __aenter__(self_inner):
                        return session

                    async def __aexit__(self_inner, *exc):
                        return False
                return Cm()

        class FakeClient:
            aio = type("Aio", (), {"live": FakeLive()})()

        async def produce():
            await replies.put(type("Msg", (), {"server_content": SimpleNamespace(
                output_transcription=SimpleNamespace(text="เสร็จแล้วค่ะ"),
                turn_complete=True)})())

        with patch.object(assistant.gemini, "live_client", new=lambda *a, **k: FakeClient()), \
             patch.object(assistant, "INPUT_CHECK_SECONDS", 5.0), \
             patch.object(assistant, "QUIET_SECONDS", 30.0), \
             patch.object(assistant, "assistant_token_budget") as budget, \
             patch.object(assistant.store, "record_usage", new=lambda *a, **k: None):
            budget.reserve = AsyncMock(return_value=object())
            budget.settle = AsyncMock()
            task = asyncio.create_task(produce())
            reply = await asyncio.wait_for(assistant.respond("สวัสดี", "group:1", writer()), 2.0)
            await task
        self.assertEqual(reply, "เสร็จแล้วค่ะ")

    async def test_generation_complete_returns_before_audio_turn_complete(self):
        replies = asyncio.Queue()

        class FakeSession:
            async def send_client_content(self, turns, turn_complete=True):
                pass

            def receive(self):
                return self

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await replies.get()

        class FakeLive:
            def connect(self, model=None, config=None):
                session = FakeSession()

                class Cm:
                    async def __aenter__(self_inner):
                        return session

                    async def __aexit__(self_inner, *exc):
                        return False

                return Cm()

        class FakeClient:
            aio = type("Aio", (), {"live": FakeLive()})()

        async def produce():
            await replies.put(type("Msg", (), {"server_content": SimpleNamespace(
                output_transcription=SimpleNamespace(text="ตอบแล้วค่ะ"),
                generation_complete=True,
                turn_complete=False)})())

        with patch.object(assistant.gemini, "live_client", new=lambda *a, **k: FakeClient()), \
             patch.object(assistant, "INPUT_CHECK_SECONDS", 5.0), \
             patch.object(assistant, "QUIET_SECONDS", 30.0), \
             patch.object(assistant, "assistant_token_budget") as budget, \
             patch.object(assistant.store, "record_usage", new=lambda *a, **k: None):
            budget.reserve = AsyncMock(return_value=object())
            budget.settle = AsyncMock()
            task = asyncio.create_task(produce())
            reply = await asyncio.wait_for(assistant.respond("สวัสดี", "group:1", writer()), 2.0)
            await task
        self.assertEqual(reply, "ตอบแล้วค่ะ")


class LiveCloseTimeoutTests(unittest.TestCase):
    def test_live_session_close_timeout_is_shortened(self):
        websocket = SimpleNamespace(close_timeout=10.0)
        assistant.gemini.shorten_live_close_timeout(SimpleNamespace(_ws=websocket))
        self.assertEqual(websocket.close_timeout, assistant.gemini.LIVE_CLOSE_TIMEOUT_SECONDS)


class RedactionTests(unittest.TestCase):
    """A secret is never printed into the room, and the notice does not name it."""

    def _patched(self):
        from aira import assistant_tools
        return patch.multiple(
            assistant_tools.config,
            discord_token="tok-abcdefghij",
            owner_id="617201465437716493",
            gemini1_keys=["AQ.Ab8RN6K7WeORuZt"],
            embedding_keys=[],
        )

    def test_a_key_a_token_and_the_owner_id_are_taken_out(self):
        from aira import assistant_tools

        with self._patched():
            masked = assistant_tools._redact(
                "token=tok-abcdefghij owner 617201465437716493 key AQ.Ab8RN6K7WeORuZt")
        self.assertNotIn("tok-abcdefghij", masked)
        self.assertNotIn("617201465437716493", masked)
        self.assertNotIn("AQ.Ab8RN6K7WeORuZt", masked)
        self.assertIn(assistant_tools.REDACTED, masked)

    def test_a_short_value_is_left_alone_rather_than_eaten(self):
        from aira import assistant_tools

        with self._patched():
            self.assertEqual(assistant_tools._redact("short and 617201465437716493"),
                             "short and [ตัดออก: ข้อมูลลับ]")


class WebSearchTests(unittest.IsolatedAsyncioTestCase):
    """The search is a Live turn of its own: it needs its budget and its clock."""

    class FakeStream:
        def __init__(self, messages):
            self._messages = list(messages)

        async def __anext__(self):
            if not self._messages:
                raise StopAsyncIteration
            return self._messages.pop(0)

    class FakeSession:
        def __init__(self, messages):
            self._messages = messages
            self.sent = []

        async def send_client_content(self, turns, turn_complete=True):
            self.sent.append(turns)

        def receive(self):
            return WebSearchTests.FakeStream(self._messages)

    class FakeLive:
        def __init__(self, session):
            self._session = session

        def connect(self, **_kwargs):
            session = self._session

            class Manager:
                async def __aenter__(self):
                    return session

                async def __aexit__(self, *_args):
                    return False

            return Manager()

    async def test_a_search_spends_its_budget_and_keeps_what_was_said(self):
        from aira import assistant_tools

        message = SimpleNamespace(
            usage_metadata=SimpleNamespace(prompt_token_count=120, response_token_count=40),
            server_content=SimpleNamespace(
                output_transcription=SimpleNamespace(text="Gemini Live รองรับ function calling"),
                turn_complete=True),
        )
        session = self.FakeSession([message])
        client = SimpleNamespace(aio=SimpleNamespace(live=self.FakeLive(session)))
        with patch.object(assistant_tools.gemini, "live_client", return_value=client), \
             patch.object(assistant_tools, "assistant_token_budget") as budget, \
             patch.object(assistant_tools, "SEARCH_QUIET_SECONDS", 0.01):
            budget.reserve = AsyncMock(return_value="r1")
            budget.settle = AsyncMock()
            result = await assistant_tools._web_search("function calling")
        self.assertIn("function calling", result["answer"])
        budget.reserve.assert_awaited_once()
        budget.settle.assert_awaited_once()
        self.assertEqual(len(session.sent), 1)

    async def test_an_empty_search_is_refused_before_a_socket_is_opened(self):
        from aira import assistant_tools

        with patch.object(assistant_tools.gemini, "live_client") as live:
            result = await assistant_tools._web_search("   ")
        self.assertIn("error", result)
        live.assert_not_called()


class WebSearchPipelineTests(unittest.IsolatedAsyncioTestCase):
    """Grounding, parallel fetch and the sub-agent summary run in one call."""

    SOURCES = [{"title": "a.example", "url": "https://a.example/1"},
               {"title": "b.example", "url": "https://b.example/2"},
               {"title": "dead.example", "url": "https://dead.example/3"}]

    def _grounded(self):
        return {"answer": "สั้น ๆ", "links": [s["url"] for s in self.SOURCES],
                "sources": list(self.SOURCES)}

    async def test_sources_are_fetched_in_parallel_and_summarised(self):
        seen = {}

        async def fetch(source):
            await asyncio.sleep(0.05)
            if source["title"] == "dead.example":
                return None
            return {**source, "text": f"เนื้อหาจาก {source['title']}"}

        async def summarize(question, pages):
            seen["question"] = question
            seen["titles"] = [page["title"] for page in pages]
            return "สรุปจากสองแหล่ง (a.example)"

        with patch.object(assistant_tools, "_grounded_search",
                          new=AsyncMock(return_value=self._grounded())), \
             patch.object(assistant_tools, "_fetch_page", new=fetch), \
             patch.object(assistant_tools, "_summarize_search", new=summarize):
            started = asyncio.get_running_loop().time()
            result = await assistant_tools._web_search("ราคาทองวันนี้")
            elapsed = asyncio.get_running_loop().time() - started
        # Three 50ms fetches in parallel finish well under the 150ms serial time.
        self.assertLess(elapsed, 0.14)
        self.assertEqual(result["summary"], "สรุปจากสองแหล่ง (a.example)")
        self.assertEqual(result["fetched"], 2)
        self.assertEqual(result["sources"], self.SOURCES)
        self.assertEqual(seen["titles"], ["a.example", "b.example"])

    async def test_citations_use_the_real_page_url_not_the_redirect(self):
        # Both a.example redirects land on the same real page; it is
        # summarised once and cited by its real URL, while the unfetched
        # source keeps its grounded redirect.
        async def fetch(source):
            if source["title"] == "dead.example":
                return None
            return {"title": source["title"], "url": "https://a.example/real",
                    "source_url": source["url"], "text": "เนื้อหา"}

        async def summarize(question, pages):
            self.assertEqual(len(pages), 1)
            return "สรุป (a.example)"

        with patch.object(assistant_tools, "_grounded_search",
                          new=AsyncMock(return_value=self._grounded())), \
             patch.object(assistant_tools, "_fetch_page", new=fetch), \
             patch.object(assistant_tools, "_summarize_search", new=summarize):
            result = await assistant_tools._web_search("ราคาทองวันนี้")
        self.assertEqual(result["fetched"], 1)
        self.assertEqual(result["links"],
                         ["https://a.example/real", "https://dead.example/3"])
        self.assertEqual([s["url"] for s in result["sources"]],
                         ["https://a.example/real", "https://dead.example/3"])

    async def test_no_fetchable_page_returns_the_grounded_result(self):
        summarize = AsyncMock()
        with patch.object(assistant_tools, "_grounded_search",
                          new=AsyncMock(return_value=self._grounded())), \
             patch.object(assistant_tools, "_fetch_page", new=AsyncMock(return_value=None)), \
             patch.object(assistant_tools, "_summarize_search", new=summarize):
            result = await assistant_tools._web_search("ราคาทองวันนี้")
        self.assertNotIn("summary", result)
        self.assertNotIn("error", result)
        self.assertEqual(result["answer"], "สั้น ๆ")
        self.assertEqual(result["fetched"], 0)
        summarize.assert_not_awaited()

    async def test_a_failed_summary_still_returns_links_and_sources(self):
        async def fetch(source):
            return {**source, "text": "เนื้อหา"}

        with patch.object(assistant_tools, "_grounded_search",
                          new=AsyncMock(return_value=self._grounded())), \
             patch.object(assistant_tools, "_fetch_page", new=fetch), \
             patch.object(assistant_tools, "_summarize_search",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            result = await assistant_tools._web_search("ราคาทองวันนี้")
        self.assertNotIn("summary", result)
        self.assertNotIn("error", result)
        self.assertEqual(result["links"], [s["url"] for s in self.SOURCES])
        self.assertEqual(result["fetched"], 3)

    async def test_summary_ends_at_generation_complete_without_turn_complete(self):
        # The Live model sends generation_complete and then goes quiet;
        # turn_complete may never arrive, so waiting for it alone would
        # burn the whole quiet timeout on every summary.
        def message(text=None, generation_complete=False):
            return SimpleNamespace(server_content=SimpleNamespace(
                output_transcription=SimpleNamespace(text=text) if text else None,
                generation_complete=generation_complete, turn_complete=False))

        class Session:
            async def send_client_content(self, turns, turn_complete=True):
                pass

            def receive(self):
                async def stream():
                    yield message("ทองขายออกบาทละ 58,500 (a.example)")
                    yield message(generation_complete=True)
                    await asyncio.sleep(30)  # turn_complete never comes
                    yield message("สายเกินไป")
                return stream()

        class Live:
            def connect(self, **_kwargs):
                class Manager:
                    async def __aenter__(self):
                        return Session()

                    async def __aexit__(self, *_args):
                        return False

                return Manager()

        client = SimpleNamespace(aio=SimpleNamespace(live=Live()))
        pages = [{"title": "a.example", "url": "https://a.example/1",
                  "text": "ราคาทองวันนี้"}]
        with patch.object(assistant_tools.gemini, "live_client", return_value=client), \
             patch.object(assistant_tools, "assistant_token_budget") as budget, \
             patch.object(assistant_tools, "SUMMARY_QUIET_SECONDS", 30.0):
            budget.reserve = AsyncMock(return_value="r1")
            budget.settle = AsyncMock()
            summary = await asyncio.wait_for(
                assistant_tools._summarize_search("ราคาทองวันนี้", pages), 2.0)
        self.assertEqual(summary, "ทองขายออกบาทละ 58,500 (a.example)")

    def test_html_is_reduced_to_visible_text(self):
        raw = ("<html><head><title>หัว</title><style>.x{}</style></head><body>"
               "<nav>เมนู</nav><script>alert(1)</script>"
               "<p>ราคาทอง &amp; เงิน</p><p>บาทละ 58,000</p></body></html>").encode()
        text = assistant_tools._html_to_text(raw, "text/html; charset=utf-8")
        self.assertIn("ราคาทอง & เงิน", text)
        self.assertIn("58,000", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("เมนู", text)


class SlowToolInputTests(unittest.IsolatedAsyncioTestCase):
    """A message that arrives while a tool runs joins the turn, not the queue."""

    async def test_text_is_sent_while_the_tool_is_still_running(self):
        sent: list[str] = []
        replies = asyncio.Queue()

        class FakeSession:
            async def send_client_content(self, turns, turn_complete=True):
                sent.append(turns.parts[0].text)

            async def send_tool_response(self, function_responses):
                sent.append("tool-response")

            def receive(self):
                return self

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await replies.get()

        class FakeLive:
            def connect(self, model=None, config=None):
                session = FakeSession()

                class Cm:
                    async def __aenter__(self_inner):
                        return session

                    async def __aexit__(self_inner, *exc):
                        return False
                return Cm()

        class FakeClient:
            aio = type("Aio", (), {"live": FakeLive()})()

        async def slow_tool(*args, **kwargs):
            await asyncio.sleep(0.3)
            return []

        async def produce():
            await asyncio.sleep(0.02)
            call = type("Call", (), {"function_calls": []})()
            await replies.put(type("Msg", (), {"tool_call": call})())
            await asyncio.sleep(0.5)
            await replies.put(type("Msg", (), {"server_content": type(
                "C", (), {"output_transcription": type("T", (), {"text": "เสร็จแล้ว"})()})()})())
            await replies.put(StopAsyncIteration())

        queue = ["เพิ่ม: ทำไมยังไม่เสร็จ?"]

        def next_input() -> str:
            return queue.pop() if queue else ""

        with patch.object(assistant.gemini, "live_client", new=lambda *a, **k: FakeClient()), \
             patch.object(assistant, "_tool_responses", new=slow_tool), \
             patch.object(assistant, "INPUT_CHECK_SECONDS", 0.02), \
             patch.object(assistant, "QUIET_SECONDS", 0.2), \
             patch.object(assistant, "assistant_token_budget") as budget, \
             patch.object(assistant.store, "record_usage", new=lambda *a, **k: None):
            budget.reserve = AsyncMock(return_value=object())
            budget.settle = AsyncMock()
            task = asyncio.create_task(produce())
            await assistant.respond("ทำงานนี้", "group:1", writer(), next_input=next_input)
            await task
        self.assertTrue(any("ทำไมยังไม่เสร็จ" in item for item in sent))
        self.assertLess(sent.index(next(i for i in sent if "ทำไมยังไม่เสร็จ" in i)),
                        sent.index("tool-response"))


class ToolSetTests(unittest.IsolatedAsyncioTestCase):
    """The tools are a fixed list, and every file tool works in one place."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name) / "workspace"
        self.workspace.mkdir()
        self.store = Store(Path(self.temp.name) / "tools.db")
        self.patches = [
            patch.object(assistant, "store", self.store),
            patch.object(assistant_tools, "store", self.store),
            patch.object(assistant.config, "workspace_root", self.workspace),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    def test_a_request_for_work_is_answered_with_work_not_just_a_line(self):
        """A person asking for code must be served by the tools in that turn."""
        self.assertIn("ต้องเรียก tool ลงมือทำในเทิร์นนี้ให้เสร็จก่อน", assistant.TOOL_INSTRUCTIONS)
        config = assistant._live_config("persona")
        self.assertIn("persona", config.system_instruction)
        self.assertIn("ต้องเรียก tool ลงมือทำ", config.system_instruction)
        self.assertEqual(len(config.tools[0].function_declarations), len(assistant.declarations()))

    def test_the_tool_list_exposes_workspace_tools_without_a_shell(self):
        names = [item.name for item in assistant.declarations()]
        self.assertEqual(names, ["read_file", "list_files", "write_file", "edit_file", "unpack", "pack",
                                 "send_file", "read_history", "read_attachment", "web_search", "curl"])
        self.assertIn("read_history", assistant.TOOL_INSTRUCTIONS)
        self.assertIn("read_attachment", assistant.TOOL_INSTRUCTIONS)

    async def test_read_history_returns_older_room_lines_with_filters(self):
        for index, text in enumerate(("คุยเรื่องชา", "คุยเรื่องหนังสือ", "คุยเรื่องสวน")):
            self.store.save_message(
                "user", text, f"2026-12-22T0{index + 1}:00:00Z", "group:7", "1", "Alice",
                discord_message_id=f"hist-{index}")
        boundary = self.store.save_message(
            "user", "ข้อความล่าสุด", "2026-12-22T05:00:00Z", "group:7", "1", "Alice")
        self.assertGreater(boundary, 0)
        latest = await assistant.run_tool(
            "read_history", {"limit": 2}, "group:7", writer())
        self.assertEqual(latest["count"], 2)
        self.assertIn("คุยเรื่องสวน", latest["messages"])
        self.assertIn("ข้อความล่าสุด", latest["messages"])
        self.assertNotIn("คุยเรื่องชา", latest["messages"])
        older = await assistant.run_tool(
            "read_history", {"before": "2026-12-22T02:30:00Z"}, "group:7", writer())
        self.assertIn("คุยเรื่องชา", older["messages"])
        self.assertNotIn("คุยเรื่องสวน", older["messages"])
        found = await assistant.run_tool(
            "read_history", {"search": "หนังสือ"}, "group:7", writer())
        self.assertEqual(found["count"], 1)
        self.assertIn("คุยเรื่องหนังสือ", found["messages"])
        self.assertIn("[id:", found["messages"])

    async def test_read_attachment_fetches_the_original_from_discord(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        class FakeChannel:
            fetch_message = AsyncMock(return_value=SimpleNamespace(attachments=[
                SimpleNamespace(filename="shot.jpg", url="https://cdn.discordapp.com/shot.jpg",
                                proxy_url=None, content_type="image/jpeg", size=1234)]))

        prepared = SimpleNamespace(parts=[{"type": "image", "data": "aGk=", "mime_type": "image/png"}],
                                   summary="shot.jpg [image]", has_visual=True)
        channel = FakeChannel()
        with patch.object(assistant_tools.media, "prepare_attachments",
                          new=AsyncMock(return_value=prepared)) as prepare:
            result = await assistant.run_tool(
                "read_attachment", {"message_id": "1584948800328437802"}, "group:1", writer(),
                channel=channel)
        channel.fetch_message.assert_awaited_once_with(1584948800328437802)
        prepare.assert_awaited_once()
        self.assertEqual(result["attachments"], "shot.jpg [image]")
        self.assertTrue(result["has_visual"])
        self.assertEqual(result["_parts"][0]["type"], "image")

    async def test_read_attachment_rejects_a_missing_or_malformed_id(self):
        result = await assistant.run_tool(
            "read_attachment", {"message_id": "not-a-number"}, "group:1", writer(),
            channel=None)
        self.assertIn("error", result)

    async def test_tool_responses_keep_images_out_of_the_function_response(self):
        call = SimpleNamespace(function_calls=[SimpleNamespace(
            id="c1", name="read_attachment", args={"message_id": "1"})])
        images: list[dict] = []
        result = {"attachments": "shot.jpg [image]", "_parts": [{"type": "image"}]}
        with patch.object(assistant, "run_tool", new=AsyncMock(return_value=result)):
            responses = await assistant._tool_responses(
                call, "group:1", writer(), images=images)
        self.assertNotIn("_parts", responses[0].response)
        self.assertEqual(responses[0].response["attachments"], "shot.jpg [image]")
        self.assertEqual(images, [{"type": "image"}])


    async def test_a_file_is_written_inside_the_workspace(self):
        result = await assistant.run_tool(
            "write_file", {"path": "game/index.html", "content": "<h1>hi</h1>\n"}, "group:1",
            writer())
        self.assertEqual(result["bytes"], len("<h1>hi</h1>\n"))
        self.assertEqual((self.workspace / "game/index.html").read_text(), "<h1>hi</h1>\n")

    async def test_a_path_outside_the_workspace_is_refused(self):
        for path in ("../escape.txt", "/etc/passwd", "../../etc/x"):
            result = await assistant.run_tool(
                "write_file", {"path": path, "content": "x"}, "group:1", writer())
            self.assertIn("error", result, path)

    async def test_a_file_is_read_back_the_same(self):
        (self.workspace / "note.txt").write_text("hello", "utf-8")
        result = await assistant.run_tool("read_file", {"path": "note.txt"}, "group:1", writer())
        self.assertEqual(result["content"], "hello")

    async def test_read_file_returns_numbered_line_ranges(self):
        (self.workspace / "lines.py").write_text("one\ntwo\nthree\nfour\n", "utf-8")
        result = await assistant.run_tool(
            "read_file", {"path": "lines.py", "start_line": 2, "end_line": 3}, "group:1", writer())
        self.assertEqual(result["content"], "two\nthree\n")
        self.assertEqual((result["start_line"], result["end_line"], result["total_lines"]), (2, 3, 4))

    async def test_send_file_hands_a_workspace_file_to_the_turn(self):
        (self.workspace / "report.html").write_text("<h1>เสร็จแล้ว</h1>", "utf-8")
        handed: list[str] = []
        result = await assistant.run_tool("send_file", {"path": "report.html"}, "group:1",
                                          writer(), on_file=handed.append)
        self.assertTrue(result["attached"])
        self.assertEqual(result["file"], "report.html")
        self.assertEqual(handed, ["report.html"])

    async def test_send_file_refuses_a_path_outside_the_workspace(self):
        handed: list[str] = []
        result = await assistant.run_tool("send_file", {"path": "../secret.txt"}, "group:1",
                                          writer(), on_file=handed.append)
        self.assertIn("error", result)
        self.assertEqual(handed, [])

    async def test_send_file_refuses_an_empty_file(self):
        (self.workspace / "empty.txt").write_text("", "utf-8")
        result = await assistant.run_tool("send_file", {"path": "empty.txt"}, "group:1", writer())
        self.assertIn("error", result)

    async def test_list_files_discovers_project_files_but_skips_runtime_and_hidden_data(self):
        (self.workspace / "src").mkdir()
        (self.workspace / "src/main.py").write_text("pass\n", "utf-8")
        for folder in (".git", ".aira", ".venv", "node_modules", "__pycache__"):
            (self.workspace / folder).mkdir()
            (self.workspace / folder / "secret.py").write_text("secret", "utf-8")
        (self.workspace / ".github" / "workflows").mkdir(parents=True)
        (self.workspace / ".github" / "workflows" / "ci.yml").write_text("name: CI", "utf-8")
        result = await assistant.run_tool("list_files", {}, "group:1", writer())
        self.assertEqual([item["path"] for item in result["files"]],
                         [".github/workflows/ci.yml", "src/main.py"])
        self.assertFalse(result["truncated"])

    async def test_list_files_refuses_paths_outside_the_workspace(self):
        result = await assistant.run_tool("list_files", {"path": "../"}, "group:1", writer())
        self.assertIn("error", result)

    async def test_edit_file_requires_write_permission(self):
        (self.workspace / "note.txt").write_text("before", "utf-8")
        with patch.object(assistant.config, "permission_level", 1):
            result = await assistant.run_tool(
                "edit_file", {"path": "note.txt", "old_text": "before", "new_text": "after"},
                "group:1", writer())
        self.assertIn("error", result)
        self.assertEqual((self.workspace / "note.txt").read_text(), "before")


    async def test_edit_replaces_exactly_one_passage(self):
        (self.workspace / "note.txt").write_text("alpha beta gamma", "utf-8")
        result = await assistant.run_tool(
            "edit_file", {"path": "note.txt", "old_text": "beta", "new_text": "BETA"},
            "group:1", writer())
        self.assertEqual(result["replaced"], 1)
        self.assertEqual((self.workspace / "note.txt").read_text(), "alpha BETA gamma")

    async def test_edit_refuses_a_passage_that_is_absent_or_repeated(self):
        (self.workspace / "note.txt").write_text("same same", "utf-8")
        missing = await assistant.run_tool(
            "edit_file", {"path": "note.txt", "old_text": "nope", "new_text": "x"}, "group:1",
            writer())
        repeated = await assistant.run_tool(
            "edit_file", {"path": "note.txt", "old_text": "same", "new_text": "x"}, "group:1",
            writer())
        self.assertIn("error", missing)
        self.assertIn("error", repeated)
        self.assertEqual((self.workspace / "note.txt").read_text(), "same same")

    async def test_a_package_is_unpacked_inside_the_workspace(self):
        import zipfile
        archive = self.workspace / "pkg.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("app/main.py", "print(1)\n")
        result = await assistant.run_tool(
            "unpack", {"path": "pkg.zip", "name": "pkg"}, "group:1", writer())
        self.assertIn("files", result)
        self.assertTrue((self.workspace / "pkg/app/main.py").is_file())

    async def test_an_archive_member_cannot_escape_the_workspace(self):
        import zipfile
        archive = self.workspace / "evil.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("../../escaped.txt", "x")
        result = await assistant.run_tool(
            "unpack", {"path": "evil.zip", "name": "evil"}, "group:1", writer())
        self.assertIn("files", result)                  # the member is dropped, not written
        self.assertFalse((self.workspace.parent / "escaped.txt").exists())

    async def test_a_folder_is_packed_into_one_file_inside_the_workspace(self):
        (self.workspace / "build").mkdir()
        (self.workspace / "build/app.js").write_text("console.log(1)", "utf-8")
        result = await assistant.run_tool(
            "pack", {"path": "build", "name": "build.zip"}, "group:1", writer())
        self.assertTrue((self.workspace / result["file"]).is_file())
        self.assertEqual(result["files"], 1)

    async def test_curl_refuses_a_url_that_is_not_http(self):
        result = await assistant.run_tool("curl", {"url": "file:///etc/passwd"}, "group:1", writer())
        self.assertIn("error", result)

    async def test_curl_refuses_private_loopback_and_metadata_addresses(self):
        for url in ("http://127.0.0.1:8091/health", "http://localhost/",
                    "http://169.254.169.254/latest/meta-data/", "http://10.0.0.1/"):
            result = await assistant.run_tool("curl", {"url": url}, "group:1", writer())
            self.assertIn("error", result, url)

    async def test_only_public_unicast_endpoints_pass_the_curl_check(self):
        for url in ("http://127.0.0.1/", "https://[::1]/", "http://169.254.169.254/",
                    "http://192.168.1.1/", "http://[fd00::1]/"):
            self.assertFalse(await assistant_tools._public_endpoint(url))
        self.assertTrue(await assistant_tools._public_endpoint("https://93.184.216.34/"))

    async def test_curl_stops_reading_when_the_body_is_too_large(self):
        class Body:
            def __init__(self):
                self.reads = 0

            async def iter_chunked(self, size):
                for _ in range(3):
                    self.reads += 1
                    yield b"x" * size

        body = Body()

        class Response:
            status = 200
            headers = {"Content-Type": "text/plain"}
            content = body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class Session:
            def request(self, *args, **kwargs):
                return Response()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        with (
            patch.object(assistant_tools, "_public_endpoint", new=AsyncMock(return_value=True)),
            patch("aiohttp.ClientSession", return_value=Session()),
        ):
            result = await assistant_tools._curl("https://example.test/big")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["bytes"], assistant_tools.CURL_TEXT_BYTES)
        self.assertEqual(body.reads, 1)





class SlowFirstResponseTests(unittest.IsolatedAsyncioTestCase):
    """A slow answer is still read: polling the room must not cancel the open read."""

    async def test_a_first_chunk_after_the_poll_interval_is_kept(self):
        class FakeSession:
            async def send_client_content(self, turns, turn_complete=True):
                pass

            def receive(self):
                async def stream():
                    await asyncio.sleep(0.08)
                    yield SimpleNamespace(server_content=SimpleNamespace(
                        output_transcription=SimpleNamespace(text="ตอบช้าแต่มาค่ะ"),
                        generation_complete=True, turn_complete=False))
                return stream()

        class FakeLive:
            def connect(self, model=None, config=None):
                class Cm:
                    async def __aenter__(self_inner):
                        return FakeSession()

                    async def __aexit__(self_inner, *exc):
                        return False

                return Cm()

        class FakeClient:
            aio = type("Aio", (), {"live": FakeLive()})()

        with patch.object(assistant.gemini, "live_client", new=lambda *a, **k: FakeClient()), \
             patch.object(assistant, "INPUT_CHECK_SECONDS", 0.01), \
             patch.object(assistant, "QUIET_SECONDS", 0.3), \
             patch.object(assistant, "assistant_token_budget") as budget, \
             patch.object(assistant.store, "record_usage", new=lambda *a, **k: None):
            budget.reserve = AsyncMock(return_value=object())
            budget.settle = AsyncMock()
            reply = await asyncio.wait_for(
                assistant.respond("สวัสดี", "group:1", writer()), 2.0)
        self.assertEqual(reply, "ตอบช้าแต่มาค่ะ")


class ToolFollowupTests(unittest.IsolatedAsyncioTestCase):
    """A tool round that closes its socket without words is answered in the next turn."""

    async def test_tool_results_are_answered_in_a_followup_session(self):
        questions: list[str] = []
        connects: list[str] = []

        def message(text=None):
            content = SimpleNamespace(
                output_transcription=SimpleNamespace(text=text) if text is not None else None,
                generation_complete=text is not None,
                turn_complete=text is not None,
            )
            return SimpleNamespace(server_content=content)

        class FirstSession:
            async def send_client_content(self, turns, turn_complete=True):
                questions.append(turns.parts[0].text)

            def receive(self):
                async def stream():
                    call = SimpleNamespace(function_calls=[SimpleNamespace(
                        id="c1", name="read_history", args={"limit": 2})])
                    yield SimpleNamespace(tool_call=call)
                    yield message()
                return stream()

            async def send_tool_response(self, function_responses):
                self.responses = function_responses

        class SecondSession:
            async def send_client_content(self, turns, turn_complete=True):
                questions.append(turns.parts[0].text)

            def receive(self):
                async def stream():
                    yield message("ข้อความแรกคือสวัสดีค่ะ")
                return stream()

        class FakeLive:
            def __init__(self):
                self.count = 0

            def connect(self, model=None, config=None):
                self.count += 1
                connects.append(model)
                session = FirstSession() if self.count == 1 else SecondSession()

                class Cm:
                    async def __aenter__(self_inner):
                        return session

                    async def __aexit__(self_inner, *exc):
                        return False

                return Cm()

        class FakeClient:
            aio = type("Aio", (), {"live": FakeLive()})()

        async def fake_tool_responses(call, session_key, character, channel=None,
                                      on_tool=None, on_file=None, images=None):
            return [SimpleNamespace(name="read_history",
                                    response={"messages": "[test] Alice: สวัสดี"})]

        with patch.object(assistant.gemini, "live_client", new=lambda *a, **k: FakeClient()), \
             patch.object(assistant, "_tool_responses", new=fake_tool_responses), \
             patch.object(assistant, "INPUT_CHECK_SECONDS", 0.01), \
             patch.object(assistant, "QUIET_SECONDS", 0.3), \
             patch.object(assistant, "assistant_token_budget") as budget, \
             patch.object(assistant.store, "record_usage", new=lambda *a, **k: None):
            budget.reserve = AsyncMock(return_value=object())
            budget.settle = AsyncMock()
            reply = await asyncio.wait_for(
                assistant.respond("ข้อความแรกวันนี้คืออะไร", "group:1", writer()), 3.0)
        self.assertEqual(reply, "ข้อความแรกคือสวัสดีค่ะ")
        self.assertEqual(len(connects), 2)
        self.assertIn("ผลลัพธ์จากเครื่องมือที่เรียกไปแล้ว", questions[1])
        self.assertIn("Alice: สวัสดี", questions[1])
        self.assertIn("JSON", questions[1])


class ToolImageFollowupTests(unittest.IsolatedAsyncioTestCase):
    """An image a tool fetched from Discord rides into the follow-up turn."""

    async def test_an_image_from_a_tool_is_sent_into_the_followup_turn(self):
        second_parts: list = []

        def message(text=None):
            content = SimpleNamespace(
                output_transcription=SimpleNamespace(text=text) if text is not None else None,
                generation_complete=text is not None,
                turn_complete=text is not None,
            )
            return SimpleNamespace(server_content=content)

        class FirstSession:
            async def send_client_content(self, turns, turn_complete=True):
                pass

            def receive(self):
                async def stream():
                    call = SimpleNamespace(function_calls=[SimpleNamespace(
                        id="c1", name="read_attachment", args={"message_id": "1"})])
                    yield SimpleNamespace(tool_call=call)
                    yield message()
                return stream()

            async def send_tool_response(self, function_responses):
                self.responses = function_responses

        class SecondSession:
            async def send_client_content(self, turns, turn_complete=True):
                second_parts.extend(turns.parts)

            def receive(self):
                async def stream():
                    yield message("เห็นรูปแล้วค่ะ")
                return stream()

        class FakeLive:
            def __init__(self):
                self.count = 0

            def connect(self, model=None, config=None):
                self.count += 1
                session = FirstSession() if self.count == 1 else SecondSession()

                class Cm:
                    async def __aenter__(self_inner):
                        return session

                    async def __aexit__(self_inner, *exc):
                        return False

                return Cm()

        class FakeClient:
            aio = type("Aio", (), {"live": FakeLive()})()

        result = {"attachments": "shot.jpg [image]",
                  "_parts": [{"type": "image", "data": "aGk=", "mime_type": "image/png"}]}
        with patch.object(assistant.gemini, "live_client", new=lambda *a, **k: FakeClient()), \
             patch.object(assistant, "run_tool", new=AsyncMock(return_value=result)), \
             patch.object(assistant, "INPUT_CHECK_SECONDS", 0.01), \
             patch.object(assistant, "QUIET_SECONDS", 0.3), \
             patch.object(assistant, "assistant_token_budget") as budget, \
             patch.object(assistant.store, "record_usage", new=lambda *a, **k: None):
            budget.reserve = AsyncMock(return_value=object())
            budget.settle = AsyncMock()
            reply = await asyncio.wait_for(
                assistant.respond("ดูรูปในข้อความเก่าให้หน่อย", "group:1", writer()), 3.0)
        self.assertEqual(reply, "เห็นรูปแล้วค่ะ")
        self.assertEqual(len(second_parts), 2)
        self.assertIsNotNone(getattr(second_parts[1], "inline_data", None))
