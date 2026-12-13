import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from download_errors import DownloadFailure
from media_processing import FFMPEG_INSTALL_HINT, MediaProcessor
from models import DownloadOptions


class MediaProcessorTests(unittest.TestCase):
    def test_native_requested_audio_format_does_not_require_ffmpeg(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            staging = root / "staging"
            output = root / "output"
            staging.mkdir()
            output.mkdir()
            source = staging / "track.mp3"
            source.write_bytes(b"native audio")

            with patch("media_processing.find_ffmpeg", side_effect=AssertionError):
                result = MediaProcessor().process(
                    source,
                    output,
                    "Artist - Song",
                    DownloadOptions.from_values("audio", "mp3"),
                )

            self.assertEqual(result.name, "Artist - Song.mp3")
            self.assertEqual(result.read_bytes(), b"native audio")

    def test_audio_formats_use_ffmpeg_only_when_conversion_is_needed(self):
        cases = (("mp3", "libmp3lame"), ("flac", "flac"), ("wav", "pcm_s16le"))
        for output_format, codec in cases:
            with self.subTest(output_format=output_format):
                with tempfile.TemporaryDirectory() as temporary_directory:
                    root = Path(temporary_directory)
                    staging = root / "staging"
                    output = root / "output"
                    staging.mkdir()
                    output.mkdir()
                    source = staging / "track.ogg"
                    source.write_bytes(b"source audio")
                    commands = []

                    def fake_run(command, **kwargs):
                        commands.append(command)
                        Path(command[-1]).write_bytes(b"converted audio")
                        return subprocess.CompletedProcess(command, 0, "", "")

                    with patch("media_processing.find_ffmpeg", return_value="/ffmpeg"):
                        with patch("media_processing.subprocess.run", side_effect=fake_run):
                            result = MediaProcessor().process(
                                source,
                                output,
                                "Artist - Song",
                                DownloadOptions.from_values("audio", output_format),
                            )

                    self.assertEqual(result.suffix, f".{output_format}")
                    self.assertEqual(result.read_bytes(), b"converted audio")
                    self.assertIn(codec, commands[0])

    def test_missing_ffmpeg_is_structured_for_required_conversion(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "track.ogg"
            source.write_bytes(b"source audio")

            with patch("media_processing.find_ffmpeg", return_value=None):
                with self.assertRaises(DownloadFailure) as raised:
                    MediaProcessor().process(
                        source,
                        root,
                        "Artist - Song",
                        DownloadOptions.from_values("audio", "flac"),
                    )

        self.assertEqual(raised.exception.code, "missing_dependency")
        self.assertIn(FFMPEG_INSTALL_HINT, str(raised.exception))

    def test_native_video_container_does_not_require_ffmpeg(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            staging = root / "staging"
            output = root / "output"
            staging.mkdir()
            output.mkdir()
            source = staging / "track.webm"
            source.write_bytes(b"native video")

            with patch("media_processing.find_ffmpeg", side_effect=AssertionError):
                result = MediaProcessor().process(
                    source,
                    output,
                    "Artist - Song",
                    DownloadOptions.from_values("video", "webm"),
                )

            self.assertEqual(result.name, "Artist - Song.webm")
            self.assertEqual(result.read_bytes(), b"native video")

    def test_video_container_remux_uses_ffmpeg_without_reencoding(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            staging = root / "staging"
            output = root / "output"
            staging.mkdir()
            output.mkdir()
            source = staging / "track.mkv"
            source.write_bytes(b"source video")
            commands = []

            def fake_run(command, **kwargs):
                commands.append(command)
                Path(command[-1]).write_bytes(b"remuxed video")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("media_processing.find_ffmpeg", return_value="/ffmpeg"):
                with patch("media_processing.subprocess.run", side_effect=fake_run):
                    result = MediaProcessor().process(
                        source,
                        output,
                        "Artist - Song",
                        DownloadOptions.from_values("video", "mp4"),
                    )

            self.assertEqual(result.name, "Artist - Song.mp4")
            self.assertEqual(result.read_bytes(), b"remuxed video")
            self.assertEqual(commands[0][0], "/ffmpeg")
            self.assertIn("-c", commands[0])
            self.assertIn("copy", commands[0])
            self.assertIn("-f", commands[0])
            self.assertIn("mp4", commands[0])


if __name__ == "__main__":
    unittest.main()
