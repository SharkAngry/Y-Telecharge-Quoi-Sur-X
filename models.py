from dataclasses import dataclass, field
from enum import Enum


class PermissionState(str, Enum):
    ALLOWED = "allowed"
    DENIED = "denied"
    UNKNOWN = "unknown"


class TrackStatus(str, Enum):
    DOWNLOADED = "downloaded"
    NO_AUTHORIZED_SOURCE = "no_authorized_source"
    NO_CONFIDENT_MATCH = "no_confident_match"
    SOURCE_ERROR = "source_error"
    DOWNLOAD_ERROR = "download_error"


@dataclass(frozen=True)
class TrackRequest:
    artist: str
    title: str
    line_number: int


@dataclass(frozen=True)
class DownloadPermission:
    state: PermissionState
    reason: str
    license_name: str | None = None
    license_url: str | None = None
    evidence_url: str | None = None


@dataclass
class Candidate:
    source: str
    source_id: str
    title: str
    artist: str | None
    creator: str | None
    page_url: str
    download_url: str | None
    permission: DownloadPermission
    attribution: str | None = None
    duration_seconds: int | None = None
    match_score: float = 0.0
    title_match_score: float = 0.0
    artist_match_score: float = 0.0


@dataclass
class SourceFailure:
    source: str
    code: str
    message: str


@dataclass
class TrackOutcome:
    request: TrackRequest
    candidates: list[Candidate] = field(default_factory=list)
    failures: list[SourceFailure] = field(default_factory=list)
    search_incomplete: bool = False
    status: TrackStatus = TrackStatus.NO_AUTHORIZED_SOURCE
    downloaded_path: str | None = None
    selected_candidate: Candidate | None = None
