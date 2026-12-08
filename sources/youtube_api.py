from urllib.parse import urlencode

from license_policy import identify_license
from models import (
    Candidate,
    DownloadPermission,
    PermissionState,
    TrackRequest,
)
from sources.base import SourceError, get_json


class YouTubeApiConnector:
    name = "youtube"
    endpoint = "https://youtube.googleapis.com/youtube/v3/search"

    def __init__(self, api_key: str | None):
        self.api_key = api_key

    def search(self, request: TrackRequest) -> list[Candidate]:
        if not self.api_key:
            raise SourceError(self.name, "missing_credentials", "YOUTUBE_API_KEY is not set")

        params = urlencode(
            {
                "part": "snippet",
                "type": "video",
                "maxResults": 10,
                "q": f"{request.artist} {request.title}",
                "key": self.api_key,
            }
        )
        response = get_json(f"{self.endpoint}?{params}", self.name)
        items = response.get("items")
        if not isinstance(items, list):
            raise SourceError(self.name, "invalid_response", "YouTube returned no item list.")
        candidates = []
        for item in items:
            if not isinstance(item, dict):
                continue
            snippet = item.get("snippet", {})
            if not isinstance(snippet, dict):
                continue
            video_info = item.get("id")
            if not isinstance(video_info, dict):
                continue
            video_id = video_info.get("videoId")
            title = snippet.get("title")
            creator = snippet.get("channelTitle")
            if not isinstance(video_id, str) or not isinstance(title, str):
                continue
            if not isinstance(creator, str):
                creator = None

            page_url = f"https://www.youtube.com/watch?v={video_id}"
            raw_license = snippet.get("license")
            license_info = (
                identify_license(raw_license) if isinstance(raw_license, str) else None
            )
            license_name = license_info[0] if license_info else raw_license
            permission = DownloadPermission(
                state=PermissionState.UNKNOWN,
                reason=(
                    "YouTube search metadata does not authorize downloading with yt-dlp."
                ),
                license_name=license_name,
                evidence_url=page_url,
            )
            candidates.append(
                Candidate(
                    source=self.name,
                    source_id=video_id,
                    title=title,
                    artist=None,
                    creator=creator,
                    page_url=page_url,
                    download_url=None,
                    permission=permission,
                    attribution=creator,
                )
            )
        return candidates
