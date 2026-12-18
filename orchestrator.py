import json
import os
import re
import shutil
import tempfile
import unicodedata
from dataclasses import asdict
from difflib import SequenceMatcher
from pathlib import Path

from downloaders import DownloadFailure, HttpDownloader, YtDlpDownloader
from media_processing import (
    MP3_VBR_QUALITY,
    MediaProcessor,
)
from models import (
    AuthorizationBasis,
    AudioQuality,
    AudioQualityReport,
    AudioQualitySelection,
    AudioQualitySelectionStatus,
    Candidate,
    DownloadAuthorization,
    DownloadOptions,
    MediaMode,
    PermissionState,
    SourceFailure,
    TrackOutcome,
    TrackRequest,
    TrackStatus,
)
from sources.base import SearchConnector, SourceError


MIN_MATCH_SCORE = 0.78
VERSION_MARKERS = {
    "acoustic",
    "cover",
    "demo",
    "extended",
    "instrumental",
    "karaoke",
    "live",
    "remix",
    "slowed",
    "sped up",
    "nightcore",
}


def read_track_list(path: Path) -> tuple[list[TrackRequest], list[dict]]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Unable to read track list: {exc}") from exc

    tracks = []
    errors = []
    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        fields = raw_line.split("\t")
        if len(fields) != 2 or not all(field.strip() for field in fields):
            errors.append(
                {
                    "line_number": line_number,
                    "code": "invalid_line",
                    "message": "Expected exactly two non-empty tab-separated fields: artist and title.",
                    "line": raw_line,
                }
            )
            continue
        tracks.append(
            TrackRequest(
                artist=fields[0].strip(),
                title=fields[1].strip(),
                line_number=line_number,
            )
        )
    return tracks, errors


def _run_video_batch(
    tracks: list[TrackRequest],
    connectors: list[SearchConnector],
    output_dir: Path,
    download_options: DownloadOptions = DownloadOptions(),
    authorized_youtube_ids: set[str] | None = None,
) -> list[TrackOutcome]:
    authorized_youtube_ids = authorized_youtube_ids or set()
    outcomes = []
    for request in tracks:
        outcome = TrackOutcome(request=request, download_options=download_options)
        download_failed = False
        terminal_source_error = False
        ordered_connectors = _connectors_for_mode(connectors, download_options.mode)
        for connector in ordered_connectors:
            stop_after_search_error = False
            try:
                candidates = connector.search(request)
            except SourceError as exc:
                candidates = exc.candidates
                outcome.failures.append(
                    SourceFailure(exc.source, exc.code, str(exc))
                )
                stop_after_search_error = not exc.recoverable
                terminal_source_error = stop_after_search_error

            for candidate in candidates:
                _apply_youtube_authorization(candidate, authorized_youtube_ids)
                (
                    candidate.match_score,
                    candidate.title_match_score,
                    candidate.artist_match_score,
                ) = match_scores(request, candidate)
            outcome.candidates.extend(candidates)

            if stop_after_search_error:
                break

            source_candidates = sorted(
                (
                    candidate
                    for candidate in candidates
                    if _is_confident_authorized(candidate, download_options)
                ),
                key=lambda candidate: candidate.match_score,
                reverse=True,
            )
            terminal_download_failure = False
            for selected in source_candidates:
                file_stem, output_suffix = _available_output_name(
                    output_dir,
                    make_file_stem(request),
                    download_options,
                )
                try:
                    with tempfile.TemporaryDirectory(
                        prefix=".download-", dir=output_dir
                    ) as temporary_directory:
                        staging_dir = Path(temporary_directory)
                        if selected.source == "youtube":
                            raw_path = YtDlpDownloader().download(
                                selected,
                                staging_dir,
                                file_stem,
                                download_options,
                            )
                        else:
                            raw_path = HttpDownloader().download(
                                selected,
                                staging_dir,
                                file_stem,
                                download_options,
                            )
                        output_path = _process_without_overwriting(
                            raw_path,
                            output_dir,
                            make_file_stem(request),
                            download_options,
                            first_suffix=output_suffix,
                        )
                except DownloadFailure as exc:
                    outcome.failures.append(
                        SourceFailure(exc.source, exc.code, str(exc))
                    )
                    download_failed = True
                    if not exc.recoverable:
                        terminal_download_failure = True
                        break
                    continue

                outcome.selected_candidate = selected
                outcome.downloaded_path = str(output_path)
                outcome.status = TrackStatus.DOWNLOADED
                break

            if outcome.status is TrackStatus.DOWNLOADED:
                break
            if terminal_download_failure:
                break

        outcome.candidates.sort(key=lambda candidate: candidate.match_score, reverse=True)
        outcome.search_incomplete = any(
            failure.code != "missing_credentials" for failure in outcome.failures
        )
        if outcome.status is not TrackStatus.DOWNLOADED:
            if outcome.candidates:
                outcome.selected_candidate = outcome.candidates[0]
            if download_failed:
                outcome.status = TrackStatus.DOWNLOAD_ERROR
            elif terminal_source_error:
                outcome.status = TrackStatus.SOURCE_ERROR
            elif (
                download_options.mode is MediaMode.VIDEO
                and not any(
                    candidate.source == "youtube"
                    and _is_confident_match(candidate)
                    for candidate in outcome.candidates
                )
                and not outcome.search_incomplete
            ):
                outcome.status = TrackStatus.NO_COMPATIBLE_SOURCE
            elif any(_is_confident_match(candidate) for candidate in outcome.candidates):
                outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE
            elif outcome.search_incomplete:
                outcome.status = TrackStatus.SOURCE_ERROR
            elif not outcome.candidates:
                outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE
            elif max(candidate.match_score for candidate in outcome.candidates) < MIN_MATCH_SCORE:
                outcome.status = TrackStatus.NO_CONFIDENT_MATCH
            else:
                outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE

        outcomes.append(outcome)
    return outcomes


