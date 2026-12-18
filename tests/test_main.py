import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main
from downloaders import DownloadFailure
from media_processing import MediaProcessor
from models import (
    Candidate,
    DownloadPermission,
    PermissionState,
    TrackRequest,
    TrackStatus,
)
from orchestrator import make_file_stem, report_dict, run_batch
from sources.base import SourceError


def candidate(
    source: str = "jamendo",
    title: str = "Song",
    artist: str | None = "Artist",
    permission: PermissionState = PermissionState.ALLOWED,
    download_url: str | None = "https://example.test/song.mp3",
) -> Candidate:
    return Candidate(
        source=source,
        source_id="123",
        title=title,
        artist=artist,
        creator=artist,
        page_url="https://example.test/item",
        download_url=download_url,
        permission=DownloadPermission(
            state=permission,
            reason="test permission",
            license_name="CC BY 4.0",
            license_url="https://creativecommons.org/licenses/by/4.0/",
        ),
    )


class StaticConnector:
    def __init__(self, name, candidates=None, error=None):
        self.name = name
        self.candidates = candidates or []
        self.error = error

    def search(self, request):
        if self.error:
            raise self.error
        return self.candidates


class MainTests(unittest.TestCase):
    def setUp(self):
        original_process = MediaProcessor.process

        def fake_process(processor, source_path, output_dir, file_stem, options):
            if options.mode.value == "video":
                return original_process(
                    processor, source_path, output_dir, file_stem, options
                )
            return output_dir / f"{file_stem}.mp3"

        self.processor_patch = patch(
            "orchestrator.MediaProcessor.process",
            new=fake_process,
        )
        self.processor_patch.start()

    def tearDown(self):
        self.processor_patch.stop()

    def test_video_mode_downloads_unknown_youtube_result_without_attestation(self):
        youtube_candidate = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        youtube_candidate.source_id = "video-id"
        youtube_candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")

            class FakeYtDlpDownloader:
                def download(
                    self, selected, staging_dir, file_stem, download_options
                ):
                    path = staging_dir / f"{file_stem}.mp4"
                    path.write_bytes(b"video bytes")
                    return path

            with patch(
                "application.default_connectors",
                return_value=[StaticConnector("youtube", [youtube_candidate])],
            ):
                with patch(
                    "orchestrator.YtDlpDownloader",
                    FakeYtDlpDownloader,
                ):
                    with patch.object(
                        sys,
                        "argv",
                        [
                            "main.py",
                            str(track_list),
                            "--output",
                            str(output_dir),
                            "--mode",
                            "video",
                        ],
                    ):
                        with contextlib.redirect_stdout(io.StringIO()):
                            with contextlib.redirect_stderr(io.StringIO()):
                                exit_code = main.main()

            report = json.loads(
                (output_dir / "results.json").read_text(encoding="utf-8")
            )

        self.assertEqual(exit_code, main.EXIT_OK)
        self.assertEqual(report["tracks"][0]["status"], TrackStatus.DOWNLOADED.value)
        self.assertEqual(report["tracks"][0]["download_options"]["mode"], "video")
        self.assertEqual(report["tracks"][0]["download_options"]["output_format"], "mp4")
        self.assertEqual(
            report["tracks"][0]["download_options"],
            {"mode": "video", "output_format": "mp4"},
        )
        self.assertNotIn("audio_quality", report["tracks"][0])
        self.assertEqual(report["tracks"][0]["selected_candidate"]["source"], "youtube")
        self.assertEqual(
            report["tracks"][0]["selected_candidate"]["permission"]["state"],
            "unknown",
        )
        self.assertEqual(Path(report["tracks"][0]["downloaded_path"]).suffix, ".mp4")

    def test_reads_tab_separated_track_list_and_reports_malformed_lines(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "tracks.txt"
            path.write_text(
                "# comments are allowed\nArtist One\tFirst Song\nnot a pair\n",
                encoding="utf-8",
            )

            tracks, errors = main.read_track_list(path)

            self.assertEqual(
                [(track.artist, track.title, track.line_number) for track in tracks],
                [("Artist One", "First Song", 2)],
            )
            self.assertEqual(errors[0]["line_number"], 3)

    def test_weak_youtube_match_is_reported_without_download(self):
        youtube_candidate = candidate(
            source="youtube",
            title="Unrelated recording",
            artist=None,
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            connector = StaticConnector("youtube", [youtube_candidate])

            with patch("application.default_connectors", return_value=[connector]):
                with patch.object(
                    sys,
                    "argv",
                    ["main.py", str(track_list), "--output", str(output_dir)],
                ):
                    with contextlib.redirect_stdout(io.StringIO()):
                        exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))
            self.assertEqual(exit_code, main.EXIT_NO_AUTHORIZED_SOURCE)
            self.assertEqual(report["tracks"][0]["status"], "no_confident_match")
            self.assertEqual(report["tracks"][0]["candidates"][0]["source"], "youtube")
            self.assertEqual(
                report["tracks"][0]["candidates"][0]["permission"]["state"],
                "unknown",
            )

    def test_video_weak_youtube_match_returns_no_compatible_source(self):
        youtube_candidate = candidate(
            source="youtube",
            title="Unrelated video",
            artist="Someone else",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        archive_candidate = candidate(source="archive")
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            connectors = [
                StaticConnector("youtube", [youtube_candidate]),
                StaticConnector("archive", [archive_candidate]),
            ]

            with patch("application.default_connectors", return_value=connectors):
                with patch.object(
                    sys,
                    "argv",
                    [
                        "main.py",
                        str(track_list),
                        "--output",
                        str(output_dir),
                        "--mode",
                        "video",
                    ],
                ):
                    with contextlib.redirect_stdout(io.StringIO()):
                        with contextlib.redirect_stderr(io.StringIO()):
                            exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))

        self.assertEqual(exit_code, main.EXIT_NO_COMPATIBLE_SOURCE)
        self.assertEqual(
            report["tracks"][0]["status"],
            TrackStatus.NO_COMPATIBLE_SOURCE.value,
        )

    def test_video_confident_youtube_match_without_authorization_returns_code_three(self):
        youtube_candidate = candidate(
            source="youtube",
            permission=PermissionState.DENIED,
            download_url=None,
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")

            with patch(
                "application.default_connectors",
                return_value=[StaticConnector("youtube", [youtube_candidate])],
            ):
                with patch.object(
                    sys,
                    "argv",
                    [
                        "main.py",
                        str(track_list),
                        "--output",
                        str(output_dir),
                        "--mode",
                        "video",
                    ],
                ):
                    with contextlib.redirect_stdout(io.StringIO()):
                        with contextlib.redirect_stderr(io.StringIO()):
                            exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))

        self.assertEqual(exit_code, main.EXIT_NO_AUTHORIZED_SOURCE)
        self.assertEqual(
            report["tracks"][0]["status"],
            TrackStatus.NO_AUTHORIZED_SOURCE.value,
        )

    def test_malformed_input_takes_priority_over_unmatched_tracks(self):
        youtube_candidate = candidate(
            source="youtube",
            permission=PermissionState.DENIED,
            download_url=None,
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\nmalformed line\n", encoding="utf-8")

            with patch(
                "application.default_connectors",
                return_value=[StaticConnector("youtube", [youtube_candidate])],
            ):
                with patch.object(
                    sys,
                    "argv",
                    ["main.py", str(track_list), "--output", str(output_dir)],
                ):
                    with contextlib.redirect_stdout(io.StringIO()):
                        with contextlib.redirect_stderr(io.StringIO()):
                            exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))

        self.assertEqual(exit_code, main.EXIT_INVALID_INPUT)
        self.assertEqual(report["input_errors"][0]["code"], "invalid_line")
        self.assertEqual(
            report["tracks"][0]["status"],
            TrackStatus.NO_AUTHORIZED_SOURCE.value,
        )

    def test_download_failure_takes_priority_over_malformed_input(self):
        archive_candidate = candidate(source="archive")
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\nmalformed line\n", encoding="utf-8")

            class FailingDownloader:
                def download(
                    self, selected, staging_dir, file_stem, download_options
                ):
                    raise DownloadFailure("archive", "http_error", "offline")

            with patch(
                "application.default_connectors",
                return_value=[StaticConnector("archive", [archive_candidate])],
            ):
                with patch("orchestrator.HttpDownloader", FailingDownloader):
                    with patch.object(
                        sys,
                        "argv",
                        ["main.py", str(track_list), "--output", str(output_dir)],
                    ):
                        with contextlib.redirect_stdout(io.StringIO()):
                            with contextlib.redirect_stderr(io.StringIO()):
                                exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))

        self.assertEqual(exit_code, main.EXIT_PARTIAL_FAILURE)
        self.assertEqual(report["input_errors"][0]["code"], "invalid_line")
        self.assertEqual(
            report["tracks"][0]["status"],
            TrackStatus.DOWNLOAD_ERROR.value,
        )

    def test_conversion_failure_is_reported_and_preserves_source_audio(self):
        source_candidate = candidate(source="archive")
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")

            class FakeDownloader:
                def download(
                    self, selected, staging_dir, file_stem, download_options
                ):
                    path = staging_dir / f"{file_stem}.ogg"
                    path.write_bytes(b"source audio")
                    return path

            with patch(
                "application.default_connectors",
                return_value=[StaticConnector("archive", [source_candidate])],
            ):
                with patch("orchestrator.HttpDownloader", FakeDownloader):
                    with patch(
                        "orchestrator.MediaProcessor.process",
                        side_effect=DownloadFailure(
                            "media", "media_processing_error", "invalid audio"
                        ),
                    ):
                        with patch.object(
                            sys,
                            "argv",
                            [
                                "main.py",
                                str(track_list),
                                "--output",
                                str(output_dir),
                            ],
                        ):
                            with contextlib.redirect_stdout(io.StringIO()):
                                with contextlib.redirect_stderr(io.StringIO()):
                                    exit_code = main.main()

            report = json.loads(
                (output_dir / "results.json").read_text(encoding="utf-8")
            )
            track_result = report["tracks"][0]
            preserved = Path(track_result["preserved_source_path"])
            self.assertEqual(preserved.read_bytes(), b"source audio")

        self.assertEqual(exit_code, main.EXIT_PARTIAL_FAILURE)
        self.assertEqual(
            track_result["status"],
            TrackStatus.CONVERSION_ERROR.value,
        )
        self.assertIsNone(track_result["downloaded_path"])

    def test_unmatched_youtube_authorization_is_warned_and_reported(self):
        youtube_candidate = candidate(
            source="youtube",
            title="Artist - Song",
            artist=None,
            permission=PermissionState.DENIED,
            download_url=None,
        )
        youtube_candidate.source_id = "actual-video-id"
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            stderr = io.StringIO()

            with patch(
                "application.default_connectors",
                return_value=[StaticConnector("youtube", [youtube_candidate])],
            ):
                with patch.object(
                    sys,
                    "argv",
                    [
                        "main.py",
                        str(track_list),
                        "--output",
                        str(output_dir),
                        "--authorize-youtube",
                        "typo-video-id",
                    ],
                ):
                    with contextlib.redirect_stdout(io.StringIO()):
                        with contextlib.redirect_stderr(stderr):
                            exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))

        self.assertEqual(exit_code, main.EXIT_NO_AUTHORIZED_SOURCE)
        self.assertEqual(
            report["authorization_warnings"][0]["code"],
            "youtube_authorization_target_not_found",
        )
        self.assertIn("typo-video-id", stderr.getvalue())
        self.assertIsNone(youtube_candidate.download_authorization)

    def test_incomplete_search_is_reported_as_partial_failure(self):
        unknown_candidate = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            connectors = [
                StaticConnector("youtube", [unknown_candidate]),
                StaticConnector(
                    "archive",
                    error=SourceError("archive", "network_error", "offline"),
                ),
            ]

            with patch("application.default_connectors", return_value=connectors):
                with patch.object(
                    sys,
                    "argv",
                    ["main.py", str(track_list), "--output", str(output_dir)],
                ):
                    with contextlib.redirect_stdout(io.StringIO()):
                        with contextlib.redirect_stderr(io.StringIO()):
                            exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))
            self.assertEqual(exit_code, main.EXIT_PARTIAL_FAILURE)
            self.assertTrue(report["tracks"][0]["search_incomplete"])

    def test_source_error_does_not_hide_successful_download_but_sets_partial_exit(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            connectors = [
                StaticConnector(
                    "jamendo",
                    error=SourceError("jamendo", "network_error", "offline"),
                ),
                StaticConnector("archive", [candidate()]),
            ]

            class FakeDownloader:
                def download(
                    self, selected, output_dir, file_stem, download_options=None
                ):
                    path = output_dir / f"{file_stem}.mp3"
                    path.write_bytes(b"audio bytes")
                    return path

            with patch("application.default_connectors", return_value=connectors):
                with patch(
                    "orchestrator.HttpDownloader",
                    FakeDownloader,
                ):
                    with patch.object(
                        sys,
                        "argv",
                        ["main.py", str(track_list), "--output", str(output_dir)],
                    ):
                        with contextlib.redirect_stdout(io.StringIO()):
                            exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))
            self.assertEqual(exit_code, main.EXIT_PARTIAL_FAILURE)
            self.assertEqual(report["tracks"][0]["status"], "downloaded")
            self.assertEqual(
                report["tracks"][0]["source_errors"][0]["code"],
                "network_error",
            )

    def test_report_preserves_each_track_result_metadata_and_source_errors(self):
        youtube_candidate = candidate(
            source="youtube",
            title="Artist - Second Song",
            artist=None,
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        youtube_candidate.source_id = "video-two"
        youtube_candidate.page_url = "https://www.youtube.com/watch?v=video-two"
        youtube_candidate.creator = "Artist Channel"
        youtube_candidate.attribution = "Artist Channel, CC BY"
        youtube_candidate.duration_seconds = 137
        youtube_candidate.permission = DownloadPermission(
            PermissionState.UNKNOWN,
            "Permission not established",
            license_name="CC BY 4.0",
            license_url="https://creativecommons.org/licenses/by/4.0/",
            evidence_url="https://example.test/license",
        )
        archive_candidate = candidate(
            source="archive",
            title="First Song",
            artist="Artist",
        )
        tracks = [
            TrackRequest("Artist", "First Song", 1),
            TrackRequest("Artist", "Second Song", 2),
        ]
        archive_searches = []

        class YoutubeConnector:
            name = "youtube"

            def search(self, request):
                if request.title == "First Song":
                    return []
                raise SourceError(
                    "youtube",
                    "access_restricted",
                    "Search result access is restricted",
                    candidates=[youtube_candidate],
                )

        class ArchiveConnector:
            name = "archive"

            def search(self, request):
                archive_searches.append(request.title)
                return [archive_candidate] if request.title == "First Song" else []

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", FakeDownloader):
                outcomes = run_batch(
                    tracks,
                    [ArchiveConnector(), YoutubeConnector()],
                    Path(temporary_directory),
                )

        report = report_dict(
            outcomes,
            [{"line_number": 3, "code": "invalid_line"}],
            [{"code": "authorization_warning", "video_id": "unmatched"}],
        )
        first, second = report["tracks"]

        self.assertEqual(archive_searches, ["First Song"])
        self.assertEqual(
            [track["request"]["title"] for track in report["tracks"]],
            ["First Song", "Second Song"],
        )
        self.assertEqual(first["status"], TrackStatus.DOWNLOADED.value)
        self.assertEqual(first["candidates"][0]["source"], "archive")
        self.assertEqual(second["status"], TrackStatus.SOURCE_ERROR.value)
        self.assertEqual(
            second["source_errors"][0]["code"],
            "access_restricted",
        )
        candidate_report = second["candidates"][0]
        self.assertEqual(candidate_report["source_id"], "video-two")
        self.assertEqual(candidate_report["creator"], "Artist Channel")
        self.assertEqual(candidate_report["attribution"], "Artist Channel, CC BY")
        self.assertEqual(candidate_report["duration_seconds"], 137)
        self.assertEqual(
            candidate_report["permission"]["license_name"],
            "CC BY 4.0",
        )
        self.assertEqual(report["input_errors"][0]["code"], "invalid_line")
        self.assertEqual(
            report["authorization_warnings"][0]["video_id"],
            "unmatched",
        )

    def test_missing_optional_jamendo_credentials_do_not_block_other_sources(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            connectors = [
                StaticConnector(
                    "jamendo",
                    error=SourceError(
                        "jamendo", "missing_credentials", "JAMENDO_CLIENT_ID is not set"
                    ),
                ),
                StaticConnector("archive", [candidate(source="archive")]),
            ]

            class FakeDownloader:
                def download(
                    self, selected, output_dir, file_stem, download_options=None
                ):
                    path = output_dir / f"{file_stem}.mp3"
                    path.write_bytes(b"audio bytes")
                    return path

            with patch("application.default_connectors", return_value=connectors):
                with patch("orchestrator.HttpDownloader", FakeDownloader):
                    with patch.object(
                        sys,
                        "argv",
                        ["main.py", str(track_list), "--output", str(output_dir)],
                    ):
                        with contextlib.redirect_stdout(io.StringIO()):
                            exit_code = main.main()

            self.assertEqual(exit_code, main.EXIT_OK)

    def test_best_unavailable_youtube_result_is_printed_when_other_source_downloads(self):
        youtube_candidate = candidate(
            source="youtube",
            title="Artist - Song",
            artist=None,
            permission=PermissionState.DENIED,
            download_url=None,
        )
        jamendo_candidate = candidate(source="jamendo", title="Song", artist="Artist")
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")

            class FakeDownloader:
                def download(
                    self, selected, output_dir, file_stem, download_options=None
                ):
                    path = output_dir / f"{file_stem}.mp3"
                    path.write_bytes(b"audio bytes")
                    return path

            with patch(
                "application.default_connectors",
                return_value=[
                    StaticConnector("youtube", [youtube_candidate]),
                    StaticConnector("jamendo", [jamendo_candidate]),
                ],
            ):
                with patch("orchestrator.HttpDownloader", FakeDownloader):
                    with patch.object(
                        sys,
                        "argv",
                        ["main.py", str(track_list), "--output", str(output_dir)],
                    ):
                        stdout = io.StringIO()
                        with contextlib.redirect_stdout(stdout):
                            exit_code = main.main()

            self.assertEqual(exit_code, main.EXIT_OK)
            self.assertIn("Meilleur résultat non choisi : Artist - Song", stdout.getvalue())

    def test_filename_is_sanitized_and_disambiguated_by_line(self):
        request = TrackRequest("A/B", "Song: One?", 7)
        name = make_file_stem(request)

        self.assertEqual(name, "07 - A_B - Song_ One_")

if __name__ == "__main__":
    unittest.main()
