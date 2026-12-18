import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
from models import AudioFormat, AudioQuality, DownloadOptions, MediaMode, VideoContainer


class DownloadOptionsTests(unittest.TestCase):
    def test_audio_defaults_to_mp3_without_a_source_quality_preference(self):
        options = DownloadOptions()

        self.assertEqual(options.mode, MediaMode.AUDIO)
        self.assertEqual(options.output_format, AudioFormat.MP3)
        self.assertIsNone(options.quality)

    def test_accepts_mp3_and_each_quality_level(self):
        for quality in AudioQuality:
            with self.subTest(quality=quality):
                options = DownloadOptions.from_values(
                    "AUDIO", AudioFormat.MP3.value, quality.value
                )

                self.assertEqual(options.mode, MediaMode.AUDIO)
                self.assertEqual(options.output_format, AudioFormat.MP3)
                self.assertEqual(options.quality, quality)

    def test_video_defaults_to_mp4_and_accepts_webm(self):
        self.assertEqual(
            DownloadOptions.from_values("video").output_format,
            VideoContainer.MP4,
        )
        self.assertEqual(
            DownloadOptions.from_values("video", "mp4").output_format,
            VideoContainer.MP4,
        )
        self.assertEqual(
            DownloadOptions.from_values("video", "webm").output_format,
            VideoContainer.WEBM,
        )

    def test_rejects_formats_incompatible_with_mode(self):
        for mode, output_format in (
            ("audio", "mp4"),
            ("video", "mp3"),
        ):
            with self.subTest(mode=mode, output_format=output_format):
                with self.assertRaises(ValueError):
                    DownloadOptions.from_values(mode, output_format)

    def test_rejects_unknown_mode_or_format(self):
        for mode, output_format in (
            ("image", None),
            ("audio", "aac"),
            ("audio", "flac"),
        ):
            with self.subTest(mode=mode, output_format=output_format):
                with self.assertRaises(ValueError):
                    DownloadOptions.from_values(mode, output_format)

    def test_cli_parser_defaults_audio_to_mp3_and_keeps_source_quality_implicit(self):
        args, options = main.parse_cli_args(["morceaux.txt"])

        self.assertEqual(args.track_list.name, "morceaux.txt")
        self.assertEqual(options.output_format, AudioFormat.MP3)
        self.assertIsNone(options.quality)

    def test_cli_parser_accepts_each_quality_level(self):
        for quality in AudioQuality:
            with self.subTest(quality=quality):
                _, options = main.parse_cli_args(
                    ["morceaux.txt", "--quality", quality.value]
                )

                self.assertEqual(options.quality, quality)

    def test_cli_parser_defaults_video_to_mp4(self):
        _, options = main.parse_cli_args(["morceaux.txt", "--mode", "video"])

        self.assertEqual(options.output_format, VideoContainer.MP4)

    def test_cli_parser_accepts_each_supported_mode_and_format(self):
        combinations = (
            ("audio", "mp3", AudioFormat.MP3),
            ("video", "mp4", VideoContainer.MP4),
            ("video", "webm", VideoContainer.WEBM),
        )
        for mode, output_format, expected_format in combinations:
            with self.subTest(mode=mode, output_format=output_format):
                _, options = main.parse_cli_args(
                    [
                        "morceaux.txt",
                        "--mode",
                        mode,
                        "--format",
                        output_format,
                    ]
                )

                self.assertEqual(options.output_format, expected_format)

    def test_cli_parser_rejects_incompatible_formats(self):
        for mode, output_format in (
            ("audio", "mp4"),
            ("audio", "flac"),
            ("video", "mp3"),
        ):
            with self.subTest(mode=mode, output_format=output_format):
                with self.assertRaises(SystemExit) as raised:
                    with contextlib.redirect_stderr(io.StringIO()):
                        main.parse_cli_args(
                            [
                                "morceaux.txt",
                                "--mode",
                                mode,
                                "--format",
                                output_format,
                            ]
                        )

                self.assertEqual(raised.exception.code, 2)

    def test_quality_is_rejected_for_video(self):
        with self.assertRaises(SystemExit) as raised:
            with contextlib.redirect_stderr(io.StringIO()):
                main.parse_cli_args(
                    ["morceaux.txt", "--mode", "video", "--quality", "high"]
                )

        self.assertEqual(raised.exception.code, 2)

    def test_main_passes_download_options_to_the_batch_runner(self):
        options = DownloadOptions.from_values("audio", "mp3")
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            output_dir = Path(temporary_directory) / "music"
            with patch.object(main, "process_tracks", return_value=[]) as process_tracks:
                with patch.object(
                    sys,
                    "argv",
                    [
                        "main.py",
                        str(track_list),
                        "--output",
                        str(output_dir),
                        "--mode",
                        "audio",
                        "--format",
                        "mp3",
                        "--authorize-youtube",
                        "video-id",
                    ],
                ):
                    with contextlib.redirect_stdout(io.StringIO()):
                        exit_code = main.main()

        self.assertEqual(exit_code, main.EXIT_OK)
        self.assertEqual(process_tracks.call_args.args[2], options)
        self.assertEqual(
            process_tracks.call_args.kwargs["authorized_youtube_ids"],
            {"video-id"},
        )


if __name__ == "__main__":
    unittest.main()