def run_batch(
    tracks: list[TrackRequest],
    connectors: list[SearchConnector],
    output_dir: Path,
    download_options: DownloadOptions = DownloadOptions(),
    authorized_youtube_ids: set[str] | None = None,
) -> list[TrackOutcome]:
    if download_options.mode is MediaMode.VIDEO:
        return _run_video_batch(
            tracks,
            connectors,
            output_dir,
            download_options,
            authorized_youtube_ids,
        )
    return _run_audio_batch(
        tracks,
        connectors,
        output_dir,
        download_options,
        authorized_youtube_ids,
    )


def _run_audio_batch(
    tracks: list[TrackRequest],
    connectors: list[SearchConnector],
    output_dir: Path,
    download_options: DownloadOptions,
    authorized_youtube_ids: set[str] | None = None,
) -> list[TrackOutcome]:
    authorized_youtube_ids = authorized_youtube_ids or set()
    outcomes = []
    pending_conversions: list[tuple[TrackOutcome, Path, str, int]] = []
    reserved_output_paths: set[Path] = set()
    attempt_number = 0

    with tempfile.TemporaryDirectory(
        prefix=".download-", dir=output_dir
    ) as temporary_directory:
        staging_root = Path(temporary_directory)
        for request in tracks:
            outcome = TrackOutcome(
                request=request,
                download_options=download_options,
            )
            download_failed = False
            terminal_source_error = False
            ordered_connectors = _connectors_for_mode(
                connectors, MediaMode.AUDIO
            )
            for connector in ordered_connectors:
                stop_after_search_error = False
                try:
                    candidates = connector.search(request)
                except SourceError as exc:
                    candidates = exc.candidates
                    outcome.failures.append(
                        SourceFailure(exc.source, exc.code, str(exc))
                    )
                    stop_after_search_error = not exc.recoverable
                    terminal_source_error = stop_after_search_error

                for candidate in candidates:
                    _apply_youtube_authorization(
                        candidate, authorized_youtube_ids
                    )
                    (
                        candidate.match_score,
                        candidate.title_match_score,
                        candidate.artist_match_score,
                    ) = match_scores(request, candidate)
                outcome.candidates.extend(candidates)

                if stop_after_search_error:
                    break

                source_candidates = sorted(
                    (
                        candidate
                        for candidate in candidates
                        if _is_confident_authorized(candidate, download_options)
                    ),
                    key=lambda candidate: candidate.match_score,
                    reverse=True,
                )
                terminal_download_failure = False
                for selected in source_candidates:
                    attempt_number += 1
                    attempt_dir = staging_root / f"attempt-{attempt_number:06d}"
                    file_stem, output_suffix = _available_output_name(
                        output_dir,
                        make_file_stem(request),
                        download_options,
                        reserved_output_paths,
                    )
                    reserved_output_path = _output_path(
                        output_dir, file_stem, download_options
                    )
                    reserved_output_paths.add(reserved_output_path)
                    outcome.audio_quality_report = _audio_quality_report(
                        selected,
                        download_options.quality,
                    )
                    try:
                        attempt_dir.mkdir()
                        if selected.source == "youtube":
                            raw_path = YtDlpDownloader().download(
                                selected,
                                attempt_dir,
                                file_stem,
                                download_options,
                            )
                        else:
                            raw_path = HttpDownloader().download(
                                selected,
                                attempt_dir,
                                file_stem,
                                download_options,
                            )
                    except OSError as exc:
                        reserved_output_paths.discard(reserved_output_path)
                        _cleanup_failed_attempt(attempt_dir, outcome)
                        outcome.audio_quality_report = _audio_quality_report(
                            selected,
                            download_options.quality,
                        )
                        failure = DownloadFailure(
                            selected.source,
                            "download_io_error",
                            str(exc),
                        )
                        outcome.failures.append(
                            SourceFailure(
                                failure.source,
                                failure.code,
                                str(failure),
                            )
                        )
                        download_failed = True
                        terminal_download_failure = True
                        break
                    except DownloadFailure as exc:
                        reserved_output_paths.discard(reserved_output_path)
                        cleanup_failed = _cleanup_failed_attempt(
                            attempt_dir, outcome
                        )
                        outcome.audio_quality_report = _audio_quality_report(
                            selected,
                            download_options.quality,
                        )
                        outcome.failures.append(
                            SourceFailure(exc.source, exc.code, str(exc))
                        )
                        download_failed = True
                        if not exc.recoverable or cleanup_failed:
                            terminal_download_failure = True
                            break
                        continue

                    outcome.selected_candidate = selected
                    outcome.audio_quality_report = _audio_quality_report(
                        selected,
                        download_options.quality,
                    )
                    outcome.status = TrackStatus.DOWNLOADED
                    pending_conversions.append(
                        (
                            outcome,
                            raw_path,
                            make_file_stem(request),
                            output_suffix,
                        )
                    )
                    break

                if outcome.status is TrackStatus.DOWNLOADED:
                    break
                if terminal_download_failure:
                    break

            outcome.candidates.sort(
                key=lambda candidate: candidate.match_score,
                reverse=True,
            )
            outcome.search_incomplete = any(
                failure.code != "missing_credentials"
                for failure in outcome.failures
            )
            if outcome.status is not TrackStatus.DOWNLOADED:
                if outcome.candidates:
                    outcome.selected_candidate = outcome.candidates[0]
                if download_failed:
                    outcome.status = TrackStatus.DOWNLOAD_ERROR
                elif terminal_source_error:
                    outcome.status = TrackStatus.SOURCE_ERROR
                elif any(
                    _is_confident_match(candidate)
                    for candidate in outcome.candidates
                ):
                    outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE
                elif outcome.search_incomplete:
                    outcome.status = TrackStatus.SOURCE_ERROR
                elif not outcome.candidates:
                    outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE
                elif (
                    max(candidate.match_score for candidate in outcome.candidates)
                    < MIN_MATCH_SCORE
                ):
                    outcome.status = TrackStatus.NO_CONFIDENT_MATCH
                else:
                    outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE
            outcomes.append(outcome)

        for outcome, raw_path, file_stem, output_suffix in pending_conversions:
            try:
                output_path = _process_without_overwriting(
                    raw_path,
                    output_dir,
                    file_stem,
                    download_options,
                    first_suffix=output_suffix,
                    reserved_output_paths=reserved_output_paths,
                )
            except DownloadFailure as exc:
                outcome.failures.append(
                    SourceFailure(exc.source, exc.code, str(exc))
                )
                outcome.status = TrackStatus.CONVERSION_ERROR
                try:
                    outcome.preserved_source_path = str(
                        _preserve_failed_source(
                            raw_path,
                            output_dir,
                        )
                    )
                except OSError as preserve_error:
                    outcome.failures.append(
                        SourceFailure(
                            "media",
                            "raw_preservation_error",
                            str(preserve_error),
                        )
                    )
            else:
                outcome.downloaded_path = str(output_path)
                try:
                    same_file = os.path.samefile(raw_path, output_path)
                except OSError:
                    same_file = None
                if outcome.audio_quality_report is not None:
                    outcome.audio_quality_report.encoding_applied = (
                        None if same_file is None else not same_file
                    )

    return outcomes


