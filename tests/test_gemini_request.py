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
            output_transcription=SimpleNamespace(text='{"Lily":"Hello"}'),
            turn_complete=True,
        )
        live = FakeLive([SimpleNamespace(server_content=server_content)])
        fake_client = SimpleNamespace(aio=SimpleNamespace(live=live))
        schema = {"type": "object", "properties": {"Lily": {"type": "string"}}}
        with (
            patch.object(gemini, "_live_client", return_value=fake_client),
            patch.object(gemini, "_model_input_limit", return_value=131072),
            patch.object(gemini, "live_token_budget", SlidingWindowTokenBudget(limit=1_000_000)),
        ):
            output = asyncio.run(gemini.generate_text(
                "gemini1", "hello\nความทรงจำที่ค้นพบ: Alice likes tea", "system", schema=schema,
            ))
        self.assertEqual(output, '{"Lily":"Hello"}')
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

    def test_default_text_model_uses_gemini_38_live(self):
        import tempfile
        from pathlib import Path
        import aira.config as config_module
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                cfg = config_module.Config()
                self.assertEqual(cfg.gemini1_model, "gemini-3.8-live-extended-thinking")

    def test_emotion_model_is_disabled_and_no_flash_model_is_used(self):
        import json
        import tempfile
        from pathlib import Path
        import aira.config as config_module
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                cfg = config_module.Config()
                self.assertEqual(cfg.emotion_model, "")
                self.assertNotIn("flash", cfg.gemini1_model.lower())
                self.assertNotIn("flash", cfg.assistant_model.lower())
                self.assertEqual(cfg.web_search_model, "gemini-2.5-flash-native-audio-latest")
                self.assertNotIn("lite", cfg.web_search_model.lower())
            settings_path.write_text(json.dumps({"emotionModel": "gemini-3.5-flash-lite"}),
                                     encoding="utf-8")
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                self.assertEqual(config_module.Config().emotion_model, "")
            settings_path.write_text(json.dumps({"emotionModel": "custom-model-a"}),
                                     encoding="utf-8")
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                self.assertEqual(config_module.Config().emotion_model, "custom-model-a")
            settings_path.write_text(json.dumps({"webSearchModel": "gemini-3.5-flash-lite"}),
                                     encoding="utf-8")
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                self.assertEqual(config_module.Config().web_search_model,
                                 "gemini-2.5-flash-native-audio-latest")
            settings_path.write_text(json.dumps({"webSearchModel": "gemini-3.8-flash"}),
                                     encoding="utf-8")
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                self.assertEqual(config_module.Config().web_search_model,
                                 "gemini-2.5-flash-native-audio-latest")

    def test_legacy_default_model_is_upgraded_but_custom_model_is_preserved(self):
        import json
        import tempfile
        from pathlib import Path
        import aira.config as config_module
        with tempfile.TemporaryDirectory() as directory:
            settings_path = Path(directory) / "settings.json"
            settings_path.write_text(json.dumps({"gemini1Model": "gemini-3.8-flash"}),
                                     encoding="utf-8")
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                cfg = config_module.Config()
                self.assertEqual(cfg.gemini1_model, "gemini-3.8-live-extended-thinking")
            settings_path.write_text(json.dumps({"gemini1Model": "custom-model-a"}),
                                     encoding="utf-8")
            with patch.object(config_module, "SETTINGS_PATH", settings_path):
                cfg = config_module.Config()
                self.assertEqual(cfg.gemini1_model, "custom-model-a")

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

    def test_key_pool_is_stage_specific(self):
        with patch.object(gemini.config, "gemini_keys", ["shared"]):
            with patch.object(gemini.config, "gemini1_keys", ["one", "two"]):
                with patch.object(gemini.config, "embedding_keys", []):
                    self.assertEqual(gemini._keys("gemini1"), ["one", "two"])
                    self.assertEqual(gemini._keys("embedding2"), ["shared"])


if __name__ == "__main__":
    unittest.main()
