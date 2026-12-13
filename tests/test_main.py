import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import main
from downloaders import DownloadFailure
from models import (
    AuthorizationBasis,
    Candidate,
    DownloadOptions,
    DownloadPermission,
    PermissionState,
    TrackRequest,
    TrackStatus,
)
from orchestrator import make_file_stem, report_dict, run_batch
from orchestrator import match_scores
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


class OrchestratorTests(unittest.TestCase):
    def test_youtube_attestation_authorizes_exact_id_without_changing_source_permission(self):
        track = TrackRequest("Artist", "Song", 1)
        match = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        match.source_id = "video-id"
        match.page_url = "https://www.youtube.com/watch?v=video-id"

        class FakeYtDlpDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                path = output_dir / f"{file_stem}.webm"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.YtDlpDownloader", FakeYtDlpDownloader):
                outcomes = run_batch(
                    [track],
                    [StaticConnector("youtube", [match])],
                    Path(temporary_directory),
                    authorized_youtube_ids={"video-id"},
                )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertEqual(match.permission.state, PermissionState.UNKNOWN)
        self.assertEqual(
            match.download_authorization.basis,
            AuthorizationBasis.USER_ATTESTATION,
        )
        candidate_report = report_dict(outcomes, [])["tracks"][0]["candidates"][0]
        self.assertEqual(candidate_report["permission"]["state"], "unknown")
        self.assertEqual(
            candidate_report["download_authorization"]["basis"],
            "user_attestation",
        )

    def test_user_attestation_does_not_override_explicit_denial(self):
        track = TrackRequest("Artist", "Song", 1)
        match = candidate(
            source="youtube",
            permission=PermissionState.DENIED,
            download_url=None,
        )
        match.source_id = "video-id"

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.YtDlpDownloader") as ytdlp_downloader:
                outcomes = run_batch(
                    [track],
                    [StaticConnector("youtube", [match])],
                    Path(temporary_directory),
                    authorized_youtube_ids={"video-id"},
                )

        self.assertEqual(outcomes[0].status, TrackStatus.NO_AUTHORIZED_SOURCE)
        self.assertIsNone(match.download_authorization)
        ytdlp_downloader.assert_not_called()

    def test_video_mode_tries_youtube_but_never_uses_non_youtube_downloaders(self):
        track = TrackRequest("Artist", "Song", 1)
        youtube_match = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        archive_match = candidate(source="archive")
        options = DownloadOptions.from_values("video")
        events = []

        class RecordingConnector(StaticConnector):
            def search(self, request):
                events.append(f"search:{self.name}")
                return super().search(request)

        youtube = RecordingConnector("youtube", [youtube_match])
        archive = RecordingConnector("archive", [archive_match])

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader") as http_downloader:
                with patch("orchestrator.YtDlpDownloader") as ytdlp_downloader:
                    ytdlp_downloader.return_value.download.side_effect = DownloadFailure(
                        "youtube", "network_error", "offline"
                    )
                    outcomes = run_batch(
                        [track],
                        [archive, youtube],
                        Path(temporary_directory),
                        options,
                    )

        self.assertEqual(events, ["search:youtube"])
        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOAD_ERROR)
        self.assertEqual(outcomes[0].candidates, [youtube_match])
        self.assertEqual(outcomes[0].download_options.output_format.value, "mp4")
        self.assertEqual(youtube_match.permission.state, PermissionState.UNKNOWN)
        ytdlp_downloader.return_value.download.assert_called_once()
        http_downloader.assert_not_called()

    def test_explicit_audio_format_is_passed_through_ytdlp_and_media_processing(self):
        track = TrackRequest("Artist", "Song", 1)
        match = candidate(source="youtube")
        options = DownloadOptions.from_values("audio", "mp3")
        received_options = []

        class FakeYtDlpDownloader:
            def download(
                self, selected, output_dir, file_stem, download_options
            ):
                received_options.append(download_options)
                path = output_dir / f"{file_stem}.webm"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch(
                "orchestrator.YtDlpDownloader",
                FakeYtDlpDownloader,
            ):
                with patch(
                    "orchestrator.MediaProcessor.process",
                    return_value=Path(temporary_directory) / "song.mp3",
                ) as process_media:
                    outcomes = run_batch(
                        [track],
                        [StaticConnector("youtube", [match])],
                        Path(temporary_directory),
                        options,
                        authorized_youtube_ids={"123"},
                    )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertEqual(received_options, [options])
        self.assertEqual(process_media.call_args.args[3], options)

    def test_audio_options_reach_downloader_and_are_written_to_report(self):
        track = TrackRequest("Artist", "Song", 1)
        match = candidate(source="archive")
        options = DownloadOptions.from_values("audio", "mp3")
        received_options = []

        class CapturingDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                received_options.append(download_options)
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", CapturingDownloader):
                outcomes = run_batch(
                    [track],
                    [StaticConnector("archive", [match])],
                    Path(temporary_directory),
                    options,
                )

        self.assertEqual(received_options, [options])
        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertEqual(
            report_dict(outcomes, [])["tracks"][0]["download_options"],
            {"mode": "audio", "output_format": "mp3"},
        )

    def test_authorized_candidate_wins_over_better_unavailable_result(self):
        unavailable = candidate(
            source="youtube",
            title="Artist - Song",
            artist=None,
            permission=PermissionState.DENIED,
            download_url=None,
        )
        authorized = candidate(source="jamendo", title="Song", artist="Artist")
        request = TrackRequest("Artist", "Song", 1)
        events = []

        class RecordingConnector(StaticConnector):
            def search(self, request):
                events.append(f"search:{self.name}")
                return super().search(request)

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options=None):
                events.append(f"download:{selected.source}")
                self.selected = selected
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", FakeDownloader):
                outcomes = run_batch(
                    [request],
                    [
                        RecordingConnector("youtube", [unavailable]),
                        RecordingConnector("jamendo", [authorized]),
                    ],
                    Path(temporary_directory),
                )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertEqual(outcomes[0].selected_candidate.source, "jamendo")
        self.assertEqual(len(outcomes[0].candidates), 2)
        self.assertEqual(
            events,
            ["search:youtube", "search:jamendo", "download:jamendo"],
        )

    def test_youtube_download_is_attempted_before_searching_other_audio_sources(self):
        youtube_candidate = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        youtube_candidate.source_id = "video-id"
        youtube_candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        archive_candidate = candidate(source="archive")
        request = TrackRequest("Artist", "Song", 1)
        events = []

        class RecordingConnector(StaticConnector):
            def search(self, request):
                events.append(f"search:{self.name}")
                return super().search(request)

        class FakeYtDlpDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                events.append(f"download:{selected.source}")
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.YtDlpDownloader", FakeYtDlpDownloader):
                with patch(
                    "orchestrator.MediaProcessor.process",
                    return_value=Path(temporary_directory) / "result.mp3",
                ):
                    outcomes = run_batch(
                        [request],
                        [
                            RecordingConnector("archive", [archive_candidate]),
                            RecordingConnector("youtube", [youtube_candidate]),
                        ],
                        Path(temporary_directory),
                        authorized_youtube_ids={"video-id"},
                    )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertEqual(outcomes[0].selected_candidate.source, "youtube")
        self.assertEqual(events, ["search:youtube", "download:youtube"])

    def test_audio_falls_back_to_next_source_after_youtube_download_failure(self):
        youtube_candidate = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        youtube_candidate.source_id = "video-id"
        youtube_candidate.page_url = "https://www.youtube.com/watch?v=video-id"
        archive_candidate = candidate(source="archive")
        request = TrackRequest("Artist", "Song", 1)
        events = []

        class RecordingConnector(StaticConnector):
            def search(self, request):
                events.append(f"search:{self.name}")
                return super().search(request)

        class FailingYtDlpDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                events.append(f"download:{selected.source}")
                raise DownloadFailure("youtube", "technical_error", "temporary failure")

        class FakeHttpDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                events.append(f"download:{selected.source}")
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.YtDlpDownloader", FailingYtDlpDownloader):
                with patch("orchestrator.HttpDownloader", FakeHttpDownloader):
                    with patch(
                        "orchestrator.MediaProcessor.process",
                        return_value=Path(temporary_directory) / "result.mp3",
                    ):
                        outcomes = run_batch(
                            [request],
                            [
                                RecordingConnector("archive", [archive_candidate]),
                                RecordingConnector("youtube", [youtube_candidate]),
                            ],
                            Path(temporary_directory),
                            authorized_youtube_ids={"video-id"},
                        )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertEqual(outcomes[0].selected_candidate.source, "archive")
        self.assertEqual(
            events,
            [
                "search:youtube",
                "download:youtube",
                "search:archive",
                "download:archive",
            ],
        )

    def test_failed_authorized_download_falls_back_to_next_source(self):
        primary = candidate(source="jamendo", title="Song", artist="Artist")
        fallback = candidate(source="archive", title="Song", artist="Artist")
        request = TrackRequest("Artist", "Song", 1)

        class FallbackDownloader:
            def download(self, selected, output_dir, file_stem, download_options=None):
                if selected.source == "jamendo":
                    raise DownloadFailure(
                        "jamendo", "content_unavailable", "file no longer available"
                    )
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", FallbackDownloader):
                outcomes = run_batch(
                    [request],
                    [
                        StaticConnector("jamendo", [primary]),
                        StaticConnector("archive", [fallback]),
                    ],
                    Path(temporary_directory),
                )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertEqual(outcomes[0].selected_candidate.source, "archive")
        self.assertEqual(outcomes[0].failures[0].code, "content_unavailable")

    def test_access_restriction_does_not_fall_back_to_another_source(self):
        youtube = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        youtube.source_id = "video-id"
        youtube.page_url = "https://www.youtube.com/watch?v=video-id"
        archive = candidate(source="archive")
        request = TrackRequest("Artist", "Song", 1)
        events = []

        class RecordingConnector(StaticConnector):
            def search(self, request):
                events.append(f"search:{self.name}")
                return super().search(request)

        class RestrictedYtDlpDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                events.append(f"download:{selected.source}")
                raise DownloadFailure(
                    "youtube", "access_restricted", "YouTube denied access"
                )

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch(
                "orchestrator.YtDlpDownloader", RestrictedYtDlpDownloader
            ):
                outcomes = run_batch(
                    [request],
                    [
                        RecordingConnector("archive", [archive]),
                        RecordingConnector("youtube", [youtube]),
                    ],
                    Path(temporary_directory),
                    authorized_youtube_ids={"video-id"},
                )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOAD_ERROR)
        self.assertEqual(outcomes[0].failures[0].code, "access_restricted")
        self.assertEqual(events, ["search:youtube", "download:youtube"])

    def test_terminal_youtube_search_errors_do_not_fall_back(self):
        for error_code in ("access_restricted", "missing_dependency"):
            with self.subTest(error_code=error_code):
                events = []

                class RecordingConnector(StaticConnector):
                    def search(self, request):
                        events.append(f"search:{self.name}")
                        return super().search(request)

                youtube = RecordingConnector(
                    "youtube",
                    error=SourceError("youtube", error_code, "terminal source error"),
                )
                archive = RecordingConnector("archive", [candidate(source="archive")])

                with tempfile.TemporaryDirectory() as temporary_directory:
                    outcomes = run_batch(
                        [TrackRequest("Artist", "Song", 1)],
                        [archive, youtube],
                        Path(temporary_directory),
                    )

                self.assertEqual(outcomes[0].status, TrackStatus.SOURCE_ERROR)
                self.assertEqual(outcomes[0].failures[0].code, error_code)
                self.assertEqual(events, ["search:youtube"])

    def test_yt_dlp_io_error_does_not_fall_back_to_another_source(self):
        youtube = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        youtube.source_id = "video-id"
        youtube.page_url = "https://www.youtube.com/watch?v=video-id"
        archive = candidate(source="archive", title="Song", artist="Artist")
        request = TrackRequest("Artist", "Song", 1)
        events = []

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
                events.append("download:youtube")
                raise OSError("temporary storage failure")

        class RecordingConnector(StaticConnector):
            def search(self, request):
                events.append(f"search:{self.name}")
                return super().search(request)

        class FakeHttpDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                events.append(f"download:{selected.source}")
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                with patch("orchestrator.HttpDownloader", FakeHttpDownloader):
                    outcomes = run_batch(
                        [request],
                        [
                            RecordingConnector("youtube", [youtube]),
                            RecordingConnector("archive", [archive]),
                        ],
                        Path(temporary_directory),
                        authorized_youtube_ids={"video-id"},
                    )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOAD_ERROR)
        self.assertEqual(outcomes[0].selected_candidate.source, "youtube")
        self.assertEqual(outcomes[0].failures[0].code, "download_io_error")
        self.assertEqual(events, ["search:youtube", "download:youtube"])

    def test_programming_error_from_downloader_is_not_converted_to_candidate_failure(self):
        youtube = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        youtube.source_id = "video-id"
        youtube.page_url = "https://www.youtube.com/watch?v=video-id"
        events = []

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
                events.append("download:youtube")
                raise TypeError("programming error")

        class RecordingConnector(StaticConnector):
            def search(self, request):
                events.append(f"search:{self.name}")
                return super().search(request)

        fake_ytdlp = types.SimpleNamespace(
            YoutubeDL=FakeYoutubeDL,
            utils=types.SimpleNamespace(DownloadError=FakeDownloadError),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("downloaders.load_yt_dlp", return_value=fake_ytdlp):
                with self.assertRaisesRegex(TypeError, "programming error"):
                    run_batch(
                        [TrackRequest("Artist", "Song", 1)],
                        [
                            RecordingConnector("youtube", [youtube]),
                            RecordingConnector("archive", [candidate(source="archive")]),
                        ],
                        Path(temporary_directory),
                        authorized_youtube_ids={"video-id"},
                    )
        self.assertEqual(events, ["search:youtube", "download:youtube"])

    def test_global_media_processing_failure_does_not_fall_back(self):
        primary = candidate(source="jamendo", title="Song", artist="Artist")
        fallback = candidate(source="archive", title="Song", artist="Artist")
        request = TrackRequest("Artist", "Song", 1)
        events = []

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options=None):
                events.append(f"download:{selected.source}")
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        class FailingProcessor:
            def process(self, source_path, output_dir, file_stem, download_options):
                raise DownloadFailure(
                    "media", "missing_dependency", "FFmpeg is missing"
                )

        class RecordingConnector(StaticConnector):
            def search(self, request):
                events.append(f"search:{self.name}")
                return super().search(request)

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", FakeDownloader):
                with patch("orchestrator.MediaProcessor", FailingProcessor):
                    outcomes = run_batch(
                        [request],
                        [
                            RecordingConnector("jamendo", [primary]),
                            RecordingConnector("archive", [fallback]),
                        ],
                        Path(temporary_directory),
                        DownloadOptions.from_values("audio", "flac"),
                    )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOAD_ERROR)
        self.assertEqual(outcomes[0].selected_candidate.source, "jamendo")
        self.assertEqual(outcomes[0].failures[0].code, "missing_dependency")
        self.assertEqual(events, ["search:jamendo", "download:jamendo"])

    def test_source_error_does_not_stop_other_connectors_or_tracks(self):
        requests = [
            TrackRequest("Artist", "First", 1),
            TrackRequest("Artist", "Second", 2),
        ]

        class SometimesUnavailable:
            name = "jamendo"

            def search(self, request):
                if request.title == "First":
                    raise SourceError(self.name, "network_error", "offline")
                return []

        class MatchingConnector:
            name = "archive"

            def search(self, request):
                return [candidate(title=request.title)]

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options=None):
                path = output_dir / f"{file_stem}.mp3"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", FakeDownloader):
                outcomes = run_batch(
                    requests,
                    [SometimesUnavailable(), MatchingConnector()],
                    Path(temporary_directory),
                )

        self.assertEqual([outcome.status for outcome in outcomes], [TrackStatus.DOWNLOADED] * 2)
        self.assertEqual(outcomes[0].failures[0].code, "network_error")

    def test_unknown_permission_is_rejected_before_downloader_runs(self):
        unknown = candidate(permission=PermissionState.UNKNOWN)
        request = TrackRequest("Artist", "Song", 1)

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader") as http_downloader:
                outcomes = run_batch(
                    [request],
                    [StaticConnector("source", [unknown])],
                    Path(temporary_directory),
                )

        self.assertEqual(outcomes[0].status, TrackStatus.NO_AUTHORIZED_SOURCE)
        self.assertIsNone(outcomes[0].downloaded_path)
        http_downloader.assert_not_called()

    def test_youtube_unknown_permission_downloads_without_attestation(self):
        track = TrackRequest("Artist", "Song", 1)
        match = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        match.source_id = "video-id"
        match.page_url = "https://www.youtube.com/watch?v=video-id"

        class FakeYtDlpDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                path = output_dir / f"{file_stem}.webm"
                path.write_bytes(b"audio bytes")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.YtDlpDownloader", FakeYtDlpDownloader):
                outcomes = run_batch(
                    [track],
                    [StaticConnector("youtube", [match])],
                    Path(temporary_directory),
                )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertIsNone(match.download_authorization)
        self.assertEqual(match.permission.state, PermissionState.UNKNOWN)
        candidate_report = report_dict(outcomes, [])["tracks"][0]["selected_candidate"]
        self.assertEqual(candidate_report["permission"]["state"], "unknown")
        self.assertIsNone(candidate_report["download_authorization"])

    def test_similar_but_different_title_is_not_downloaded(self):
        near_match = candidate(title="Songwriter")
        request = TrackRequest("Artist", "Song", 1)

        with tempfile.TemporaryDirectory() as temporary_directory:
            outcomes = run_batch(
                [request],
                [StaticConnector("jamendo", [near_match])],
                Path(temporary_directory),
            )

        self.assertEqual(outcomes[0].status, TrackStatus.NO_CONFIDENT_MATCH)

    def test_unrequested_live_or_remix_version_is_not_downloaded(self):
        alternate_version = candidate(title="Song Live")
        request = TrackRequest("Artist", "Song", 1)

        with tempfile.TemporaryDirectory() as temporary_directory:
            outcomes = run_batch(
                [request],
                [StaticConnector("jamendo", [alternate_version])],
                Path(temporary_directory),
            )

        self.assertEqual(outcomes[0].status, TrackStatus.NO_CONFIDENT_MATCH)

    def test_matching_normalizes_accents_and_preserves_non_latin_names(self):
        accented = candidate(title="Háló", artist="Beyoncé")
        cyrillic = candidate(title="Песня", artist="Артист")

        self.assertEqual(
            match_scores(TrackRequest("Beyonce", "Halo", 1), accented),
            (1.0, 1.0, 1.0),
        )
        self.assertEqual(
            match_scores(TrackRequest("Артист", "Песня", 2), cyrillic),
            (1.0, 1.0, 1.0),
        )


if __name__ == "__main__":
    unittest.main()
