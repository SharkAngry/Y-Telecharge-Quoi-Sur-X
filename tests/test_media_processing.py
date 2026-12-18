import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from download_errors import DownloadFailure
from media_processing import FFMPEG_INSTALL_HINT, MP3_VBR_QUALITY, MediaProcessor
from models import AudioQuality, DownloadOptions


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

            with patch("media_processing.find_ffprobe", return_value="/ffprobe"):
                with patch(
                    "media_processing.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        ["/ffprobe"],
                        0,
                        '{"streams":[{"codec_name":"mp3"}],"format":{"format_name":"mp3"}}',
                        "",
                    ),
                ):
                    with patch(
                        "media_processing.find_ffmpeg",
                        side_effect=AssertionError,
                    ):
                        result = MediaProcessor().process(
                            source,
                            output,
                            "Artist - Song",
                            DownloadOptions.from_values("audio", "mp3"),
                        )

            self.assertEqual(result.name, "Artist - Song.mp3")
            self.assertEqual(result.read_bytes(), b"native audio")

    def test_mp3_quality_levels_use_libmp3lame_vbr_settings(self):
        for quality, vbr_quality in MP3_VBR_QUALITY.items():
            with self.subTest(quality=quality):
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
                                DownloadOptions.from_values(
                                    "audio", "mp3", quality.value
                                ),
                            )

                    self.assertEqual(result.suffix, ".mp3")
                    self.assertEqual(result.read_bytes(), b"converted audio")
                    self.assertIn("libmp3lame", commands[0])
                    self.assertIn("-q:a", commands[0])
                    self.assertEqual(
                        commands[0][commands[0].index("-q:a") + 1],
                        str(vbr_quality),
                    )

    def test_mp3_extension_with_non_mp3_codec_is_reencoded(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "mislabelled.mp3"
            source.write_bytes(b"not an mp3")
            commands = []

            def fake_run(command, **kwargs):
                commands.append(command)
                if command[0] == "/ffprobe":
                    return subprocess.CompletedProcess(
                        command,
                        0,
                        '{"streams":[{"codec_name":"aac"}],"format":{"format_name":"mp3"}}',
                        "",
                    )
                Path(command[-1]).write_bytes(b"converted mp3")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("media_processing.find_ffprobe", return_value="/ffprobe"):
                with patch("media_processing.find_ffmpeg", return_value="/ffmpeg"):
                    with patch("media_processing.subprocess.run", side_effect=fake_run):
                        output = MediaProcessor().process(
                            source,
                            root,
                            "track",
                            DownloadOptions.from_values("audio"),
                        )

            self.assertEqual(output.read_bytes(), b"converted mp3")
            self.assertEqual(commands[0][0], "/ffprobe")
            self.assertEqual(commands[1][0], "/ffmpeg")

    def test_mp3_output_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "source.mp3"
            source.write_bytes(b"valid source")
            output = root / "track.mp3"
            output.write_bytes(b"existing output")

            with patch("media_processing.find_ffprobe", return_value="/ffprobe"):
                with patch(
                    "media_processing.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        ["/ffprobe"],
                        0,
                        '{"streams":[{"codec_name":"mp3"}],"format":{"format_name":"mp3"}}',
                        "",
                    ),
                ):
                    with self.assertRaises(DownloadFailure) as raised:
                        MediaProcessor().process(
                            source,
                            root,
                            "track",
                            DownloadOptions.from_values("audio"),
                        )

            self.assertEqual(raised.exception.code, "file_exists")
            self.assertEqual(output.read_bytes(), b"existing output")

    def test_unspecified_quality_uses_medium_mp3_encoding(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "track.ogg"
            source.write_bytes(b"source audio")
            commands = []

            def fake_run(command, **kwargs):
                commands.append(command)
                Path(command[-1]).write_bytes(b"converted audio")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch("media_processing.find_ffmpeg", return_value="/ffmpeg"):
                with patch("media_processing.subprocess.run", side_effect=fake_run):
                    MediaProcessor().process(
                        source,
                        root,
                        "track",
                        DownloadOptions.from_values("audio"),
                    )

            self.assertEqual(
                commands[0][commands[0].index("-q:a") + 1],
                "4",
            )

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
                        DownloadOptions.from_values("audio"),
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
