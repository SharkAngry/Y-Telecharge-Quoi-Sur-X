from dataclasses import dataclass, field
from enum import Enum


class PermissionState(str, Enum):
    ALLOWED = "allowed"
    DENIED = "denied"
    UNKNOWN = "unknown"


class AuthorizationBasis(str, Enum):
    USER_ATTESTATION = "user_attestation"


class MediaMode(str, Enum):
    AUDIO = "audio"
    VIDEO = "video"


class AudioFormat(str, Enum):
    MP3 = "mp3"
    FLAC = "flac"
    WAV = "wav"


class VideoContainer(str, Enum):
    MP4 = "mp4"
    WEBM = "webm"


@dataclass(frozen=True)
class DownloadOptions:
    mode: MediaMode = MediaMode.AUDIO
    output_format: AudioFormat | VideoContainer | None = None

    def __post_init__(self):
        if self.mode is MediaMode.AUDIO:
            if self.output_format is None or isinstance(
                self.output_format, AudioFormat
            ):
                return
            raise ValueError("AUDIO mode accepts only MP3, FLAC, or WAV.")

        if self.mode is MediaMode.VIDEO:
            if self.output_format is None:
                object.__setattr__(self, "output_format", VideoContainer.MP4)
            elif not isinstance(self.output_format, VideoContainer):
                raise ValueError("VIDEO mode accepts only MP4 or WebM.")
            return

        raise ValueError("Mode must be AUDIO or VIDEO.")

    @classmethod
    def from_values(
        cls,
        mode: str | MediaMode = MediaMode.AUDIO,
        output_format: str | AudioFormat | VideoContainer | None = None,
    ) -> "DownloadOptions":
        try:
            parsed_mode = (
                mode if isinstance(mode, MediaMode) else MediaMode(mode.lower())
            )
        except (AttributeError, ValueError) as exc:
            raise ValueError("Mode must be AUDIO or VIDEO.") from exc

        if output_format is None or isinstance(
            output_format, (AudioFormat, VideoContainer)
        ):
            parsed_format = output_format
        elif isinstance(output_format, str):
            normalized_format = output_format.lower()
            try:
                parsed_format = AudioFormat(normalized_format)
            except ValueError:
                try:
                    parsed_format = VideoContainer(normalized_format)
                except ValueError as exc:
                    raise ValueError(
                        "Format must be MP3, FLAC, WAV, MP4, or WebM."
                    ) from exc
        else:
            raise ValueError("Format must be MP3, FLAC, WAV, MP4, or WebM.")

        return cls(mode=parsed_mode, output_format=parsed_format)


class TrackStatus(str, Enum):
    DOWNLOADED = "downloaded"
    NO_AUTHORIZED_SOURCE = "no_authorized_source"
    NO_CONFIDENT_MATCH = "no_confident_match"
    SOURCE_ERROR = "source_error"
    DOWNLOAD_ERROR = "download_error"
    NO_COMPATIBLE_SOURCE = "no_compatible_source"
    UNSUPPORTED_MEDIA_MODE = "unsupported_media_mode"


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


@dataclass(frozen=True)
class DownloadAuthorization:
    basis: AuthorizationBasis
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
    download_authorization: DownloadAuthorization | None = None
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
    download_options: DownloadOptions = field(default_factory=DownloadOptions)
    candidates: list[Candidate] = field(default_factory=list)
    failures: list[SourceFailure] = field(default_factory=list)
    search_incomplete: bool = False
    status: TrackStatus = TrackStatus.NO_AUTHORIZED_SOURCE
    downloaded_path: str | None = None
    selected_candidate: Candidate | None = None
