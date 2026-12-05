import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira import gemini
from aira.token_budget import SlidingWindowTokenBudget


class FakeLiveSession:
    def __init__(self, messages):
        self.messages = messages
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def send_client_content(self, **kwargs):
        self.sent.append(kwargs)

    async def receive(self):
        for message in self.messages:
            yield message


class FakeLive:
    def __init__(self, messages):
        self.messages = messages
        self.calls = []
        self.sessions = []

    def connect(self, **kwargs):
        self.calls.append(kwargs)
        session = FakeLiveSession(self.messages)
        self.sessions.append(session)
        return session


class GeminiRequestTests(unittest.TestCase):
    def test_live_request_uses_audio_transcription_and_preserves_memory_context_and_json_schema(self):
        server_content = SimpleNamespace(
            model_turn=SimpleNamespace(parts=[SimpleNamespace(text=None)]),
            output_transcription=SimpleNamespace(text='{"Isla":"Hello"}'),
            turn_complete=True,
        )
        live = FakeLive([SimpleNamespace(server_content=server_content)])
        fake_client = SimpleNamespace(aio=SimpleNamespace(live=live))
        schema = {"type": "object", "properties": {"Isla": {"type": "string"}}}
        with (
            patch.object(gemini, "_live_client", return_value=fake_client),
            patch.object(gemini, "_model_input_limit", return_value=131072),
            patch.object(gemini, "live_token_budget", SlidingWindowTokenBudget(limit=1_000_000)),
        ):
            output = asyncio.run(gemini.generate_text(
                "gemini1", "hello\nความทรงจำที่ค้นพบ: Alice likes tea", "system", schema=schema,
            ))
        self.assertEqual(output, '{"Isla":"Hello"}')
        request = live.calls[0]
        self.assertEqual(request["model"], "gemini-3.8-live-extended-thinking")
        self.assertEqual(request["config"].response_modalities, ["AUDIO"])
        self.assertIsInstance(request["config"].output_audio_transcription, gemini.types.AudioTranscriptionConfig)
        self.assertTrue(request["config"].system_instruction.startswith("system"))
        self.assertIsNone(request["config"].generation_config)
        compression = request["config"].context_window_compression
        # The whole room is sent, so compression only steps in at the model window.
        self.assertGreaterEqual(compression.trigger_tokens, 100_000)
        self.assertEqual(compression.sliding_window.target_tokens,
                         int(compression.trigger_tokens * 0.9))
        self.assertIsNone(request["config"].session_resumption)
        self.assertIn('"type":"object"', request["config"].system_instruction)
        self.assertIn("JSON", request["config"].system_instruction)
        sent = live.sessions[0].sent[0]["turns"]
        self.assertIn("hello", sent.parts[0].text)
        self.assertIn("Alice likes tea", sent.parts[0].text)


    def test_generate_json_retries_a_truncated_transcription(self):
        schema = {"type": "object", "properties": {"Isla": {"type": "string"}}}

        class SequentialLive:
            def __init__(self, sessions):
                self.sessions = sessions
                self.calls = []

            def connect(self, **kwargs):
                self.calls.append(kwargs)
                return FakeLiveSession(self.sessions[len(self.calls) - 1])

        def message(text):
            return SimpleNamespace(server_content=SimpleNamespace(
                model_turn=SimpleNamespace(parts=[SimpleNamespace(text=None)]),
                output_transcription=SimpleNamespace(text=text),
                turn_complete=True,
            ))

        live = SequentialLive([[message('{"Isla": "Hel')], [message('{"Isla": "Hello"}')]])
        fake_client = SimpleNamespace(aio=SimpleNamespace(live=live))
        with (
            patch.object(gemini, "_live_client", return_value=fake_client),
            patch.object(gemini, "_model_input_limit", return_value=131072),
            patch.object(gemini, "live_token_budget", SlidingWindowTokenBudget(limit=1_000_000)),
        ):
            parsed = asyncio.run(gemini.generate_json("gemini1", "hello", "system", schema=schema))
        self.assertEqual(parsed, {"Isla": "Hello"})
        self.assertEqual(len(live.calls), 2)

    def test_generate_json_skips_the_retry_when_a_newer_message_is_waiting(self):
        schema = {"type": "object", "properties": {"Isla": {"type": "string"}}}
        server_content = SimpleNamespace(
            model_turn=SimpleNamespace(parts=[SimpleNamespace(text=None)]),
            output_transcription=SimpleNamespace(text='{"Isla": "Hel'),
            turn_complete=True,
        )
        live = FakeLive([SimpleNamespace(server_content=server_content)])
        fake_client = SimpleNamespace(aio=SimpleNamespace(live=live))
        with (
            patch.object(gemini, "_live_client", return_value=fake_client),
            patch.object(gemini, "_model_input_limit", return_value=131072),
            patch.object(gemini, "live_token_budget", SlidingWindowTokenBudget(limit=1_000_000)),
        ):
            parsed = asyncio.run(gemini.generate_json(
                "gemini1", "hello", "system", schema=schema, retry_guard=lambda: True))
        self.assertIsNone(parsed)
        # The queued message owns the next turn, so the stale attempt is not repeated.
        self.assertEqual(len(live.calls), 1)

    def test_decide_speakers_asks_the_decision_model_once_per_character(self):
        captured = {}

        class FakeDecisions:
            async def create(self, model, input, questions):
                captured.update(model=model, shared=input, questions=questions)
                return SimpleNamespace(
                    answers={"rem": SimpleNamespace(noul=0.91),
                             "isla": SimpleNamespace(noul=0.07)},
                    usage=SimpleNamespace(total_tokens=120),
                )

        fake_client = SimpleNamespace(aio=SimpleNamespace(decisions=FakeDecisions()))
        with (
            patch.object(gemini, "_live_client", return_value=fake_client),
            patch.object(gemini.config, "decision_model", "gemini-decision-1"),
        ):
            scores = asyncio.run(gemini.decide_speakers("shared context",
                                                        {"rem": "ควรตอบไหม", "isla": "ควรตอบไหม"}))
        self.assertEqual(scores, {"rem": 0.91, "isla": 0.07})
        self.assertEqual(captured["model"], "models/gemini-decision-1")
        self.assertEqual(captured["questions"]["rem"], {"type": "noul", "instructions": "ควรตอบไหม"})
        self.assertEqual(captured["shared"], "shared context")

    def test_embedding_2_uses_query_and_document_instruction_prefixes(self):
        captured = []
        class Models:
            async def embed_content(self, **kwargs):
                captured.append(kwargs)
                return SimpleNamespace(embeddings=[SimpleNamespace(values=[0.1, 0.2])])
        fake = SimpleNamespace(aio=SimpleNamespace(models=Models()))
        with patch.object(gemini, "_client", return_value=fake), \
             patch.object(gemini, "_keys", return_value=["key"]), \
             patch.object(gemini.config, "embedding_dimension", 2):
            query = asyncio.run(gemini.embed("ใครชอบชา", "query"))
            document = asyncio.run(gemini.embed("Alice ชอบชา", "document"))
        self.assertEqual(query, [0.1, 0.2])
        self.assertEqual(document, [0.1, 0.2])
        self.assertEqual(captured[0]["contents"], "task: search result | query: ใครชอบชา")
        self.assertEqual(captured[1]["contents"], "title: none | text: Alice ชอบชา")
        self.assertEqual(captured[0]["config"].output_dimensionality, 2)

    def test_default_text_models_use_gemini_38_live_for_both_stages(self):
        import tempfile
        from pathlib import Path
        import aira.config as config_module
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                cfg = config_module.Config()
                self.assertEqual(cfg.gemini1_model, "gemini-3.8-live-extended-thinking")
                self.assertEqual(cfg.gemini2_model, "gemini-3.8-live")

    def test_legacy_default_models_are_upgraded_but_custom_models_are_preserved(self):
        import json
        import tempfile
        from pathlib import Path
        import aira.config as config_module
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            settings_path.write_text(json.dumps({
                "gemini1Model": "gemini-3.8-flash",
                "gemini2Model": "gemini-3.8-flash",
            }), encoding="utf-8")
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                cfg = config_module.Config()
                self.assertEqual(cfg.gemini1_model, "gemini-3.8-live-extended-thinking")
                self.assertEqual(cfg.gemini2_model, "gemini-3.8-live")
            settings_path.write_text(json.dumps({
                "gemini1Model": "custom-model-a", "gemini2Model": "custom-model-b",
            }), encoding="utf-8")
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                cfg = config_module.Config()
                self.assertEqual(cfg.gemini1_model, "custom-model-a")
                self.assertEqual(cfg.gemini2_model, "custom-model-b")

    def test_settings_are_parsed_once_until_the_file_changes(self):
        import aira.config as config_module

        class FakeSettingsPath:
            def __init__(self, text):
                self.text, self.reads, self.version = text, 0, 1

            def stat(self):
                return SimpleNamespace(st_mtime_ns=self.version, st_size=len(self.text))

            def read_text(self, encoding=None):
                self.reads += 1
                return self.text

            def __str__(self):
                return "settings.json"

        path = FakeSettingsPath('{"timezone": "Asia/Bangkok"}')
        with (
            patch.object(config_module, "SETTINGS_PATH", path),
            patch.object(config_module, "_settings_cache", None),
            patch.object(config_module, "_settings_seen", None),
        ):
            self.assertEqual(config_module._setting("timezone", "UTC"), "Asia/Bangkok")
            self.assertEqual(config_module._setting("timezone", "UTC"), "Asia/Bangkok")
            self.assertEqual(path.reads, 1)
            path.text, path.version = '{"timezone": "Europe/London"}', 2
            self.assertEqual(config_module._setting("timezone", "UTC"), "Europe/London")
            self.assertEqual(path.reads, 2)

    def test_both_default_stages_use_gemini_38_live(self):
        with patch.object(gemini.config, "gemini1_model", "gemini-3.8-live"):
            self.assertEqual(gemini.config.gemini1_model, "gemini-3.8-live")
        with patch.object(gemini.config, "gemini2_model", "gemini-3.8-live"):
            self.assertEqual(gemini.config.gemini2_model, "gemini-3.8-live")


    def test_key_pool_is_stage_specific(self):
        with patch.object(gemini.config, "gemini_keys", ["shared"]):
            with patch.object(gemini.config, "gemini1_keys", ["one", "two"]):
                with patch.object(gemini.config, "gemini2_keys", []):
                    self.assertEqual(gemini._keys("gemini1"), ["one", "two"])
                    self.assertEqual(gemini._keys("gemini2"), ["shared"])

