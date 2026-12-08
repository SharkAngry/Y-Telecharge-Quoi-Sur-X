from urllib.parse import urlencode

from license_policy import identify_license
from models import (
    Candidate,
    DownloadPermission,
    PermissionState,
    TrackRequest,
)
from sources.base import SourceError, get_json


class JamendoConnector:
    name = "jamendo"
    tracks_endpoint = "https://api.jamendo.com/v3.0/tracks/"
    file_endpoint = "https://api.jamendo.com/v3.0/tracks/file/"

    def __init__(self, client_id: str | None):
        self.client_id = client_id

    def search(self, request: TrackRequest) -> list[Candidate]:
        if not self.client_id:
            raise SourceError(self.name, "missing_credentials", "JAMENDO_CLIENT_ID is not set")

        params = urlencode(
            {
                "client_id": self.client_id,
                "format": "json",
                "search": f"{request.artist} {request.title}",
                "limit": 10,
                "type": "both",
                "include": "licenses",
            }
        )
        response = get_json(f"{self.tracks_endpoint}?{params}", self.name)
        headers = response.get("headers")
        tracks = response.get("results")
        if (
            not isinstance(headers, dict)
            or headers.get("status") != "success"
            or not isinstance(tracks, list)
        ):
            raise SourceError(self.name, "invalid_response", "Jamendo did not return a successful search response.")
        candidates = []
        for track in tracks:
            if not isinstance(track, dict):
                continue
            track_id = track.get("id")
            title = track.get("name")
            artist = track.get("artist_name")
            if (
                not isinstance(track_id, (str, int))
                or isinstance(track_id, bool)
                or not isinstance(title, str)
                or not isinstance(artist, str)
            ):
                continue

            raw_license_url = track.get("license_ccurl")
            license_url = raw_license_url if isinstance(raw_license_url, str) else None
            recognized = identify_license(license_url)
            allowed = track.get("audiodownload_allowed")
            if allowed is False:
                permission = DownloadPermission(
                    PermissionState.DENIED,
                    "Jamendo reports that downloads are disabled for this track.",
                    license_name=recognized[0] if recognized else None,
                    license_url=license_url,
                    evidence_url=track.get("shareurl") or f"https://www.jamendo.com/track/{track_id}",
                )
            elif allowed is True and recognized:
                permission = DownloadPermission(
                    PermissionState.ALLOWED,
                    f"Jamendo allows downloading. {recognized[1]}",
                    license_name=recognized[0],
                    license_url=license_url,
                    evidence_url=track.get("shareurl") or f"https://www.jamendo.com/track/{track_id}",
                )
            else:
                permission = DownloadPermission(
                    PermissionState.UNKNOWN,
                    "Download permission or a recognized license is missing.",
                    license_name=recognized[0] if recognized else None,
                    license_url=license_url,
                    evidence_url=track.get("shareurl") or f"https://www.jamendo.com/track/{track_id}",
                )

            download_url = None
            if permission.state is PermissionState.ALLOWED:
                download_url = (
                    f"{self.file_endpoint}?"
                    f"{urlencode({'client_id': self.client_id, 'id': track_id, 'action': 'download'})}"
                )
            share_url = track.get("shareurl")
            if not isinstance(share_url, str):
                share_url = f"https://www.jamendo.com/track/{track_id}"
            candidates.append(
                Candidate(
                    source=self.name,
                    source_id=str(track_id),
                    title=title,
                    artist=artist,
                    creator=artist,
                    page_url=share_url,
                    download_url=download_url,
                    permission=permission,
                    attribution=f"{artist} — {title}",
                    duration_seconds=_positive_int(track.get("duration")),
                )
            )
        return candidates


def _positive_int(value) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None
