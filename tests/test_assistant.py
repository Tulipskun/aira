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


class AssistantToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "tools.db")
        self.patches = [
            patch.object(assistant, "store", self.store),
            patch.object(assistant, "ROOT", Path(self.temp.name)),
        ]
        for item in self.patches:
            item.start()
        (Path(self.temp.name) / "sample.txt").write_text("hello project", "utf-8")

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()





class WriteFileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "write.db")
        self.patches = [
            patch.object(assistant, "store", self.store),
            patch.object(assistant, "ROOT", Path(self.temp.name)),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_a_file_can_be_created_with_its_folders(self):
        result = await assistant.run_tool(
            "write_file", {"path": "game/index.html", "content": "<h1>hi</h1>\n"}, "group:1",
            writer())
        self.assertEqual(result["bytes"], len("<h1>hi</h1>\n"))
        self.assertEqual((Path(self.temp.name) / "game/index.html").read_text(), "<h1>hi</h1>\n")

    async def test_the_secrets_directory_cannot_be_written(self):
        result = await assistant.run_tool(
            "write_file", {"path": ".aira/settings.json", "content": "{}"}, "group:1", writer())
        self.assertIn("error", result)
        self.assertFalse((Path(self.temp.name) / ".aira/settings.json").exists())

    async def test_a_path_outside_the_project_is_refused(self):
        result = await assistant.run_tool(
            "write_file", {"path": "../../etc/x", "content": "x"}, "group:1", writer())
        self.assertIn("error", result)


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


class SendFileTests(unittest.IsolatedAsyncioTestCase):
    """A finished file travels with the answer instead of being described."""

    async def test_a_project_file_is_collected_for_the_reply(self):
        box: list = []
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "fixed.py"
            target.write_text("print('ok')\n", "utf-8")
            with patch.object(assistant, "ROOT", Path(directory)):
                assistant.set_outbox(box)
                result = assistant._send_file("fixed.py")
                assistant.set_outbox(None)
        self.assertEqual(result["sent"], "fixed.py")
        self.assertEqual([path.name for path in box], ["fixed.py"])

    async def test_a_missing_file_is_refused(self):
        with patch.object(assistant, "ROOT", Path("/tmp")):
            assistant.set_outbox([])
            result = assistant._send_file("no-such-file.py")
            assistant.set_outbox(None)
        self.assertIn("error", result)

    async def test_outside_the_turn_there_is_nowhere_to_put_it(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "a.py"
            target.write_text("", "utf-8")
            with patch.object(assistant, "ROOT", Path(directory)):
                assistant.set_outbox(None)
                result = assistant._send_file("a.py")
        self.assertIn("error", result)


class PackageToolTests(unittest.IsolatedAsyncioTestCase):
    """The model works on a package through tools only: no shell, no execution."""

    async def test_a_package_is_unpacked_into_its_own_work_folder(self):
        import zipfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".aira").mkdir()
            package = root / "app.apk"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("AndroidManifest.xml", "<manifest/>")
                archive.writestr("classes.dex", b"\x00\x01\x02")
            with patch.object(assistant, "ROOT", root):
                assistant.set_workspace(None)
                result = assistant._unpack("app.apk", "app")
                self.assertEqual(result["count"], 2)
                self.assertTrue((root / ".aira/work/app/AndroidManifest.xml").is_file())
                readback = assistant._read_file(".aira/work/app/AndroidManifest.xml")
                self.assertIn("manifest", readback["content"])

    async def test_a_work_folder_is_packed_back_into_one_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / ".aira/work/app"
            folder.mkdir(parents=True)
            (folder / "a.txt").write_text("hi", "utf-8")
            with patch.object(assistant, "ROOT", root):
                assistant.set_workspace(None)
                result = assistant._pack(".aira/work/app", "app.apk")
                self.assertTrue((root / result["file"]).is_file())
                self.assertEqual(result["files"], 1)




class BoundaryTests(unittest.IsolatedAsyncioTestCase):
    """Nothing outside the allowed folders can be read, written or unpacked into."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / ".aira/work").mkdir(parents=True)
        (self.root / "ok.txt").write_text("fine", "utf-8")
        self.patch = patch.object(assistant, "ROOT", self.root)
        self.patch.start()
        assistant.set_workspace(None)

    async def asyncTearDown(self):
        self.patch.stop()
        assistant.set_workspace(None)
        self.temp.cleanup()

    def test_paths_outside_the_allowed_folders_are_refused(self):
        for path in ("../../etc/passwd", "../outside.txt", ".aira/aira.db",
                     ".aira/settings.json", ".aira", "..", ".git/config"):
            self.assertIsNone(assistant._safe_path(path), path)

    def test_only_work_outbox_and_inbox_under_aira_are_reachable(self):
        self.assertIsNotNone(assistant._safe_path(".aira/work/x/y.txt"))
        self.assertIsNotNone(assistant._safe_path(".aira/outbox/a.zip"))
        self.assertIsNotNone(assistant._safe_path(".aira/inbox/a.zip"))
        self.assertIsNone(assistant._safe_path(".aira/services/a.log"))

    def test_a_zip_member_cannot_escape_the_work_folder(self):
        import zipfile
        package = self.root / "evil.zip"
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("../escaped.txt", "nope")
            archive.writestr("/etc/cron.d/escaped", "nope")
            archive.writestr("good.txt", "yes")
        result = assistant._unpack("evil.zip", "evil")
        # ".." is dropped entirely; an absolute member is kept, but inside the work folder.
        self.assertEqual(result["count"], 2)
        self.assertTrue((self.root / ".aira/work/evil/good.txt").is_file())
        self.assertTrue((self.root / ".aira/work/evil/etc/cron.d/escaped").is_file())
        self.assertFalse((self.root / "escaped.txt").exists())
        self.assertFalse(Path("/etc/cron.d/escaped").exists())

    def test_a_tar_symlink_is_not_written(self):
        import tarfile
        package = self.root / "evil.tar.gz"
        target = self.root / "secret.txt"
        target.write_text("secret", "utf-8")
        with tarfile.open(package, "w:gz") as archive:
            link = tarfile.TarInfo("link.txt")
            link.type = tarfile.SYMTYPE
            link.linkname = str(target)
            archive.addfile(link)
            inside = tarfile.TarInfo("ok.txt")
            inside.size = 2
            import io
            archive.addfile(inside, io.BytesIO(b"hi"))
        result = assistant._unpack("evil.tar.gz", "tarball")
        self.assertEqual(result["count"], 1)
        self.assertFalse((self.root / ".aira/work/tarball/link.txt").exists())

    def test_an_unsupported_archive_type_is_named(self):
        package = self.root / "thing.rar"
        package.write_bytes(b"Rar!\x1a\x07\x00")
        result = assistant._unpack("thing.rar", "rar")
        self.assertIn("error", result)
        self.assertIn(".rar", result["error"])

    def test_the_work_folders_are_the_only_writable_place_under_aira(self):
        result = assistant._write_file(".aira/services/hack.log", "x")
        self.assertIn("error", result)
        written = assistant._write_file(".aira/work/note.txt", "ok")
        self.assertEqual(written["path"], ".aira/work/note.txt")
