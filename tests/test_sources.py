import io
from email.message import Message
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from downloaders import DownloadFailure, HttpDownloader, YtDlpDownloader
from license_policy import identify_license
from models import (
    Candidate,
    DownloadPermission,
    PermissionState,
    TrackRequest,
)
from sources.internet_archive import InternetArchiveConnector
from sources.jamendo import JamendoConnector
from sources.openverse import OpenverseConnector
from sources.youtube_api import YouTubeApiConnector
from sources.base import SourceError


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
            "headers": {"status": "success"},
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

        self.assertEqual(results[0].permission.state, PermissionState.ALLOWED)
        self.assertIsNotNone(results[0].download_url)
        self.assertEqual(results[1].permission.state, PermissionState.DENIED)
        self.assertIsNone(results[1].download_url)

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

    @patch("sources.youtube_api.get_json")
    def test_youtube_candidate_is_retained_but_not_authorized_for_download(
        self, get_json
    ):
        get_json.return_value = {
            "items": [
                {
                    "id": {"videoId": "video-id"},
                    "snippet": {
                        "title": "Artist - Song",
                        "channelTitle": "Artist",
                    },
                }
            ]
        }

        result = YouTubeApiConnector("test-key").search(self.request)[0]

        self.assertEqual(result.permission.state, PermissionState.UNKNOWN)
        self.assertIsNone(result.download_url)

    def test_youtube_source_is_optional_when_api_key_is_missing(self):
        with self.assertRaises(SourceError) as raised:
            YouTubeApiConnector(None).search(self.request)

        self.assertEqual(raised.exception.code, "missing_credentials")


class DownloaderTests(unittest.TestCase):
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

    def test_yt_dlp_refuses_candidate_without_permission_before_import(self):
        with self.assertRaises(DownloadFailure) as raised:
            YtDlpDownloader().download(
                sample_candidate(PermissionState.UNKNOWN),
                Path("."),
                "song",
            )

        self.assertEqual(raised.exception.code, "download_not_authorized")


if __name__ == "__main__":
    unittest.main()
