import io
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
import tempfile
import types
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request
from unittest.mock import patch

from download_errors import FailureDisposition, classify_http_status
from downloaders import DownloadFailure, HttpDownloader, YtDlpDownloader
from license_policy import identify_license
from models import (
    AuthorizationBasis,
    Candidate,
    DownloadAuthorization,
    DownloadOptions,
    DownloadPermission,
    PermissionState,
    TrackRequest,
)
from sources.internet_archive import InternetArchiveConnector
from sources.jamendo import JamendoConnector
from sources.openverse import OpenverseConnector
from sources.registry import default_connectors
from sources.youtube_ytdlp import YouTubeYtDlpConnector
from sources.base import SourceError
from yt_dlp_support import YtDlpUnavailable, classify_yt_dlp_error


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


class LicensePolicyTests(unittest.TestCase):
    def test_accepts_known_creative_commons_license_and_reports_conditions(self):
        result = identify_license("https://creativecommons.org/licenses/by-nc/4.0/")

        self.assertEqual(result[0], "CC BY-NC 4.0")
        self.assertIn("Non-commercial", result[1])

    def test_rejects_unknown_or_missing_license(self):
        self.assertIsNone(identify_license(None))
        self.assertIsNone(identify_license("https://example.test/license"))
        self.assertIsNone(
            identify_license("ftp://creativecommons.org/licenses/by/4.0/")
        )


