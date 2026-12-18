import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from downloaders import DownloadFailure
from media_processing import MediaProcessor
from models import (
    AuthorizationBasis,
    AudioQuality,
    AudioQualitySelection,
    AudioQualitySelectionStatus,
    Candidate,
    DownloadOptions,
    DownloadPermission,
    PermissionState,
    TrackRequest,
    TrackStatus,
)
from orchestrator import make_file_stem, match_scores, report_dict, run_batch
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


class OrchestratorTests(unittest.TestCase):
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

    def test_audio_conversion_uses_next_available_name_on_collisions(self):
        request = TrackRequest("Artist", "Song", 1)
        file_stem = make_file_stem(request)
        downloaded_stems = []

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                downloaded_stems.append(file_stem)
                path = output_dir / f"{file_stem}.ogg"
                path.write_bytes(b"source audio")
                return path

        def fake_process(processor, source_path, output_dir, file_stem, options):
            output_path = output_dir / f"{file_stem}.mp3"
            if output_path.exists():
                raise DownloadFailure(
                    "media", "file_exists", "Refusing to overwrite existing file."
                )
            output_path.write_bytes(b"converted audio")
            return output_path

        with tempfile.TemporaryDirectory() as temporary_directory:
            output_dir = Path(temporary_directory)
            existing_paths = [
                output_dir / f"{file_stem}.mp3",
                output_dir / f"{file_stem} (2).mp3",
            ]
            for path in existing_paths:
                path.write_bytes(b"existing audio")

            with patch("orchestrator.HttpDownloader", FakeDownloader):
                with patch("orchestrator.MediaProcessor.process", new=fake_process):
                    outcomes = run_batch(
                        [request],
                        [StaticConnector("archive", [candidate()])],
                        output_dir,
                    )

            self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
            self.assertEqual(downloaded_stems, [f"{file_stem} (3)"])
            self.assertEqual(
                [path.read_bytes() for path in existing_paths],
                [b"existing audio", b"existing audio"],
            )
            self.assertEqual(
                (output_dir / f"{file_stem} (3).mp3").read_bytes(),
                b"converted audio",
            )

        self.assertEqual(
            Path(outcomes[0].downloaded_path).name,
            f"{file_stem} (3).mp3",
        )

    def test_video_conversion_uses_next_available_name_on_collisions(self):
        request = TrackRequest("Artist", "Song", 1)
        file_stem = make_file_stem(request)
        youtube_match = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        downloaded_stems = []

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                downloaded_stems.append(file_stem)
                path = output_dir / f"{file_stem}.mp4"
                path.write_bytes(b"source video")
                return path

        def fake_process(processor, source_path, output_dir, file_stem, options):
            output_path = output_dir / f"{file_stem}.mp4"
            if output_path.exists():
                raise DownloadFailure(
                    "media", "file_exists", "Refusing to overwrite existing file."
                )
            output_path.write_bytes(b"converted video")
            return output_path

        with tempfile.TemporaryDirectory() as temporary_directory:
            output_dir = Path(temporary_directory)
            existing_path = output_dir / f"{file_stem}.mp4"
            existing_path.write_bytes(b"existing video")

            with patch("orchestrator.YtDlpDownloader", FakeDownloader):
                with patch("orchestrator.MediaProcessor.process", new=fake_process):
                    outcomes = run_batch(
                        [request],
                        [StaticConnector("youtube", [youtube_match])],
                        output_dir,
                        DownloadOptions.from_values("video"),
                    )

            self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
            self.assertEqual(downloaded_stems, [f"{file_stem} (2)"])
            self.assertEqual(existing_path.read_bytes(), b"existing video")
            self.assertEqual(
                (output_dir / f"{file_stem} (2).mp4").read_bytes(),
                b"converted video",
            )

        self.assertEqual(
            Path(outcomes[0].downloaded_path).name,
            f"{file_stem} (2).mp4",
        )

    def test_video_webm_name_is_selected_before_download(self):
        request = TrackRequest("Artist", "Song", 1)
        file_stem = make_file_stem(request)
        youtube_match = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        downloaded_stems = []

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                downloaded_stems.append(file_stem)
                path = output_dir / f"{file_stem}.webm"
                path.write_bytes(b"source video")
                return path

        def fake_process(processor, source_path, output_dir, file_stem, options):
            output_path = output_dir / f"{file_stem}.webm"
            if output_path.exists():
                raise DownloadFailure(
                    "media", "file_exists", "Refusing to overwrite existing file."
                )
            output_path.write_bytes(b"converted video")
            return output_path

        with tempfile.TemporaryDirectory() as temporary_directory:
            output_dir = Path(temporary_directory)
            existing_path = output_dir / f"{file_stem}.webm"
            existing_path.write_bytes(b"existing video")

            with patch("orchestrator.YtDlpDownloader", FakeDownloader):
                with patch("orchestrator.MediaProcessor.process", new=fake_process):
                    outcomes = run_batch(
                        [request],
                        [StaticConnector("youtube", [youtube_match])],
                        output_dir,
                        DownloadOptions.from_values("video", "webm"),
                    )

            self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
            self.assertEqual(downloaded_stems, [f"{file_stem} (2)"])
            self.assertEqual(existing_path.read_bytes(), b"existing video")
            self.assertEqual(
                (output_dir / f"{file_stem} (2).webm").read_bytes(),
                b"converted video",
            )

    def test_concurrent_publication_collision_uses_next_name_without_overwriting(self):
        request = TrackRequest("Artist", "Song", 1)
        file_stem = make_file_stem(request)
        youtube_match = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        downloaded_stems = []
        publication_paths = []

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                downloaded_stems.append(file_stem)
                path = output_dir / f"{file_stem}.mp4"
                path.write_bytes(b"source video")
                return path

        real_link = os.link
        collision_path = None

        def publish_with_concurrent_collision(source_path, output_path):
            output_path = Path(output_path)
            publication_paths.append(output_path)
            if output_path == collision_path:
                output_path.write_bytes(b"concurrent video")
            return real_link(source_path, output_path)

        with tempfile.TemporaryDirectory() as temporary_directory:
            output_dir = Path(temporary_directory)
            collision_path = output_dir / f"{file_stem}.mp4"

            with patch("orchestrator.YtDlpDownloader", FakeDownloader):
                with patch(
                    "orchestrator.os.link",
                    side_effect=publish_with_concurrent_collision,
                ):
                    outcomes = run_batch(
                        [request],
                        [StaticConnector("youtube", [youtube_match])],
                        output_dir,
                        DownloadOptions.from_values("video"),
                    )

            alternate_path = output_dir / f"{file_stem} (2).mp4"
            self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOADED)
            self.assertEqual(downloaded_stems, [file_stem])
            self.assertEqual(
                publication_paths,
                [collision_path, alternate_path],
            )
            self.assertEqual(collision_path.read_bytes(), b"concurrent video")
            self.assertEqual(alternate_path.read_bytes(), b"source video")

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
            {"mode": "audio", "output_format": "mp3", "quality": None},
        )

    def test_quality_report_marks_non_youtube_sources_unsupported(self):
        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                path = output_dir / f"{file_stem}.flac"
                path.write_bytes(b"source audio")
                return path

        for source in ("jamendo", "openverse", "internet_archive"):
            with self.subTest(source=source):
                track = TrackRequest("Artist", "Song", 1)
                match = candidate(source=source)
                with tempfile.TemporaryDirectory() as temporary_directory:
                    with patch("orchestrator.HttpDownloader", FakeDownloader):
                        outcomes = run_batch(
                            [track],
                            [StaticConnector(source, [match])],
                            Path(temporary_directory),
                            DownloadOptions.from_values(
                                "audio", quality="high"
                            ),
                        )

                quality_report = report_dict(outcomes, [])["tracks"][0][
                    "audio_quality"
                ]
                self.assertEqual(
                    quality_report["source_selection"]["status"],
                    "unsupported",
                )
                self.assertEqual(
                    quality_report["source_selection"]["requested"],
                    "high",
                )
                self.assertEqual(quality_report["mp3_encoding"]["vbr_q"], 2)

    def test_youtube_quality_selection_is_preserved_in_report(self):
        track = TrackRequest("Artist", "Song", 1)
        match = candidate(
            source="youtube",
            permission=PermissionState.UNKNOWN,
            download_url=None,
        )
        match.source_id = "video-id"
        match.page_url = "https://www.youtube.com/watch?v=video-id"
        match.audio_quality_selection = AudioQualitySelection(
            requested=AudioQuality.HIGH,
            status=AudioQualitySelectionStatus.SELECTED,
            selection_level=AudioQuality.HIGH,
            format_id="audio-256",
            abr=256,
            asr=48000,
            acodec="opus",
        )

        class FakeYtDlpDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                path = output_dir / f"{file_stem}.webm"
                path.write_bytes(b"source audio")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.YtDlpDownloader", FakeYtDlpDownloader):
                outcomes = run_batch(
                    [track],
                    [StaticConnector("youtube", [match])],
                    Path(temporary_directory),
                    DownloadOptions.from_values("audio", quality="high"),
                )

        quality_report = report_dict(outcomes, [])["tracks"][0]["audio_quality"]
        selection = quality_report["source_selection"]
        self.assertEqual(selection["requested"], "high")
        self.assertEqual(selection["selection_level"], "high")
        self.assertEqual(selection["format_id"], "audio-256")
        self.assertEqual(selection["abr"], 256)
        self.assertEqual(quality_report["mp3_encoding"]["vbr_q"], 2)

    def test_all_audio_downloads_finish_before_any_conversion(self):
        requests = [
            TrackRequest("Artist", "First", 1),
            TrackRequest("Artist", "Second", 2),
        ]
        events = []

        class MatchingConnector:
            name = "jamendo"

            def search(self, request):
                return [candidate(title=request.title)]

        class RecordingDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                events.append(f"download:{selected.title}")
                path = output_dir / f"{file_stem}.ogg"
                path.write_bytes(b"source audio")
                return path

        def recording_processor(processor, source_path, output_dir, file_stem, options):
            events.append(f"convert:{source_path.name}")
            return output_dir / f"{file_stem}.mp3"

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", RecordingDownloader):
                with patch(
                    "orchestrator.MediaProcessor.process",
                    new=recording_processor,
                ):
                    outcomes = run_batch(
                        requests,
                        [MatchingConnector()],
                        Path(temporary_directory),
                    )

        self.assertEqual(
            events,
            [
                "download:First",
                "download:Second",
                "convert:01 - Artist - First.ogg",
                "convert:02 - Artist - Second.ogg",
            ],
        )
        self.assertEqual(
            [outcome.status for outcome in outcomes],
            [TrackStatus.DOWNLOADED, TrackStatus.DOWNLOADED],
        )

    def test_audio_downloads_reserve_duplicate_output_names_before_conversion(self):
        requests = [
            TrackRequest("Artist", "Song", 1),
            TrackRequest("Artist", "Song", 1),
        ]
        downloaded_stems = []

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                downloaded_stems.append(file_stem)
                path = output_dir / f"{file_stem}.ogg"
                path.write_bytes(b"source audio")
                return path

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", FakeDownloader):
                outcomes = run_batch(
                    requests,
                    [StaticConnector("archive", [candidate()])],
                    Path(temporary_directory),
                )

        file_stem = make_file_stem(requests[0])
        self.assertEqual(
            downloaded_stems,
            [file_stem, f"{file_stem} (2)"],
        )
        self.assertEqual(
            [Path(outcome.downloaded_path).name for outcome in outcomes],
            [f"{file_stem}.mp3", f"{file_stem} (2).mp3"],
        )

    def test_conversion_failure_preserves_raw_download_and_continues_batch(self):
        requests = [
            TrackRequest("Artist", "First", 1),
            TrackRequest("Artist", "Second", 2),
        ]

        class MatchingConnector:
            name = "jamendo"

            def search(self, request):
                return [candidate(title=request.title)]

        class FakeDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                path = output_dir / f"{file_stem}.ogg"
                path.write_bytes(selected.title.encode("utf-8"))
                return path

        def partially_failing_processor(
            processor, source_path, output_dir, file_stem, options
        ):
            if "First" in file_stem:
                raise DownloadFailure(
                    "media", "media_processing_error", "invalid source audio"
                )
            return output_dir / f"{file_stem}.mp3"

        with tempfile.TemporaryDirectory() as temporary_directory:
            output_dir = Path(temporary_directory)
            with patch("orchestrator.HttpDownloader", FakeDownloader):
                with patch(
                    "orchestrator.MediaProcessor.process",
                    new=partially_failing_processor,
                ):
                    outcomes = run_batch(
                        requests,
                        [MatchingConnector()],
                        output_dir,
                    )

            preserved = Path(outcomes[0].preserved_source_path)
            self.assertEqual(preserved.read_bytes(), b"First")
            self.assertEqual(outcomes[0].status, TrackStatus.CONVERSION_ERROR)
            self.assertEqual(outcomes[1].status, TrackStatus.DOWNLOADED)

        def test_multiple_failed_sources_are_preserved_without_name_collisions(self):
            requests = [
                TrackRequest("Artist", "First", 1),
                TrackRequest("Artist", "Second", 2),
            ]

            class MatchingConnector:
                name = "jamendo"

                def search(self, request):
                    return [candidate(title=request.title)]

            class FakeDownloader:
                def download(self, selected, output_dir, file_stem, download_options):
                    path = output_dir / "source.ogg"
                    path.write_bytes(selected.title.encode("utf-8"))
                    return path

            def failing_processor(processor, source_path, output_dir, file_stem, options):
                raise DownloadFailure(
                    "media", "media_processing_error", "invalid source audio"
                )

            with tempfile.TemporaryDirectory() as temporary_directory:
                output_dir = Path(temporary_directory)
                with patch("orchestrator.HttpDownloader", FakeDownloader):
                    with patch(
                        "orchestrator.MediaProcessor.process",
                        new=failing_processor,
                    ):
                        outcomes = run_batch(
                            requests,
                            [MatchingConnector()],
                            output_dir,
                        )

                preserved_paths = [
                    Path(outcome.preserved_source_path) for outcome in outcomes
                ]
                self.assertEqual(
                    [outcome.status for outcome in outcomes],
                    [TrackStatus.CONVERSION_ERROR, TrackStatus.CONVERSION_ERROR],
                )
                self.assertEqual(
                    [path.name for path in preserved_paths],
                    ["source.ogg", "source (2).ogg"],
                )
                self.assertEqual(
                    [path.read_bytes() for path in preserved_paths],
                    [b"First", b"Second"],
                )

    def test_download_failure_does_not_prevent_later_track_from_converting(self):
        requests = [
            TrackRequest("Artist", "First", 1),
            TrackRequest("Artist", "Second", 2),
        ]
        events = []

        class MatchingConnector:
            name = "jamendo"

            def search(self, request):
                return [candidate(title=request.title)]

        class PartiallyFailingDownloader:
            def download(self, selected, output_dir, file_stem, download_options):
                events.append(f"download:{selected.title}")
                if selected.title == "First":
                    raise DownloadFailure(
                        "jamendo", "content_unavailable", "not available"
                    )
                path = output_dir / f"{file_stem}.ogg"
                path.write_bytes(b"source audio")
                return path

        def recording_processor(processor, source_path, output_dir, file_stem, options):
            events.append(f"convert:{file_stem}")
            return output_dir / f"{file_stem}.mp3"

        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch("orchestrator.HttpDownloader", PartiallyFailingDownloader):
                with patch(
                    "orchestrator.MediaProcessor.process",
                    new=recording_processor,
                ):
                    outcomes = run_batch(
                        requests,
                        [MatchingConnector()],
                        Path(temporary_directory),
                    )

        self.assertEqual(outcomes[0].status, TrackStatus.DOWNLOAD_ERROR)
        self.assertEqual(outcomes[1].status, TrackStatus.DOWNLOADED)
        self.assertEqual(
            events,
            [
                "download:First",
                "download:Second",
                "convert:02 - Artist - Second",
            ],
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
        remaining_attempts = []

        class FallbackDownloader:
            def download(self, selected, output_dir, file_stem, download_options=None):
                if selected.source == "jamendo":
                    (output_dir / "partial-download.part").write_bytes(b"partial")
                    raise DownloadFailure(
                        "jamendo", "content_unavailable", "file no longer available"
                    )
                remaining_attempts.append(
                    sorted(path.name for path in output_dir.parent.iterdir())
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
        self.assertEqual(len(remaining_attempts), 1)
        self.assertEqual(len(remaining_attempts[0]), 1)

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
                        DownloadOptions.from_values("audio"),
                    )

        self.assertEqual(outcomes[0].status, TrackStatus.CONVERSION_ERROR)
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