def _process_without_overwriting(
    source_path: Path,
    output_dir: Path,
    file_stem: str,
    download_options: DownloadOptions,
    first_suffix: int = 1,
    reserved_output_paths: set[Path] | None = None,
) -> Path:
    processor = MediaProcessor()
    reserved_output_paths = reserved_output_paths or set()
    suffix = first_suffix
    while True:
        candidate_stem = _numbered_file_stem(file_stem, suffix)
        candidate_path = _output_path(output_dir, candidate_stem, download_options)
        if suffix != first_suffix and candidate_path in reserved_output_paths:
            suffix += 1
            continue
        try:
            return processor.process(
                source_path,
                output_dir,
                candidate_stem,
                download_options,
            )
        except DownloadFailure as exc:
            if exc.code != "file_exists":
                raise
            suffix += 1


def _available_output_name(
    output_dir: Path,
    file_stem: str,
    download_options: DownloadOptions,
    reserved_output_paths: set[Path] | None = None,
) -> tuple[str, int]:
    reserved_output_paths = reserved_output_paths or set()
    suffix = 1
    while True:
        candidate_stem = _numbered_file_stem(file_stem, suffix)
        candidate_path = _output_path(output_dir, candidate_stem, download_options)
        if (
            not os.path.lexists(candidate_path)
            and candidate_path not in reserved_output_paths
        ):
            return candidate_stem, suffix
        suffix += 1


