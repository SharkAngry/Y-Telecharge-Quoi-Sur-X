import json
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from download_errors import (
    FailureDisposition,
    classify_http_status,
    failure_disposition,
)
from models import Candidate, TrackRequest


class SourceError(Exception):
    def __init__(
        self,
        source: str,
        code: str,
        message: str,
        candidates: list[Candidate] | None = None,
    ):
        super().__init__(message)
        self.source = source
        self.code = code
        self.candidates = candidates or []
        self.disposition = failure_disposition(code)

    @property
    def recoverable(self) -> bool:
        return self.disposition is FailureDisposition.RECOVERABLE


class SearchConnector(Protocol):
    name: str

    def search(self, request: TrackRequest) -> list[Candidate]: ...


def get_json(url: str, source: str, timeout: int = 15) -> dict:
    request = Request(url, headers={"User-Agent": "PlaylistAudioSearch/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
            if not isinstance(payload, dict):
                raise SourceError(
                    source,
                    "invalid_response",
                    "The catalog returned a JSON value that is not an object.",
                )
            return payload
    except HTTPError as exc:
        details = exc.read(2048).decode("utf-8", errors="replace")
        code = classify_http_status(exc.code)
        if code == "http_error" and "quota" in details.lower():
            code = "quota_exceeded"
        raise SourceError(source, code, f"HTTP {exc.code}: {details[:300]}") from exc
    except URLError as exc:
        raise SourceError(source, "network_error", str(exc.reason)) from exc
    except (TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceError(source, "invalid_response", str(exc)) from exc
