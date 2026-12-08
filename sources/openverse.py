from urllib.parse import urlencode, urlparse

from license_policy import identify_license
from models import (
    Candidate,
    DownloadPermission,
    PermissionState,
    TrackRequest,
)
from sources.base import SourceError, get_json


class OpenverseConnector:
    name = "openverse"
    endpoint = "https://api.openverse.org/v1/audio/"

    def search(self, request: TrackRequest) -> list[Candidate]:
        params = urlencode(
            {"q": f"{request.artist} {request.title}", "page_size": 10}
        )
        response = get_json(f"{self.endpoint}?{params}", self.name)
        results = response.get("results")
        if not isinstance(results, list):
            raise SourceError(self.name, "invalid_response", "Openverse returned no results list.")
        candidates = []
        for result in results:
            if not isinstance(result, dict):
                continue
            title = result.get("title")
            page_url = result.get("foreign_landing_url")
            if not isinstance(title, str) or not isinstance(page_url, str):
                continue

            license_url = result.get("license_url")
            if not isinstance(license_url, str):
                license_url = None
            recognized = identify_license(license_url)
            download_url = result.get("url")
            valid_download_url = (
                isinstance(download_url, str)
                and urlparse(download_url).scheme == "https"
            )
            if recognized and valid_download_url:
                permission = DownloadPermission(
                    PermissionState.ALLOWED,
                    f"Openverse reports this license; metadata is not independently verified. {recognized[1]}",
                    license_name=recognized[0],
                    license_url=license_url,
                    evidence_url=page_url,
                )
            else:
                permission = DownloadPermission(
                    PermissionState.UNKNOWN,
                    "A recognized license or direct HTTPS download URL is missing.",
                    license_name=recognized[0] if recognized else result.get("license"),
                    license_url=license_url,
                    evidence_url=page_url,
                )
                download_url = None

            creator = result.get("creator")
            if not isinstance(creator, str):
                creator = None
            attribution = result.get("attribution")
            if not isinstance(attribution, str):
                attribution = creator
            candidates.append(
                Candidate(
                    source=self.name,
                    source_id=str(result.get("id", page_url)),
                    title=title,
                    artist=creator,
                    creator=creator,
                    page_url=page_url,
                    download_url=download_url,
                    permission=permission,
                    attribution=attribution,
                    duration_seconds=_positive_int(result.get("duration")),
                )
            )
        return candidates


def _positive_int(value) -> int | None:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None
