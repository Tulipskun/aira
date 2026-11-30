import asyncio
import tempfile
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

    async def test_a_note_can_be_remembered_and_found_again(self):
        with patch("aira.memory.embed", new=AsyncMock(return_value=[0.1, 0.9])), \
             patch.object(assistant, "_remember", wraps=assistant._remember):
            stored = await assistant.run_tool(
                "remember", {"note": "ห้องนี้ใช้ extended-thinking"}, "group:1", writer())
        self.assertIn("remembered", stored)
        self.assertTrue(self.store.db.execute("SELECT 1 FROM semantic_memories LIMIT 1").fetchone())

    async def test_only_image_files_can_be_opened(self):
        self.assertIsNone(assistant._image_path("sample.txt"))
        self.assertIsNone(assistant._image_path("../../etc/passwd"))
        (Path(self.temp.name) / "picture.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        self.assertIsNotNone(assistant._image_path("picture.png"))


class AssistantHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "assistant.db")
        self.patches = [
            patch.object(assistant, "store", self.store),
            patch.object(assistant, "load_characters", return_value=[
                SimpleNamespace(id="isla", name="Isla"),
                SimpleNamespace(id="gemini-chan", name="Gemini-chan"),
            ]),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    def make_channel(self, messages, calls):
        class FakeChannel:
            id = 424242
            guild = SimpleNamespace(me=SimpleNamespace(id=999))

            def history(self, **kwargs):
                calls.append(kwargs)

                async def generator():
                    for message in messages:
                        yield message

                return generator()

        return FakeChannel()

    def make_message(self, message_id, text, author_id="1", name="Yuuta"):
        return SimpleNamespace(
            id=int(message_id),
            clean_content=text,
            created_at=__import__("datetime").datetime.fromisoformat(
                utc_now().replace("Z", "+00:00")),
            author=SimpleNamespace(id=int(author_id), display_name=name),
        )

    async def test_history_is_read_from_discord_and_kept_once(self):
        session = "group:other"
        self.store.save_message("user", "ข้อความเก่าในฐาน", utc_now(), session, "1", "Yuuta",
                                None, None, None, discord_message_id="1")
        calls = []
        channel = self.make_channel([
            self.make_message("2", "ข้อความใหม่จาก Discord"),
            self.make_message("3", "ตอบกลับจากตัวละคร", author_id="555", name="Rem"),
            self.make_message("4", "ข้อความของบอทเอง", author_id="999", name="Aira"),
        ], calls)

        result = await assistant.run_tool("recent_messages", {"limit": 10}, session, writer(), channel)

        self.assertEqual(len(calls), 1)
        self.assertIn("after", calls[0], "only what storage is missing should be fetched")
        self.assertIn("ข้อความใหม่จาก Discord", " ".join(result["messages"]))
        self.assertTrue(self.store.has_message(session, "3"),
                        "a character line from a webhook is kept as context")
        self.assertFalse(self.store.has_message(session, "4"),
                         "the bot's own line is not stored again")

        await assistant.run_tool("recent_messages", {"limit": 10}, session, writer(), channel)
        self.assertEqual(self.store.get_history(20, session)[-1]["text"], "ตอบกลับจากตัวละคร")
        self.assertEqual(len(calls), 2, "the second read asks Discord again, storage is unchanged")

    async def test_without_a_channel_she_reads_only_storage(self):
        session = "group:stored"
        self.store.save_message("user", "อยู่ในฐานแล้ว", utc_now(), session, "1", "Yuuta")
        result = await assistant.run_tool("recent_messages", {"limit": 5}, session, writer())
        self.assertEqual(result["messages"], ["Yuuta: อยู่ในฐานแล้ว"])

    async def test_a_channel_that_cannot_be_read_falls_back_to_storage(self):
        session = "group:denied"
        self.store.save_message("user", "ข้อความในฐาน", utc_now(), session, "1", "Yuuta")

        class Forbidden(Exception):
            pass

        class FakeChannel:
            id = 1
            guild = SimpleNamespace(me=SimpleNamespace(id=999))

            def history(self, **kwargs):
                raise Forbidden("missing permission")

        result = await assistant.run_tool("recent_messages", {"limit": 5}, session, writer(), FakeChannel())
        self.assertEqual(result["messages"], ["Yuuta: ข้อความในฐาน"])


if __name__ == "__main__":
    unittest.main()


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


class TurnDeadlineTests(unittest.IsolatedAsyncioTestCase):
    """A stuck socket answers with what it has instead of holding the room."""

    async def test_a_wedged_session_returns_instead_of_hanging(self):
        from aira.token_budget import SlidingWindowTokenBudget

        class HangingSession:
            async def send_client_content(self, **_kwargs):
                return None

            async def receive(self):
                await asyncio.sleep(3600)
                yield  # pragma: no cover

        class HangingLive:
            def connect(self, **_kwargs):
                outer = self

                class Ctx:
                    async def __aenter__(self_inner):
                        return HangingSession()

                    async def __aexit__(self_inner, *_exc):
                        return False

                return Ctx()

        fake_client = SimpleNamespace(aio=SimpleNamespace(live=HangingLive()))
        with patch.object(assistant.gemini, "live_client", return_value=fake_client), \
             patch.object(assistant, "SESSION_TIMEOUT_SECONDS", 0.05), \
             patch.object(assistant, "QUIET_SECONDS", 0.05), \
             patch.object(assistant, "SEND_TIMEOUT_SECONDS", 0.05), \
             patch.object(assistant, "assistant_token_budget",
                          SlidingWindowTokenBudget(limit=1_000_000)):
            reply = await asyncio.wait_for(assistant.respond("hi", "group:1", writer()), timeout=3)
        self.assertEqual(reply, "")


class ServiceToolTests(unittest.IsolatedAsyncioTestCase):
    """A long-running program can be started, read and stopped."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "services.db")
        self.patches = [
            patch.object(assistant, "store", self.store),
            patch.object(assistant, "ROOT", Path(self.temp.name)),
            patch.object(assistant, "SERVICE_DIR", Path(self.temp.name) / ".aira/services"),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_a_service_runs_behind_the_shell_limit_and_its_log_is_readable(self):
        started = await assistant.run_tool(
            "start_service", {"name": "demo", "command": "sh -c 'echo started-ok; sleep 5'"},
            "group:1", writer())
        self.assertTrue(started["alive"])
        self.assertIn("started-ok", started["tail"])
        log = assistant._read_service_log("demo")
        self.assertIn("started-ok", log["output"])
        self.assertTrue(log["running"])
        stopped = await assistant._stop_service("demo")
        self.assertTrue(stopped["stopped"])
        self.assertFalse(assistant._read_service_log("demo")["running"])

    async def test_the_same_service_is_not_started_twice(self):
        await assistant.run_tool(
            "start_service", {"name": "dup", "command": "sh -c 'sleep 5'"}, "group:1", writer())
        again = await assistant._start_service("dup", "sh -c 'sleep 5'")
        self.assertIn("error", again)
        await assistant._stop_service("dup")

    async def test_a_bad_name_or_a_secret_command_is_refused(self):
        self.assertIn("error", await assistant._start_service("../evil", "ls"))
        self.assertIn("error", await assistant._start_service("ok", "cat .aira/settings.json"))


class TaskToolTests(unittest.IsolatedAsyncioTestCase):
    """Work that outlives a restart."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "tasks.db")
        self.patch = patch.object(assistant, "store", self.store)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_a_task_is_kept_until_it_is_closed(self):
        added = await assistant.run_tool("task_add", {"task": "host the game on a tunnel"},
                                         "group:1", writer())
        listed = await assistant.run_tool("task_list", {}, "group:1", writer())
        self.assertEqual(listed["tasks"][0]["task"], "host the game on a tunnel")
        closed = await assistant.run_tool("task_done", {"task_id": added["task_id"]},
                                          "group:1", writer())
        self.assertTrue(closed["closed"])
        self.assertEqual(await assistant.run_tool("task_list", {}, "group:1", writer()), {"tasks": []})

    async def test_the_open_task_travels_with_the_next_request(self):
        from aira import pipeline
        self.store.add_task("t9", "group:1", "gemini-chan", "ยังไม่ได้เทสต์เกม", "2026-01-01")
        question = pipeline.build_question({"text": "ต่อเลย", "user": "Alice",
                                            "open_tasks": self.store.open_tasks("group:1")})
        self.assertIn("ยังไม่ได้เทสต์เกม", question)
        self.assertIn("[t9]", question)


class ServiceRestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_recorded_service_starts_again(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(assistant, "ROOT", root), \
                 patch.object(assistant, "SERVICE_DIR", root / ".aira/services"), \
                 patch.object(assistant, "store", Store(root / "s.db")):
                await assistant._start_service("web", "sh -c 'sleep 5'")
                await assistant._stop_service("web")
                # the command file is gone once stopped, so nothing comes back
                self.assertEqual(await assistant.restart_recorded_services(), [])


class ToolCapTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_turn_stops_after_the_call_cap(self):
        from types import SimpleNamespace as NS
        from aira.token_budget import SlidingWindowTokenBudget

        call = NS(function_calls=[NS(name="task_list", args={}, id="c1")])

        class Endless:
            def __init__(self):
                self.sent = 0

            async def send_client_content(self, **_kwargs):
                return None

            async def send_tool_response(self, **_kwargs):
                self.sent += 1

            async def receive(self):
                while True:
                    yield NS(tool_call=call)

        session = Endless()

        class Live:
            def connect(self, **_kwargs):
                class Ctx:
                    async def __aenter__(self_inner):
                        return session

                    async def __aexit__(self_inner, *_exc):
                        return False

                return Ctx()

        fake = SimpleNamespace(aio=SimpleNamespace(live=Live()))
        with patch.object(assistant.gemini, "live_client", return_value=fake), \
             patch.object(assistant, "MAX_TOOL_CALLS", 3), \
             patch.object(assistant, "QUIET_SECONDS", 0.05), \
             patch.object(assistant, "store", Store(Path(tempfile.mkdtemp()) / "c.db")), \
             patch.object(assistant, "assistant_token_budget",
                          SlidingWindowTokenBudget(limit=10_000_000)), \
             patch("aira.assistant._tool_responses",
                   new=AsyncMock(return_value=[])):
            reply = await asyncio.wait_for(assistant.respond("hi", "group:1", writer()), timeout=5)
        self.assertEqual(reply, "")
        self.assertEqual(session.sent, 3)
