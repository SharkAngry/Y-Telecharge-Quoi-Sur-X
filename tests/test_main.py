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
    Candidate,
    DownloadPermission,
    PermissionState,
    TrackRequest,
    TrackStatus,
)
from orchestrator import make_file_stem, run_batch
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

    def test_no_authorized_candidate_is_reported_and_preserved(self):
        youtube_candidate = candidate(
            source="youtube",
            title="Artist - Song official audio",
            artist=None,
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            connector = StaticConnector("youtube", [youtube_candidate])

            with patch.object(main, "default_connectors", return_value=[connector]):
                with patch.object(
                    sys,
                    "argv",
                    ["main.py", str(track_list), "--output", str(output_dir)],
                ):
                    with contextlib.redirect_stdout(io.StringIO()):
                        exit_code = main.main()

            report = json.loads((output_dir / "results.json").read_text(encoding="utf-8"))
            self.assertEqual(exit_code, main.EXIT_NO_AUTHORIZED_SOURCE)
            self.assertEqual(report["tracks"][0]["status"], "no_authorized_source")
            self.assertEqual(report["tracks"][0]["candidates"][0]["source"], "youtube")
            self.assertEqual(
                report["tracks"][0]["candidates"][0]["permission"]["state"],
                "unknown",
            )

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

            with patch.object(main, "default_connectors", return_value=connectors):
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
                def download(self, selected, output_dir, file_stem):
                    return output_dir / f"{file_stem}.mp3"

            with patch.object(main, "default_connectors", return_value=connectors):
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

    def test_missing_optional_youtube_key_does_not_block_other_sources(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")
            connectors = [
                StaticConnector(
                    "youtube",
                    error=SourceError(
                        "youtube", "missing_credentials", "YOUTUBE_API_KEY is not set"
                    ),
                ),
                StaticConnector("jamendo", [candidate()]),
            ]

            class FakeDownloader:
                def download(self, selected, output_dir, file_stem):
                    return output_dir / f"{file_stem}.mp3"

            with patch.object(main, "default_connectors", return_value=connectors):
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
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        jamendo_candidate = candidate(source="jamendo", title="Song", artist="Artist")
        with tempfile.TemporaryDirectory() as temporary_directory:
            track_list = Path(temporary_directory) / "tracks.txt"
            output_dir = Path(temporary_directory) / "music"
            track_list.write_text("Artist\tSong\n", encoding="utf-8")

            class FakeDownloader:
                def download(self, selected, output_dir, file_stem):
                    return output_dir / f"{file_stem}.mp3"

            with patch.object(
                main,
                "default_connectors",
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
    def test_authorized_candidate_wins_over_better_unavailable_result(self):
        unavailable = candidate(
            source="youtube",
            title="Artist - Song",
            artist=None,
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        authorized = candidate(source="jamendo", title="Song", artist="Artist")
        request = TrackRequest("Artist", "Song", 1)

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem):
                self.selected = selected
                return output_dir / f"{file_stem}.mp3"

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", FakeDownloader):
                outcomes = run_batch(
                    [request],
                    [
                        StaticConnector("youtube", [unavailable]),
                        StaticConnector("jamendo", [authorized]),
                    ],
                    Path(temporary_directory),
                )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
        self.assertEqual(outcomes[0].selected_candidate.source, "jamendo")
        self.assertEqual(len(outcomes[0].candidates), 2)

    def test_failed_authorized_download_falls_back_to_next_source(self):
        primary = candidate(source="jamendo", title="Song", artist="Artist")
        fallback = candidate(source="archive", title="Song", artist="Artist")
        request = TrackRequest("Artist", "Song", 1)

        class FallbackDownloader:
            def download(self, selected, output_dir, file_stem):
                if selected.source == "jamendo":
                    raise DownloadFailure("jamendo", "http_error", "download denied")
                return output_dir / f"{file_stem}.mp3"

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
        self.assertEqual(outcomes[0].failures[0].code, "http_error")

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
            def download(self, selected, output_dir, file_stem):
                return output_dir / f"{file_stem}.mp3"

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
            outcomes = run_batch(
                [request],
                [StaticConnector("source", [unknown])],
                Path(temporary_directory),
            )

        self.assertEqual(outcomes[0].status, TrackStatus.NO_AUTHORIZED_SOURCE)
        self.assertIsNone(outcomes[0].downloaded_path)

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
