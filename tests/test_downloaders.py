import io
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
import tempfile
import types
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from download_errors import FailureDisposition, classify_http_status
from downloaders import DownloadFailure, HttpDownloader, YtDlpDownloader
from models import (
    AuthorizationBasis,
    AudioQuality,
    AudioQualitySelectionStatus,
    Candidate,
    DownloadAuthorization,
    DownloadOptions,
    DownloadPermission,
    PermissionState,
)


def sample_candidate(permission=PermissionState.ALLOWED):
    return Candidate(
        source="jamendo",
        source_id="10",
        title="Song",
        artist="Artist",
        creator="Artist",
        page_url="https://example.test/track",
        download_url="https://example.test/song.mp3",
        permission=DownloadPermission(permission, "explicit license"),
    )


class DownloaderTests(unittest.TestCase):
    def test_http_statuses_classify_restrictions_and_unavailability(self):
        expected = {
            401: ("access_restricted", FailureDisposition.TERMINAL),
            403: ("access_restricted", FailureDisposition.TERMINAL),
            404: ("content_unavailable", FailureDisposition.RECOVERABLE),
            407: ("global_configuration_error", FailureDisposition.TERMINAL),
        }

        for status_code, (expected_code, expected_disposition) in expected.items():
            with self.subTest(status_code=status_code):
                with patch(
                    "downloaders._safe_open",
                    side_effect=HTTPError(
                        "https://example.test/song.mp3",
                        status_code,
                        "HTTP failure",
                        {},
                        None,
                    ),
                ):
                    with self.assertRaises(DownloadFailure) as raised:
                        HttpDownloader().download(
                            sample_candidate(),
                            Path("."),
                            "song",
                        )

                self.assertEqual(raised.exception.code, expected_code)
                self.assertIs(raised.exception.disposition, expected_disposition)

    def test_http_downloader_writes_audio_file_with_native_extension(self):
        class FakeResponse:
            def __init__(self):
                self.headers = Message()
                self.headers["Content-Type"] = "audio/mpeg"
                self.payload = io.BytesIO(b"audio bytes")

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, size=-1):
                return self.payload.read(size)

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders._safe_open", return_value=FakeResponse()):
                path = HttpDownloader().download(
                    sample_candidate(),
                    Path(temporary_directory),
                    "01 - Artist - Song",
                )

            self.assertEqual(path.suffix, ".mp3")
            self.assertEqual(path.read_bytes(), b"audio bytes")

    def test_http_downloader_structures_incomplete_response(self):
        class FakeResponse:
            def __init__(self):
                self.headers = Message()
                self.headers["Content-Type"] = "audio/mpeg"

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, size=-1):
                raise IncompleteRead(b"partial", 100)

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders._safe_open", return_value=FakeResponse()):
                with self.assertRaises(DownloadFailure) as raised:
                    HttpDownloader().download(
                        sample_candidate(),
                        Path(temporary_directory),
                        "song",
                    )

            self.assertEqual(raised.exception.code, "network_error")
            self.assertTrue(raised.exception.recoverable)
            self.assertEqual(list(Path(temporary_directory).iterdir()), [])

    def test_http_downloader_treats_local_write_errors_as_terminal(self):
        class FakeResponse:
            headers = Message()

            def __init__(self):
                self.headers["Content-Type"] = "audio/mpeg"

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, size=-1):
                return b"audio bytes"

        class FailingTemporaryFile:
            name = "/nonexistent/temp-audio.part"

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def write(self, data):
                raise OSError("disk is unavailable")

        with patch("downloaders._safe_open", return_value=FakeResponse()):
            with patch(
                "downloaders.tempfile.NamedTemporaryFile",
                return_value=FailingTemporaryFile(),
            ):
                with self.assertRaises(DownloadFailure) as raised:
                    HttpDownloader().download(
                        sample_candidate(),
                        Path("."),
                        "song",
                    )

        self.assertEqual(raised.exception.code, "download_io_error")
        self.assertFalse(raised.exception.recoverable)

    def test_http_downloader_accepts_requested_native_audio_format(self):
        class FakeResponse:
            def __init__(self):
                self.headers = Message()
                self.headers["Content-Type"] = "audio/mpeg"
                self.payload = io.BytesIO(b"audio bytes")

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, size=-1):
                return self.payload.read(size)

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders._safe_open", return_value=FakeResponse()):
                path = HttpDownloader().download(
                    sample_candidate(),
                    Path(temporary_directory),
                    "song",
                    DownloadOptions.from_values("audio", "mp3"),
                )

            self.assertEqual(path.suffix, ".mp3")
            self.assertEqual(path.read_bytes(), b"audio bytes")

    def test_http_downloader_keeps_native_mp3_for_later_validation(self):
        class FakeResponse:
            def __init__(self):
                self.headers = Message()
                self.headers["Content-Type"] = "audio/mpeg"
                self.payload = io.BytesIO(b"audio bytes")

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def read(self, size=-1):
                return self.payload.read(size)

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders._safe_open", return_value=FakeResponse()):
                path = HttpDownloader().download(
                    sample_candidate(),
                    Path(temporary_directory),
                    "song",
                    DownloadOptions.from_values("audio", "mp3"),
                )

            self.assertEqual(path.suffix, ".mp3")
            self.assertEqual(path.read_bytes(), b"audio bytes")

    def test_http_downloader_refuses_video_mode(self):
        with patch("downloaders._safe_open") as safe_open:
            with self.assertRaises(DownloadFailure) as raised:
                HttpDownloader().download(
                    sample_candidate(),
                    Path("."),
                    "song",
                    DownloadOptions.from_values("video"),
                )

        self.assertEqual(raised.exception.code, "unsupported_media_mode")
        safe_open.assert_not_called()

    def test_http_downloader_rejects_local_network_urls(self):
        private_candidate = sample_candidate()
        private_candidate.download_url = "https://127.0.0.1/song.mp3"
        with patch("downloaders.build_opener") as build_opener:
            with self.assertRaises(DownloadFailure) as raised:
                HttpDownloader().download(
                    private_candidate,
                    Path("."),
                    "song",
                )

        self.assertEqual(raised.exception.code, "private_download_host")
        build_opener.assert_not_called()

    def test_yt_dlp_accepts_unknown_youtube_candidate_without_attestation(self):
        candidate = sample_candidate(PermissionState.UNKNOWN)
        candidate.source = "youtube"
        candidate.source_id = "video-id"
        candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        downloaded_urls = []
        captured_options = {}

        class FakeDownloadError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, options):
                self.options = options
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def download(self, urls):
                downloaded_urls.extend(urls)
                Path(self.options["outtmpl"].replace("%(ext)s", "webm")).write_bytes(
                    b"audio bytes"
                )
                return 0

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                path = YtDlpDownloader().download(
                    candidate,
                    Path(temporary_directory),
                    "song",
                )

        self.assertEqual(downloaded_urls, [candidate.page_url])
        self.assertEqual(path.suffix, ".webm")
        self.assertEqual(captured_options["format"], "bestaudio")
        self.assertEqual(candidate.permission.state, PermissionState.UNKNOWN)
        self.assertIsNone(candidate.download_authorization)

    def test_yt_dlp_selects_relative_audio_formats_for_each_quality(self):
        formats = [
            {
                "format_id": "audio-incomplete-before",
                "acodec": "opus",
                "vcodec": "none",
            },
            {
                "format_id": "audio-low",
                "acodec": "opus",
                "vcodec": "none",
                "asr": 48000,
                "filesize": 720000,
            },
            {
                "acodec": "opus",
                "vcodec": "none",
                "abr": 64,
            },
            {
                "format_id": "audio-medium",
                "acodec": "opus",
                "vcodec": "none",
                "abr": 128,
                "asr": 48000,
                "filesize_approx": 2000,
            },
            {
                "format_id": "audio-high",
                "acodec": "opus",
                "vcodec": "none",
                "abr": 256,
                "asr": 48000,
            },
            {
                "format_id": "audio-incomplete-after",
                "vcodec": "none",
                "abr": 512,
            },
            {"format_id": "video-only", "acodec": "none"},
        ]
        expected = {
            AudioQuality.LOW: "audio-low",
            AudioQuality.MEDIUM: "audio-medium",
            AudioQuality.HIGH: "audio-high",
        }

        for quality, expected_format in expected.items():
            with self.subTest(quality=quality):
                candidate = sample_candidate(PermissionState.UNKNOWN)
                candidate.source = "youtube"
                candidate.source_id = "video-id"
                candidate.page_url = "https://www.youtube.com/watch?v=video-id"
                captured_download_options = {}

                class FakeDownloadError(Exception):
                    pass

                class FakeYoutubeDL:
                    def __init__(self, options):
                        self.options = options
                        if "outtmpl" in options:
                            captured_download_options.update(options)

                    def __enter__(self):
                        return self

                    def __exit__(self, exc_type, exc_value, traceback):
                        return False

                    def extract_info(self, url, download):
                        self.assert_url = url
                        self.assert_download = download
                        return {"duration": 120, "formats": formats}

                    def download(self, urls):
                        output = Path(
                            self.options["outtmpl"].replace("%(ext)s", "webm")
                        )
                        output.write_bytes(b"audio bytes")
                        return 0

                fake_ytdlp = types.SimpleNamespace(
                    YoutubeDL=FakeYoutubeDL,
                    utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
                )
                with tempfile.TemporaryDirectory() as temporary_directory:
                    with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                        YtDlpDownloader().download(
                            candidate,
                            Path(temporary_directory),
                            "song",
                            DownloadOptions.from_values("audio", quality=quality.value),
                        )

                self.assertEqual(
                    captured_download_options["format"], expected_format
                )
                self.assertEqual(
                    candidate.audio_quality_selection.status,
                    AudioQualitySelectionStatus.SELECTED,
                )
                self.assertEqual(
                    candidate.audio_quality_selection.format_id,
                    expected_format,
                )
                self.assertEqual(
                    candidate.audio_quality_selection.asr,
                    48000,
                )

    def test_yt_dlp_falls_back_to_bestaudio_when_quality_metadata_is_insufficient(self):
        candidate = sample_candidate(PermissionState.UNKNOWN)
        candidate.source = "youtube"
        candidate.source_id = "video-id"
        candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        captured_download_options = {}

        class FakeDownloadError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, options):
                self.options = options
                if "outtmpl" in options:
                    captured_download_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def extract_info(self, url, download):
                return {
                    "duration": 120,
                    "formats": [
                        {
                            "format_id": "audio",
                            "acodec": "opus",
                            "vcodec": "none",
                            "asr": 48000,
                        }
                    ],
                }

            def download(self, urls):
                output = Path(
                    self.options["outtmpl"].replace("%(ext)s", "webm")
                )
                output.write_bytes(b"audio bytes")
                return 0

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                YtDlpDownloader().download(
                    candidate,
                    Path(temporary_directory),
                    "song",
                    DownloadOptions.from_values("audio", quality="medium"),
                )

        self.assertEqual(captured_download_options["format"], "bestaudio")
        self.assertEqual(
            candidate.audio_quality_selection.status,
            AudioQualitySelectionStatus.FALLBACK,
        )
        self.assertIn("metadata", candidate.audio_quality_selection.reason)

    def test_quality_inspection_keeps_network_access_and_format_errors_distinct(self):
        cases = (
            ("HTTP Error 403: Forbidden", "access_restricted", False),
            ("connection reset by peer", "network_error", True),
            (
                "Requested format is not available",
                "format_unavailable",
                True,
            ),
        )
        for message, expected_code, recoverable in cases:
            with self.subTest(message=message):
                candidate = sample_candidate(PermissionState.UNKNOWN)
                candidate.source = "youtube"
                candidate.source_id = "video-id"
                candidate.page_url = "https://www.youtube.com/watch?v=video-id"

                class FakeDownloadError(Exception):
                    pass

                class FakeYoutubeDL:
                    def __init__(self, options):
                        pass

                    def __enter__(self):
                        return self

                    def __exit__(self, exc_type, exc_value, traceback):
                        return False

                    def extract_info(self, url, download):
                        raise FakeDownloadError(message)

                fake_ytdlp = types.SimpleNamespace(
                    YoutubeDL=FakeYoutubeDL,
                    utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
                )
                with tempfile.TemporaryDirectory() as temporary_directory:
                    with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                        with self.assertRaises(DownloadFailure) as raised:
                            YtDlpDownloader().download(
                                candidate,
                                Path(temporary_directory),
                                "song",
                                DownloadOptions.from_values("audio", quality="high"),
                            )

                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual(raised.exception.recoverable, recoverable)

    def test_yt_dlp_rejects_mismatched_video_id_before_import(self):
        candidate = sample_candidate()
        candidate.source = "youtube"
        candidate.source_id = "authorized-id"
        candidate.page_url = "https://www.youtube.com/watch?v=other-id"

        with patch("downloaders.load_yt_dlp") as load_yt_dlp:
            with self.assertRaises(DownloadFailure) as raised:
                YtDlpDownloader().download(candidate, Path("."), "song")

        self.assertEqual(raised.exception.code, "video_id_mismatch")
        load_yt_dlp.assert_not_called()

    def test_yt_dlp_rejects_invalid_watch_url_before_import(self):
        candidate = sample_candidate()
        candidate.source = "youtube"
        candidate.source_id = "video-id"
        candidate.page_url = "https://www.youtube.com/shorts/video-id"

        with patch("downloaders.load_yt_dlp") as load_yt_dlp:
            with self.assertRaises(DownloadFailure) as raised:
                YtDlpDownloader().download(candidate, Path("."), "song")

        self.assertEqual(raised.exception.code, "invalid_video_url")
        load_yt_dlp.assert_not_called()

    def test_yt_dlp_uses_page_url_after_explicit_user_attestation(self):
        candidate = sample_candidate(PermissionState.UNKNOWN)
        candidate.source = "youtube"
        candidate.source_id = "video-id"
        candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        candidate.download_url = None
        candidate.download_authorization = DownloadAuthorization(
            basis=AuthorizationBasis.USER_ATTESTATION
        )
        downloaded_urls = []

        class FakeDownloadError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def download(self, urls):
                downloaded_urls.extend(urls)
                output_path = Path(
                    self.options["outtmpl"].replace("%(ext)s", "webm")
                )
                output_path.write_bytes(b"audio bytes")
                return 0

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                path = YtDlpDownloader().download(
                    candidate,
                    Path(temporary_directory),
                    "song",
                )

        self.assertEqual(downloaded_urls, [candidate.page_url])
        self.assertEqual(path.suffix, ".webm")
        self.assertEqual(candidate.permission.state, PermissionState.UNKNOWN)

    def test_yt_dlp_connection_errors_are_recoverable_network_failures(self):
        candidate = sample_candidate(PermissionState.UNKNOWN)
        candidate.source = "youtube"
        candidate.source_id = "video-id"
        candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        candidate.download_url = None
        candidate.download_authorization = DownloadAuthorization(
            basis=AuthorizationBasis.USER_ATTESTATION
        )

        class FakeDownloadError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def download(self, urls):
                raise ConnectionError("connection reset")

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                with self.assertRaises(DownloadFailure) as raised:
                    YtDlpDownloader().download(
                        candidate,
                        Path(temporary_directory),
                        "song",
                    )

        self.assertEqual(raised.exception.code, "network_error")
        self.assertTrue(raised.exception.recoverable)

    def test_yt_dlp_video_uses_requested_container_and_ffmpeg_merging_when_available(self):
        candidate = sample_candidate()
        candidate.source = "youtube"
        candidate.source_id = "video-id"
        candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        captured_options = {}

        class FakeDownloadError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, options):
                self.options = options
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def download(self, urls):
                output_path = Path(
                    self.options["outtmpl"].replace("%(ext)s", "mp4")
                )
                output_path.write_bytes(b"video bytes")
                return 0

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                with patch("downloaders.find_ffmpeg", return_value="/usr/bin/ffmpeg"):
                    path = YtDlpDownloader().download(
                        candidate,
                        Path(temporary_directory),
                        "song",
                        DownloadOptions.from_values("video", "mp4"),
                    )

        self.assertEqual(path.suffix, ".mp4")
        self.assertIn("bestvideo[ext=mp4]+bestaudio[ext=m4a]", captured_options["format"])
        self.assertEqual(captured_options["merge_output_format"], "mp4")
        self.assertEqual(captured_options["ffmpeg_location"], "/usr/bin/ffmpeg")

    def test_yt_dlp_without_ffmpeg_uses_only_single_file_video_formats(self):
        candidate = sample_candidate()
        candidate.source = "youtube"
        candidate.source_id = "video-id"
        candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        captured_options = {}

        class FakeDownloadError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, options):
                self.options = options
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def download(self, urls):
                output_path = Path(
                    self.options["outtmpl"].replace("%(ext)s", "webm")
                )
                output_path.write_bytes(b"video bytes")
                return 0

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                with patch("downloaders.find_ffmpeg", return_value=None):
                    path = YtDlpDownloader().download(
                        candidate,
                        Path(temporary_directory),
                        "song",
                        DownloadOptions.from_values("video", "webm"),
                    )

        self.assertEqual(path.suffix, ".webm")
        self.assertEqual(captured_options["format"], "best[ext=webm]")
        self.assertNotIn("merge_output_format", captured_options)

    def test_yt_dlp_reports_ffmpeg_requirement_when_only_separate_streams_are_available(self):
        candidate = sample_candidate()
        candidate.source = "youtube"
        candidate.source_id = "video-id"
        candidate.page_url = "https://www.youtube.com/watch?v=video-id"

        class FakeDownloadError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def download(self, urls):
                raise FakeDownloadError("Requested format is not available")

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                with patch("downloaders.find_ffmpeg", return_value=None):
                    with self.assertRaises(DownloadFailure) as raised:
                        YtDlpDownloader().download(
                            candidate,
                            Path(temporary_directory),
                            "song",
                            DownloadOptions.from_values("video", "mp4"),
                        )

        self.assertEqual(raised.exception.code, "ffmpeg_required")
        self.assertIn("sudo apt install ffmpeg", str(raised.exception))

if __name__ == "__main__":
    unittest.main()