class DecisionLedgerTests(unittest.TestCase):
    def test_a_decision_is_billed_to_the_decision_ledger_not_the_room(self):
        answer = SimpleNamespace(noul=0.9)
        response = SimpleNamespace(answers={"rem": answer},
                                   usage=SimpleNamespace(total_tokens=700))
        decisions = SimpleNamespace(create=AsyncMock(return_value=response))
        client = SimpleNamespace(aio=SimpleNamespace(decisions=decisions))
        budget = SlidingWindowTokenBudget(limit=10_000, window_seconds=60, safety_ratio=1.0)
        room = SlidingWindowTokenBudget(limit=10_000, window_seconds=60, safety_ratio=1.0)
        with patch.object(gemini, "_live_client", return_value=client), \
             patch.object(gemini, "decision_token_budget", budget), \
             patch.object(gemini, "live_token_budget", room):
            scores = asyncio.run(gemini.decide_speakers("ห้อง", {"rem": "ตอบไหม"}))
        self.assertEqual(scores, {"rem": 0.9})
        self.assertEqual(room.available_tokens(), 10_000)
        self.assertLess(budget.available_tokens(), 10_000)

    def test_a_failed_decision_releases_its_reserved_quota(self):
        class FailingDecisions:
            async def create(self, **kwargs):
                raise RuntimeError("API went away")

        client = SimpleNamespace(aio=SimpleNamespace(decisions=FailingDecisions()))
        budget = SlidingWindowTokenBudget(limit=10_000, safety_ratio=1.0)
        with patch.object(gemini, "_live_client", return_value=client), \
             patch.object(gemini, "decision_token_budget", budget):
            with self.assertRaises(RuntimeError):
                asyncio.run(gemini.decide_speaker("ห้อง", {"rem": "ตอบไหม"}))
        self.assertEqual(budget.available_tokens(), 10_000)
        self.assertEqual(len(budget._events), 0)


if __name__ == "__main__":
    unittest.main()
