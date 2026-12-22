import asyncio
import io
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from PIL import Image

from aira import media
from aira.media import (
    MAX_MEDIA_ITEMS, _allowed_url, _custom_emoji_sources, _effective_mime,
    _ffmpeg_binary, _gif_duration, _image_for_model, _looks_binary, _sniff_mime,
    prepare_attachments,
)


class MediaTests(unittest.TestCase):
    def test_url_allowlist_requires_https_and_exact_discord_hosts(self):
        self.assertTrue(_allowed_url("https://cdn.discordapp.com/attachments/1/2/a.png"))
        self.assertTrue(_allowed_url("https://media.discordapp.net/attachments/1/2/a.png"))
        self.assertFalse(_allowed_url("http://cdn.discordapp.com/a.png"))
        self.assertFalse(_allowed_url("https://cdn.discordapp.com.attacker.example/a.png"))
        self.assertFalse(_allowed_url("https://127.0.0.1/a.png"))

    def test_mime_resolution_and_sniffing(self):
        self.assertEqual(_effective_mime("application/octet-stream", "report.pdf"), "application/pdf")
        self.assertEqual(_sniff_mime(b"%PDF-1.7"), "application/pdf")
        self.assertEqual(_sniff_mime(b"\x89PNG\r\n\x1a\nrest"), "image/png")
        self.assertIsNone(_sniff_mime(b"unknown"))

    def test_binary_text_guard(self):
        self.assertFalse(_looks_binary(b"valid utf8 text"))
        self.assertTrue(_looks_binary(b"bad\x00text"))

    def test_custom_emoji_sources_are_deduplicated(self):
        items = _custom_emoji_sources("<:wave:123> <a:dance:456> <:wave:123>")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"], "https://cdn.discordapp.com/emojis/123.png")
        self.assertEqual(items[1]["content_type"], "image/gif")

    def test_ffmpeg_uses_python_bundled_binary_when_system_binary_is_missing(self):
        with patch("aira.media.shutil.which", return_value=None), \
             patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="/venv/bin/ffmpeg"):
            self.assertEqual(_ffmpeg_binary(), "/venv/bin/ffmpeg")

    def test_image_resize_and_gif_metadata(self):
        image = Image.new("RGB", (2000, 1000), "red")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        resized, mime = _image_for_model(buffer.getvalue(), "image/png")
        with Image.open(io.BytesIO(resized)) as result:
            self.assertLessEqual(max(result.size), 1500)
        self.assertIn(mime, {"image/jpeg", "image/png"})

        frames = [Image.new("RGB", (20, 20), color) for color in ("red", "blue")]
        gif = io.BytesIO()
        frames[0].save(gif, format="GIF", save_all=True, append_images=frames[1:],
                       duration=[300, 400], loop=0)
        self.assertAlmostEqual(_gif_duration(gif.getvalue()), 0.7, delta=0.1)

    def test_the_whole_response_body_is_read_not_just_the_first_packet(self):
        class Content:
            def iter_chunked(self, _size):
                async def stream():
                    yield b"abc"
                    yield b"def"
                return stream()

        response = SimpleNamespace(content=Content())
        self.assertEqual(asyncio.run(media._read_body(response, 10)), (b"abcdef", False))
        response = SimpleNamespace(content=Content())
        self.assertEqual(asyncio.run(media._read_body(response, 4)), (b"", True))

    def test_a_clipped_image_is_recovered_and_an_unreadable_one_is_a_note(self):
        image = Image.new("RGB", (400, 300), "red")
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG")
        valid = buffer.getvalue()
        clipped = valid[:-2]
        recovered, mime = _image_for_model(clipped, "image/jpeg")
        self.assertEqual(mime, "image/jpeg")
        with Image.open(io.BytesIO(recovered)) as result:
            self.assertEqual(result.size, (400, 300))

        bad = valid[:len(valid) // 10]
        self.assertEqual(_image_for_model(bad, "image/jpeg"), (b"", ""))

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        attachment = SimpleNamespace(
            filename="shot.jpg", url="https://cdn.discordapp.com/shot.jpg",
            proxy_url=None, content_type="image/jpeg", size=len(bad))
        with patch.object(media.aiohttp, "ClientSession", return_value=Session()), \
             patch.object(media, "_fetch_source", new=AsyncMock(return_value=(bad, False))):
            prepared = asyncio.run(prepare_attachments([attachment]))
        self.assertEqual(prepared.parts[0]["type"], "text")
        self.assertIn("could not be read", prepared.parts[0]["text"])
        self.assertIn("could not be read", prepared.summary)
        self.assertFalse(prepared.has_visual)


if __name__ == "__main__":
    unittest.main()