def _numbered_file_stem(file_stem: str, suffix: int) -> str:
    return file_stem if suffix == 1 else f"{file_stem} ({suffix})"


def _output_path(
    output_dir: Path,
    file_stem: str,
    download_options: DownloadOptions,
) -> Path:
    return output_dir / f"{file_stem}.{download_options.output_format.value}"


def _audio_quality_report(
    candidate: Candidate,
    requested: AudioQuality | None,
) -> AudioQualityReport:
    if requested is None:
        selection = AudioQualitySelection(
            requested=None,
            status=AudioQualitySelectionStatus.NOT_REQUESTED,
            reason="Source selection keeps the existing default behavior.",
        )
    elif candidate.source != "youtube":
        selection = AudioQualitySelection(
            requested=requested,
            status=AudioQualitySelectionStatus.UNSUPPORTED,
            reason=f"{candidate.source} does not expose selectable audio formats.",
        )
    elif candidate.audio_quality_selection is not None:
        selection = candidate.audio_quality_selection
    else:
        selection = AudioQualitySelection(
            requested=requested,
            status=AudioQualitySelectionStatus.NOT_SELECTED,
            reason="No actual source format selection was reported.",
        )

    encoder_quality = requested or AudioQuality.MEDIUM
    return AudioQualityReport(
        selection=selection,
        encoder_quality=encoder_quality,
        mp3_vbr_quality=MP3_VBR_QUALITY[encoder_quality],
    )


def _preserve_failed_source(raw_path: Path, output_dir: Path) -> Path:
    preserved_dir = output_dir / ".failed-conversions"
    preserved_dir.mkdir(exist_ok=True)
    suffix = 1
    while True:
        preserved_name = (
            raw_path.name
            if suffix == 1
            else f"{raw_path.stem} ({suffix}){raw_path.suffix}"
        )
        preserved_path = preserved_dir / preserved_name
        try:
            os.link(raw_path, preserved_path)
        except FileExistsError:
            suffix += 1
        else:
            return preserved_path


