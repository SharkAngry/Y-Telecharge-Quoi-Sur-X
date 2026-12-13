from enum import Enum


class FailureDisposition(str, Enum):
    RECOVERABLE = "recoverable"
    TERMINAL = "terminal"


RECOVERABLE_FAILURE_CODES = frozenset(
    {
        "content_unavailable",
        "download_error",
        "empty_download",
        "format_unavailable",
        "http_error",
        "invalid_response",
        "missing_credentials",
        "missing_output_file",
        "network_error",
        "quota_exceeded",
        "technical_error",
        "unknown_audio_format",
        "unexpected_content_type",
    }
)


def failure_disposition(code: str) -> FailureDisposition:
    if code in RECOVERABLE_FAILURE_CODES:
        return FailureDisposition.RECOVERABLE
    return FailureDisposition.TERMINAL


def classify_http_status(status_code: int) -> str:
    if status_code in {401, 403, 451}:
        return "access_restricted"
    if status_code == 404:
        return "content_unavailable"
    if status_code == 407:
        return "global_configuration_error"
    return "http_error"


class DownloadFailure(Exception):
    def __init__(self, source: str, code: str, message: str):
        super().__init__(message)
        self.source = source
        self.code = code
        self.disposition = failure_disposition(code)

    @property
    def recoverable(self) -> bool:
        return self.disposition is FailureDisposition.RECOVERABLE
