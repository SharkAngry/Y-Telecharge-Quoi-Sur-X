import io
import types
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request
from unittest.mock import patch

from license_policy import identify_license
from models import (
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

if __name__ == "__main__":
    unittest.main()