def _cleanup_failed_attempt(
    attempt_dir: Path,
    outcome: TrackOutcome,
) -> bool:
    if not attempt_dir.exists():
        return False
    try:
        shutil.rmtree(attempt_dir)
    except OSError as exc:
        outcome.failures.append(
            SourceFailure(
                "media",
                "temporary_cleanup_error",
                str(exc),
            )
        )
        return True
    return False


def _connectors_for_mode(
    connectors: list[SearchConnector], mode: MediaMode
) -> list[SearchConnector]:
    youtube_connectors = [
        connector for connector in connectors if connector.name == "youtube"
    ]
    if mode is MediaMode.VIDEO:
        return youtube_connectors
    return youtube_connectors + [
        connector for connector in connectors if connector.name != "youtube"
    ]


def _is_confident_match(candidate: Candidate) -> bool:
    return (
        candidate.match_score >= MIN_MATCH_SCORE
        and candidate.title_match_score >= 0.80
        and candidate.artist_match_score >= 0.60
    )


def _is_confident_authorized(
    candidate: Candidate, download_options: DownloadOptions
) -> bool:
    return (
        _is_confident_match(candidate)
        and _has_download_authorization(candidate)
        and (candidate.download_url or candidate.source == "youtube")
        and (
            download_options.mode is MediaMode.AUDIO
            or candidate.source == "youtube"
        )
    )


def match_scores(request: TrackRequest, candidate: Candidate) -> tuple[float, float, float]:
    requested_title = _normalize(request.title)
    candidate_title = _normalize(candidate.title)
    requested_artist = _normalize(request.artist)

    if not requested_title or not candidate_title:
        return 0.0, 0.0, 0.0
    title_score = _similarity(requested_title, candidate_title)
    if _contains_phrase(requested_title, candidate_title):
        title_score = 1.0
    requested_versions = _version_markers(requested_title)
    candidate_versions = _version_markers(candidate_title)
    if candidate_versions - requested_versions:
        title_score *= 0.55

    artist_score = 0.0
    if candidate.artist:
        normalized_artist = _normalize(candidate.artist)
        artist_score = _similarity(requested_artist, normalized_artist)
        if requested_artist == normalized_artist:
            artist_score = 1.0
    elif _contains_phrase(requested_artist, candidate_title):
        artist_score = 1.0
    elif candidate.creator:
        artist_score = _similarity(requested_artist, _normalize(candidate.creator)) * 0.7

    score = 0.65 * title_score + 0.35 * artist_score
    return round(score, 4), round(title_score, 4), round(artist_score, 4)


def report_dict(
    outcomes: list[TrackOutcome],
    input_errors: list[dict],
    authorization_warnings: list[dict] | None = None,
) -> dict:
    return {
        "version": 1,
        "input_errors": input_errors,
        "authorization_warnings": authorization_warnings or [],
        "tracks": [_outcome_dict(outcome) for outcome in outcomes],
    }


def write_report(path: Path, report: dict) -> None:
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def make_file_stem(request: TrackRequest) -> str:
    components = [
        _safe_filename_component(request.artist),
        _safe_filename_component(request.title),
    ]
    return f"{request.line_number:02d} - {' - '.join(components)}"


def _outcome_dict(outcome: TrackOutcome) -> dict:
    result = {
        "request": asdict(outcome.request),
        "download_options": {
            "mode": outcome.download_options.mode.value,
            "output_format": (
                outcome.download_options.output_format.value
                if outcome.download_options.output_format
                else None
            ),
        },
        "status": outcome.status.value,
        "search_incomplete": outcome.search_incomplete,
        "downloaded_path": outcome.downloaded_path,
        "selected_candidate": (
            _candidate_dict(outcome.selected_candidate)
            if outcome.selected_candidate
            else None
        ),
        "candidates": [_candidate_dict(candidate) for candidate in outcome.candidates],
        "source_errors": [asdict(failure) for failure in outcome.failures],
    }
    if outcome.download_options.mode is MediaMode.AUDIO:
        result["download_options"]["quality"] = (
            outcome.download_options.quality.value
            if outcome.download_options.quality
            else None
        )
        result["audio_quality"] = _audio_quality_dict(
            outcome.audio_quality_report
        )
        result["preserved_source_path"] = outcome.preserved_source_path
    return result


