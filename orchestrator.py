import json
import re
import tempfile
import unicodedata
from dataclasses import asdict
from difflib import SequenceMatcher
from pathlib import Path

from downloaders import DownloadFailure, HttpDownloader, YtDlpDownloader
from media_processing import MediaProcessor
from models import (
    AuthorizationBasis,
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


def run_batch(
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
        for connector in connectors:
            try:
                candidates = connector.search(request)
                for candidate in candidates:
                    _apply_youtube_authorization(candidate, authorized_youtube_ids)
                    (
                        candidate.match_score,
                        candidate.title_match_score,
                        candidate.artist_match_score,
                    ) = match_scores(request, candidate)
                outcome.candidates.extend(candidates)
            except SourceError as exc:
                for candidate in exc.candidates:
                    _apply_youtube_authorization(candidate, authorized_youtube_ids)
                    (
                        candidate.match_score,
                        candidate.title_match_score,
                        candidate.artist_match_score,
                    ) = match_scores(request, candidate)
                outcome.candidates.extend(exc.candidates)
                outcome.failures.append(
                    SourceFailure(exc.source, exc.code, str(exc))
                )

        outcome.candidates.sort(key=lambda candidate: candidate.match_score, reverse=True)
        outcome.search_incomplete = any(
            failure.code != "missing_credentials" for failure in outcome.failures
        )
        if outcome.candidates:
            outcome.selected_candidate = outcome.candidates[0]
        confident_authorized = [
            candidate
            for candidate in outcome.candidates
            if candidate.match_score >= MIN_MATCH_SCORE
            and candidate.title_match_score >= 0.80
            and candidate.artist_match_score >= 0.60
            and _has_download_authorization(candidate)
            and (candidate.download_url or candidate.source == "youtube")
            and (
                download_options.mode is MediaMode.AUDIO
                or candidate.source == "youtube"
            )
        ]

        if confident_authorized:
            download_failures = []
            for selected in confident_authorized:
                try:
                    with tempfile.TemporaryDirectory(
                        prefix=".download-", dir=output_dir
                    ) as temporary_directory:
                        staging_dir = Path(temporary_directory)
                        if selected.source == "youtube":
                            raw_path = YtDlpDownloader().download(
                                selected,
                                staging_dir,
                                make_file_stem(request),
                                download_options,
                            )
                        else:
                            raw_path = HttpDownloader().download(
                                selected,
                                staging_dir,
                                make_file_stem(request),
                                download_options,
                            )
                        output_path = MediaProcessor().process(
                            raw_path,
                            output_dir,
                            make_file_stem(request),
                            download_options,
                        )
                except DownloadFailure as exc:
                    download_failures.append(
                        SourceFailure(exc.source, exc.code, str(exc))
                    )
                    continue

                outcome.selected_candidate = selected
                outcome.downloaded_path = str(output_path)
                outcome.status = TrackStatus.DOWNLOADED
                break

            outcome.failures.extend(download_failures)
            if outcome.status is not TrackStatus.DOWNLOADED:
                outcome.status = TrackStatus.DOWNLOAD_ERROR
        elif (
            download_options.mode is MediaMode.VIDEO
            and not any(
                candidate.source == "youtube"
                and candidate.match_score >= MIN_MATCH_SCORE
                and candidate.title_match_score >= 0.80
                and candidate.artist_match_score >= 0.60
                for candidate in outcome.candidates
            )
            and not outcome.search_incomplete
        ):
            outcome.status = TrackStatus.NO_COMPATIBLE_SOURCE
        elif any(
            candidate.match_score >= MIN_MATCH_SCORE
            and candidate.title_match_score >= 0.80
            and candidate.artist_match_score >= 0.60
            for candidate in outcome.candidates
        ):
            outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE
        elif outcome.search_incomplete:
            outcome.status = TrackStatus.SOURCE_ERROR
        elif not outcome.candidates:
            outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE
        elif max(candidate.match_score for candidate in outcome.candidates) < MIN_MATCH_SCORE:
            outcome.status = TrackStatus.NO_CONFIDENT_MATCH
            outcome.selected_candidate = outcome.candidates[0]
        else:
            outcome.status = TrackStatus.NO_AUTHORIZED_SOURCE
            outcome.selected_candidate = outcome.candidates[0]

        outcomes.append(outcome)
    return outcomes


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
    return {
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
    return (
        candidate.permission.state is PermissionState.ALLOWED
        or (
            candidate.source == "youtube"
            and candidate.download_authorization is not None
            and candidate.download_authorization.basis
            is AuthorizationBasis.USER_ATTESTATION
        )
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
