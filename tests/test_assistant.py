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
        # the cap answers with a status instead of leaving the room silent
        self.assertIn("ครบ", reply)
        self.assertEqual(session.sent, 3)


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