def _audio_quality_dict(report: AudioQualityReport | None) -> dict | None:
    if report is None:
        return None
    selection = report.selection
    return {
        "source_selection": {
            "requested": (
                selection.requested.value if selection.requested else None
            ),
            "status": selection.status.value,
            "selection_level": (
                selection.selection_level.value
                if selection.selection_level
                else None
            ),
            "reason": selection.reason,
            "format_id": selection.format_id,
            "abr": selection.abr,
            "asr": selection.asr,
            "acodec": selection.acodec,
            "filesize": selection.filesize,
            "filesize_approx": selection.filesize_approx,
        },
        "mp3_encoding": {
            "output_codec": "mp3",
            "encoder": "libmp3lame",
            "quality": report.encoder_quality.value,
            "vbr_q": report.mp3_vbr_quality,
            "applied": report.encoding_applied,
        },
    }


def _candidate_dict(candidate: Candidate) -> dict:
    return {
        "source": candidate.source,
        "source_id": candidate.source_id,
        "title": candidate.title,
        "artist": candidate.artist,
        "creator": candidate.creator,
        "page_url": candidate.page_url,
        "download_url": candidate.download_url,
        "attribution": candidate.attribution,
        "duration_seconds": candidate.duration_seconds,
        "match_score": candidate.match_score,
        "title_match_score": candidate.title_match_score,
        "artist_match_score": candidate.artist_match_score,
        "permission": {
            "state": candidate.permission.state.value,
            "reason": candidate.permission.reason,
            "license_name": candidate.permission.license_name,
            "license_url": candidate.permission.license_url,
            "evidence_url": candidate.permission.evidence_url,
        },
        "download_authorization": (
            {
                "basis": candidate.download_authorization.basis.value,
                "evidence_url": candidate.download_authorization.evidence_url,
            }
            if candidate.download_authorization
            else None
        ),
    }


def _normalize(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    without_accents = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    normalized = "".join(
        character if character.isalnum() else " " for character in without_accents
    )
    return re.sub(r"\s+", " ", normalized).strip()


def _similarity(left: str, right: str) -> float:
    return SequenceMatcher(None, left, right).ratio()


def _contains_phrase(phrase: str, text: str) -> bool:
    return f" {phrase} " in f" {text} "


def _version_markers(value: str) -> set[str]:
    return {
        marker
        for marker in VERSION_MARKERS
        if _contains_phrase(marker, value)
    }


def _safe_filename_component(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    cleaned = "".join(
        "_" if ord(character) < 32 or character in '<>:"/\\|?*' else character
        for character in normalized
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    cleaned = cleaned[:80] or "sans_titre"
    reserved_names = {"con", "prn", "aux", "nul"}
    reserved_names.update(f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10))
    if cleaned.casefold() in reserved_names:
        cleaned = f"_{cleaned}"
    return cleaned


def _has_download_authorization(candidate: Candidate) -> bool:
    if candidate.permission.state is PermissionState.DENIED:
        return False
    if candidate.permission.state is PermissionState.ALLOWED:
        return True
    # YouTube's UNKNOWN status means the rights were not determined; it is
    # not treated as an explicit denial. Keep the original status in reports.
    return (
        candidate.source == "youtube"
        and candidate.permission.state is PermissionState.UNKNOWN
    )


def _apply_youtube_authorization(candidate: Candidate, video_ids: set[str]) -> None:
    if (
        candidate.source == "youtube"
        and candidate.source_id in video_ids
        and candidate.permission.state is not PermissionState.DENIED
    ):
        candidate.download_authorization = DownloadAuthorization(
            basis=AuthorizationBasis.USER_ATTESTATION
        )
