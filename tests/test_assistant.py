import asyncio
import getpass
import os
import tempfile
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira import assistant
from aira.characters import load_characters
from aira.store import Store, utc_now


def writer():
    return next(item for item in load_characters() if item.id == "origami")









class OpeningToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_room_opens_only_when_the_model_has_a_reason(self):
        from aira import gemini
        with patch.object(gemini, "decide_speakers",
                          new=AsyncMock(return_value={"isla": 0.1, "origami": 0.05})):
            self.assertEqual(await gemini.decide_opening("เงียบแล้ว", {"isla": "Isla",
                                                                     "origami": "Chan"}), "")
        with patch.object(gemini, "decide_speakers",
                          new=AsyncMock(return_value={"isla": 0.9, "origami": 0.1})):
            self.assertEqual(await gemini.decide_opening("เงียบแล้ว", {"isla": "Isla",
                                                                     "origami": "Chan"}), "isla")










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
            patch.object(assistant.config, "workspace_root", self.workspace),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    def test_the_tool_list_exposes_workspace_discovery_and_task_tracking_without_a_shell(self):
        names = [item.name for item in assistant.declarations()]
        self.assertEqual(names, ["read_file", "list_files", "write_file", "edit_file", "unpack", "pack",
                                 "web_search", "curl", "use_workspace", "update_task"])

    def test_there_is_no_shell_anywhere(self):
        self.assertFalse(hasattr(assistant, "_bash"))
        self.assertFalse(hasattr(assistant, "BASH_USER"))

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
        (self.workspace / "lines.py").write_text("one\\ntwo\\nthree\\nfour\\n", "utf-8")
        result = await assistant.run_tool(
            "read_file", {"path": "lines.py", "start_line": 2, "end_line": 3}, "group:1", writer())
        self.assertEqual(result["content"], "two\\nthree\\n")
        self.assertEqual((result["start_line"], result["end_line"], result["total_lines"]), (2, 3, 4))

    async def test_list_files_discovers_project_files_but_skips_runtime_and_hidden_data(self):
        (self.workspace / "src").mkdir()
        (self.workspace / "src/main.py").write_text("pass\\n", "utf-8")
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

    async def test_update_task_is_limited_to_the_current_room_and_requires_evidence(self):
        self.store.add_task("task-a", "group:1", "เพิ่มเทสต์", "", utc_now())
        self.store.add_task("task-b", "group:2", "งานอีกห้อง", "", utc_now())
        missing = await assistant.run_tool(
            "update_task", {"task_id": "task-a", "status": "completed", "evidence": ""},
            "group:1", writer())
        wrong_room = await assistant.run_tool(
            "update_task", {"task_id": "task-b", "status": "completed", "evidence": "ตรวจแล้ว"},
            "group:1", writer())
        completed = await assistant.run_tool(
            "update_task", {"task_id": "task-a", "status": "completed",
                            "evidence": "ตรวจไฟล์และยืนยันผลเทสต์ผ่าน"},
            "group:1", writer())
        self.assertIn("error", missing)
        self.assertIn("error", wrong_room)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(self.store.get_task("task-a")["evidence"], "ตรวจไฟล์และยืนยันผลเทสต์ผ่าน")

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

    async def test_use_workspace_reports_the_one_place(self):
        result = await assistant.run_tool("use_workspace", {}, "group:1", writer())
        self.assertEqual(result["workspace"], str(self.workspace.resolve()))


