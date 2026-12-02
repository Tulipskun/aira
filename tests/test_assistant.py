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
    return next(item for item in load_characters() if item.id == "gemini-chan")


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

    async def test_bash_runs_in_the_project_and_returns_output(self):
        result = await assistant.run_tool("bash", {"command": "cat sample.txt"}, "group:1", writer())
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("hello project", result["output"])

    async def test_bash_output_never_carries_a_secret(self):
        with patch.object(assistant, "config") as fake:
            fake.discord_token = "SECRET-TOKEN-1234"
            fake.owner_id = "999"
            fake.gemini1_keys = []
            fake.gemini2_keys = []
            fake.embedding_keys = []
            redacted = assistant._redact("token SECRET-TOKEN-1234 here")
        self.assertNotIn("SECRET-TOKEN-1234", redacted)

class ShellGuardTests(unittest.IsolatedAsyncioTestCase):
    """The shell may not read secrets or reach the network."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "shell.db")
        self.patches = [
            patch.object(assistant, "store", self.store),
            patch.object(assistant, "ROOT", Path(self.temp.name)),
        ]
        for item in self.patches:
            item.start()
        (Path(self.temp.name) / "sample.txt").write_text("hello", "utf-8")

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_the_secret_directory_cannot_be_read(self):
        result = await assistant.run_tool("bash", {"command": "cat .aira/settings.json"},
                                          "group:1", writer())
        self.assertIn("error", result)

    async def test_a_command_cannot_dump_the_environment(self):
        for command in ("env", "printenv", "cat /proc/self/environ"):
            result = await assistant.run_tool("bash", {"command": command}, "group:1", writer())
            self.assertIn("error", result, command)

    async def test_the_shell_may_reach_the_network(self):
        for command in ("pip install --help", "git status", "command -v curl"):
            self.assertEqual(assistant._bash_refusal(command), "", command)

    async def test_the_shell_does_not_inherit_the_process_secrets(self):
        with patch.dict(assistant.os.environ, {"AIRA_GEMINI_KEYS": "SECRET-VALUE-123"}):
            result = await assistant.run_tool(
                "bash", {"command": "sh -c 'echo key=[$AIRA_GEMINI_KEYS]'"}, "group:1", writer())
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("key=[]", result["output"])
        self.assertNotIn("SECRET-VALUE-123", result["output"])

    async def test_a_normal_command_still_runs(self):
        result = await assistant.run_tool("bash", {"command": "cat sample.txt"}, "group:1", writer())
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("hello", result["output"])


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
                          new=AsyncMock(return_value={"isla": 0.1, "gemini-chan": 0.05})):
            self.assertEqual(await gemini.decide_opening("เงียบแล้ว", {"isla": "Isla",
                                                                     "gemini-chan": "Chan"}), "")
        with patch.object(gemini, "decide_speakers",
                          new=AsyncMock(return_value={"isla": 0.9, "gemini-chan": 0.1})):
            self.assertEqual(await gemini.decide_opening("เงียบแล้ว", {"isla": "Isla",
                                                                     "gemini-chan": "Chan"}), "isla")


class ShellEnvironmentTests(unittest.IsolatedAsyncioTestCase):
    """The shell is the bot's own shell, not a stranger's."""

    async def test_the_project_interpreter_comes_first_on_the_path(self):
        result = await assistant._bash("command -v python")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("python", result["output"])

    async def test_a_tool_written_home_file_is_kept(self):
        with patch.object(assistant, "BASH_USER", ""):
            result = await assistant._bash('echo "$HOME"')
        self.assertEqual(result["output"].strip(), str(Path.home()))

    async def test_the_running_environment_is_visible_to_the_shell(self):
        result = await assistant._bash('echo "$VIRTUAL_ENV"')
        self.assertEqual(result["output"].strip(), str(Path(sys.executable).parent.parent))


class ShellBackgroundTests(unittest.IsolatedAsyncioTestCase):
    """A long job is started in the background and read back from its log."""

    async def test_a_log_file_can_be_read_back(self):
        with tempfile.TemporaryDirectory() as directory:
            log_file = Path(directory) / "run.log"
            log_file.write_text("tunnel ready https://example.trycloudflare.com", "utf-8")
            with patch.object(assistant, "ROOT", Path(directory)):
                result = assistant._read_file("run.log")
        self.assertIn("trycloudflare", result["content"])

    async def test_a_detached_job_outlives_the_command_that_started_it(self):
        await assistant._bash("setsid sleep 30 >/dev/null 2>&1 & echo ok")
        await asyncio.sleep(0.5)
        found = await assistant._bash("pgrep -f 'sleep 30' | head -1")
        self.assertTrue(found["output"].strip(), "the detached process did not survive")
        await assistant._bash("pkill -f 'sleep 30'")


class ShellSignalTests(unittest.IsolatedAsyncioTestCase):
    """A command that dies from a signal must not look like an empty success."""

    async def test_the_signal_is_named_in_the_result(self):
        result = await assistant._bash("kill -TERM $$")
        self.assertEqual(result["killed_by"], "SIGTERM")
        self.assertIn("SIGTERM", result["output"])


class ShellAccountTests(unittest.IsolatedAsyncioTestCase):
    """The shell runs as the account it was told to, never as the bot's own by accident."""

    async def test_a_missing_account_is_refused(self):
        with patch.object(assistant, "BASH_USER", "no-such-account-here"):
            result = await assistant._bash("echo hi")
        self.assertIn("error", result)
        self.assertIn("no-such-account-here", result["error"])

    async def test_the_shell_reports_the_account_it_runs_as(self):
        # The number, not the name: a container can run a uid that has no passwd entry.
        with patch.object(assistant, "BASH_USER", ""):
            result = await assistant._bash("id -u")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["output"].strip(), str(os.getuid()))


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

    async def test_tools_mode_offers_no_shell(self):
        from aira.config import config
        with patch.object(config, "answer_mode", "tools"):
            names = [item.name for item in assistant.declarations()]
        self.assertNotIn("bash", names)
        self.assertIn("unpack", names)
        self.assertIn("pack", names)
        self.assertIn("send_file", names)

    async def test_the_shell_is_refused_in_tools_mode(self):
        from aira.config import config
        with patch.object(config, "answer_mode", "tools"):
            result = await assistant.run_tool("bash", {"command": "ls"}, "group:1", writer())
        self.assertIn("error", result)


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
