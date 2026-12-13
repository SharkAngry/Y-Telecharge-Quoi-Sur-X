from models import (
    Candidate,
    DownloadPermission,
    PermissionState,
    TrackRequest,
)
from sources.base import SourceError
from yt_dlp_support import (
    YtDlpUnavailable,
    classify_yt_dlp_error,
    load_yt_dlp,
)


class YouTubeYtDlpConnector:
    name = "youtube"

    def search(self, request: TrackRequest) -> list[Candidate]:
        try:
            yt_dlp = load_yt_dlp()
        except YtDlpUnavailable as exc:
            raise SourceError(
                self.name,
                "missing_dependency",
                "yt-dlp is missing; install it with 'python -m pip install -r requirements.txt'.",
            ) from exc

        query = f"ytsearch10:{request.artist} {request.title}"
        options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": "in_playlist",
            "noplaylist": True,
        }
        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                result = downloader.extract_info(query, download=False)
        except yt_dlp.utils.DownloadError as exc:
            raise SourceError(
                self.name,
                classify_yt_dlp_error(str(exc)),
                str(exc),
            ) from exc

        entries = result.get("entries") if isinstance(result, dict) else None
        if not isinstance(entries, list):
            raise SourceError(
                self.name,
                "invalid_response",
                "yt-dlp did not return a list of YouTube search results.",
            )

        candidates = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            video_id = entry.get("id")
            title = entry.get("title")
            if not isinstance(video_id, str) or not video_id or not isinstance(title, str):
                continue

            page_url = f"https://www.youtube.com/watch?v={video_id}"
            creator = entry.get("channel") or entry.get("uploader")
            if not isinstance(creator, str):
                creator = None
            duration = entry.get("duration")
            if not isinstance(duration, (int, float)) or duration <= 0:
                duration = None
            else:
                duration = int(duration)

            candidates.append(
                Candidate(
                    source=self.name,
                    source_id=video_id,
                    title=title,
                    artist=None,
                    creator=creator,
                    page_url=page_url,
                    download_url=None,
                    permission=DownloadPermission(
                        state=PermissionState.UNKNOWN,
                        reason=(
                            "yt-dlp search identifies the video but does not establish "
                            "download authorization."
                        ),
                        evidence_url=page_url,
                    ),
                    attribution=creator,
                    duration_seconds=duration,
                )
            )
        return candidates
