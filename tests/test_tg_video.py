import asyncio
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.tg_video import _dimensions, _mp4_faststart, prepare_video


class VideoPreparationTests(unittest.IsolatedAsyncioTestCase):
    def test_corrects_non_square_pixels_and_rotation_in_display_dimensions(self):
        self.assertEqual(_dimensions({
            "width": 720, "height": 576, "display_aspect_ratio": "16:9",
            "side_data_list": [{"rotation": -90}],
        }), {"width": 576, "height": 1024})

    async def test_preserves_original_without_system_tools(self):
        original = b"\x00\x00\x00\x0cftypisom"
        with patch("app.tg_video.shutil.which", return_value=None):
            self.assertEqual(await prepare_video(original), (original, {}))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg and ffprobe")
    async def test_makes_real_portrait_mp4_faststart_without_reencoding(self):
        def generate():
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "sample.mp4"
                subprocess.run([
                    shutil.which("ffmpeg"), "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=180x320:rate=8", "-t", "2.5",
                    "-c:v", "libx264", str(source),
                ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15)
                return source.read_bytes()

        original = await asyncio.to_thread(generate)
        self.assertFalse(_mp4_faststart(original))
        optimized, metadata = await prepare_video(original)
        self.assertTrue(_mp4_faststart(optimized))
        self.assertEqual(metadata, {"width": 180, "height": 320, "duration": 3, "supports_streaming": True})
        self.assertEqual(await prepare_video(optimized), (optimized, metadata))