class ConnectorTests(unittest.TestCase):
    request = TrackRequest("Artist", "Song", 1)

    @patch("sources.jamendo.get_json")
    def test_jamendo_requires_download_flag_and_known_license(self, get_json):
        get_json.return_value = {
            "headers": {"status": "succeed", "code": 0},
            "results": [
                {
                    "id": 10,
                    "name": "Song",
                    "artist_name": "Artist",
                    "audiodownload_allowed": True,
                    "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
                },
                {
                    "id": 11,
                    "name": "Song",
                    "artist_name": "Artist",
                    "audiodownload_allowed": False,
                    "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
                },
            ],
        }

        results = JamendoConnector("test-client").search(self.request)

        url, source = get_json.call_args.args
        parsed_url = urlparse(url)
        request = Request(url)
        query = parse_qs(parsed_url.query)
        self.assertEqual(source, "jamendo")
        self.assertEqual(parsed_url.scheme, "https")
        self.assertEqual(parsed_url.netloc, "api.jamendo.com")
        self.assertEqual(parsed_url.path, "/v3.0/tracks/")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(query["client_id"], ["test-client"])
        self.assertEqual(query["format"], ["json"])
        self.assertEqual(query["search"], ["Artist Song"])
        self.assertEqual(query["limit"], ["10"])
        self.assertEqual(query["include"], ["licenses"])
        self.assertEqual(query["type"], ["single albumtrack"])
        self.assertIn("type=single+albumtrack", parsed_url.query)
        self.assertEqual(results[0].permission.state, PermissionState.ALLOWED)
        self.assertIsNotNone(results[0].download_url)
        self.assertEqual(results[1].permission.state, PermissionState.DENIED)
        self.assertIsNone(results[1].download_url)

    @patch("sources.jamendo.get_json", return_value={"headers": {"status": "success"}, "results": []})
    def test_jamendo_accepts_success_response_without_results(self, get_json):
        self.assertEqual(JamendoConnector("test-client").search(self.request), [])

    def test_jamendo_requires_client_id(self):
        with self.assertRaises(SourceError) as raised:
            JamendoConnector(None).search(self.request)

        self.assertEqual(raised.exception.code, "missing_credentials")

    @patch(
        "sources.jamendo.get_json",
        return_value={
            "headers": {
                "status": "failed",
                "code": 5,
                "error_message": "Invalid Client Id: test-client",
            },
            "results": [],
        },
    )
    def test_jamendo_reports_api_error_without_exposing_client_id(self, get_json):
        with self.assertRaises(SourceError) as raised:
            JamendoConnector("test-client").search(self.request)

        self.assertEqual(raised.exception.code, "global_configuration_error")
        self.assertNotIn("test-client", str(raised.exception))
        self.assertIn("[redacted]", str(raised.exception))

    def test_jamendo_http_error_is_classified_and_client_id_is_redacted(self):
        client_id = "test-client"
        url = (
            "https://api.jamendo.com/v3.0/tracks/"
            "?client_id=test-client&format=json"
        )
        http_error = HTTPError(
            url,
            403,
            "Forbidden",
            {},
            io.BytesIO(b"request rejected for test-client"),
        )

        with patch("sources.base.urlopen", side_effect=http_error):
            with self.assertRaises(SourceError) as raised:
                JamendoConnector(client_id).search(self.request)

        self.assertEqual(raised.exception.code, "access_restricted")
        self.assertNotIn(client_id, str(raised.exception))

    def test_jamendo_invalid_json_response_is_structured(self):
        with patch("sources.base.urlopen", return_value=io.BytesIO(b"not json")):
            with self.assertRaises(SourceError) as raised:
                JamendoConnector("test-client").search(self.request)

        self.assertEqual(raised.exception.code, "invalid_response")

    def test_default_connectors_read_jamendo_client_id_from_environment(self):
        with patch("sources.registry.os.getenv", return_value="test-client"):
            connectors = default_connectors()

        jamendo = next(connector for connector in connectors if connector.name == "jamendo")
        self.assertEqual(jamendo.client_id, "test-client")

    @patch("sources.internet_archive.get_json")
    def test_internet_archive_requires_explicit_license_and_public_audio_file(
        self, get_json
    ):
        get_json.return_value = {
            "metadata": {
                "licenseurl": "https://creativecommons.org/publicdomain/zero/1.0/"
            },
            "files": [{"name": "song.mp3", "private": "false"}],
        }

        result = InternetArchiveConnector()._candidate_for_item(
            {"creator": ["Artist"]}, "item-id", "Song"
        )

        self.assertEqual(result.permission.state, PermissionState.ALLOWED)
        self.assertTrue(result.download_url.endswith("song.mp3"))

    @patch("sources.openverse.get_json")
    def test_openverse_unknown_license_does_not_produce_download_url(self, get_json):
        get_json.return_value = {
            "results": [
                {
                    "id": "item",
                    "title": "Song",
                    "creator": "Artist",
                    "url": "https://media.example/song.mp3",
                    "foreign_landing_url": "https://example/item",
                    "license_url": "https://example/license",
                }
            ]
        }

        result = OpenverseConnector().search(self.request)[0]

        self.assertEqual(result.permission.state, PermissionState.UNKNOWN)
        self.assertIsNone(result.download_url)

    @patch("sources.openverse.get_json", return_value={"results": None})
    def test_openverse_invalid_response_raises_structured_source_error(self, get_json):
        with self.assertRaises(SourceError) as raised:
            OpenverseConnector().search(self.request)

        self.assertEqual(raised.exception.code, "invalid_response")

    @patch("sources.openverse.get_json")
    def test_openverse_preserves_license_attribution_for_downloadable_candidate(
        self, get_json
    ):
        get_json.return_value = {
            "results": [
                {
                    "id": "item",
                    "title": "Song",
                    "creator": "Artist",
                    "attribution": "Artist, CC BY",
                    "url": "https://media.example/song.mp3",
                    "foreign_landing_url": "https://example/item",
                    "license": "by",
                    "license_url": "https://creativecommons.org/licenses/by/4.0/",
                }
            ]
        }

        result = OpenverseConnector().search(self.request)[0]

        self.assertEqual(result.permission.state, PermissionState.ALLOWED)
        self.assertEqual(result.attribution, "Artist, CC BY")
        self.assertEqual(result.permission.license_name, "CC BY 4.0")

    @patch("sources.internet_archive.get_json")
    def test_internet_archive_keeps_candidate_when_license_check_fails(self, get_json):
        get_json.side_effect = SourceError(
            "internet_archive", "network_error", "metadata is unavailable"
        )

        with self.assertRaises(SourceError) as raised:
            InternetArchiveConnector()._candidate_for_item(
                {"creator": ["Artist"]}, "item-id", "Song"
            )

        self.assertEqual(len(raised.exception.candidates), 1)
        self.assertEqual(
            raised.exception.candidates[0].permission.state,
            PermissionState.UNKNOWN,
        )

    @patch("sources.internet_archive.get_json")
    def test_internet_archive_keeps_search_license_when_metadata_is_malformed(
        self, get_json
    ):
        get_json.return_value = {"metadata": {}, "files": None}

        with self.assertRaises(SourceError) as raised:
            InternetArchiveConnector()._candidate_for_item(
                {
                    "creator": ["Artist"],
                    "licenseurl": "https://creativecommons.org/licenses/by/4.0/",
                },
                "item-id",
                "Song",
            )

        candidate = raised.exception.candidates[0]
        self.assertEqual(candidate.permission.license_name, "CC BY 4.0")
        self.assertEqual(
            candidate.permission.license_url,
            "https://creativecommons.org/licenses/by/4.0/",
        )

    def test_youtube_ytdlp_search_retains_metadata_without_granting_permission(self):
        class FakeYoutubeDL:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def extract_info(self, query, download):
                self.query = query
                self.download = download
                return {
                    "entries": [
                        {
                            "id": "video-id",
                            "title": "Artist - Song",
                            "channel": "Artist",
                            "duration": 215,
                        }
                    ]
                }

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=RuntimeError),
        )
        with patch("sources.youtube_ytdlp.load_yt_dlp", return_value=fake_ytdlp):
            result = YouTubeYtDlpConnector().search(self.request)[0]

        self.assertEqual(result.source_id, "video-id")
        self.assertEqual(result.title, "Artist - Song")
        self.assertEqual(result.creator, "Artist")
        self.assertEqual(result.duration_seconds, 215)
        self.assertEqual(result.permission.state, PermissionState.UNKNOWN)
        self.assertIsNone(result.download_url)

    def test_youtube_ytdlp_search_classifies_access_restrictions(self):
        class FakeDownloadError(Exception):
            pass

        class FakeYoutubeDL:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def extract_info(self, query, download):
                raise FakeDownloadError("Sign in to confirm your age")

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with patch("sources.youtube_ytdlp.load_yt_dlp", return_value=fake_ytdlp):
            with self.assertRaises(SourceError) as raised:
                YouTubeYtDlpConnector().search(self.request)

        self.assertEqual(raised.exception.code, "access_restricted")

    def test_ytdlp_error_classifier_distinguishes_restrictions_and_availability(self):
        self.assertEqual(
            classify_yt_dlp_error("HTTP Error 403: Forbidden"),
            "access_restricted",
        )
        self.assertEqual(
            classify_yt_dlp_error("HTTP Error 404: Not Found"),
            "content_unavailable",
        )
        self.assertEqual(
            classify_yt_dlp_error("HTTP Error 407: Proxy Authentication Required"),
            "global_configuration_error",
        )
        self.assertEqual(
            classify_yt_dlp_error("unrecognized yt-dlp failure"),
            "unclassified_error",
        )
        self.assertEqual(
            classify_yt_dlp_error("connection reset by peer"),
            "network_error",
        )

    def test_youtube_ytdlp_search_reports_missing_dependency(self):
        with patch(
            "sources.youtube_ytdlp.load_yt_dlp",
            side_effect=YtDlpUnavailable(),
        ):
            with self.assertRaises(SourceError) as raised:
                YouTubeYtDlpConnector().search(self.request)

        self.assertEqual(raised.exception.code, "missing_dependency")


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

    def test_http_downloader_keeps_native_file_for_later_conversion(self):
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
                    DownloadOptions.from_values("audio", "flac"),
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
        self.assertEqual(candidate.permission.state, PermissionState.UNKNOWN)
        self.assertIsNone(candidate.download_authorization)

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
