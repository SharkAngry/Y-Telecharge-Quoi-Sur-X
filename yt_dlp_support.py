import re

from download_errors import classify_http_status


class YtDlpUnavailable(Exception):
    pass


def load_yt_dlp():
    try:
        import yt_dlp
    except ModuleNotFoundError as exc:
        if exc.name != "yt_dlp":
            raise
        raise YtDlpUnavailable from exc
    return yt_dlp


def classify_yt_dlp_error(message: str) -> str:
    normalized = message.casefold()
    http_status = re.search(r"\bhttp error\s+(\d{3})\b", normalized)
    if http_status:
        return classify_http_status(int(http_status.group(1)))

    restricted_markers = (
        "age-restricted",
        "age restricted",
        "unauthorized",
        "forbidden",
        "access denied",
        "not authorized",
        "geo-restricted",
        "geo restricted",
        "not available in your country",
        "sign in to confirm your age",
        "sign in to access",
        "private video",
        "members-only",
        "members only",
        "requires authentication",
    )
    if any(marker in normalized for marker in restricted_markers):
        return "access_restricted"

    unavailable_markers = (
        "video unavailable",
        "video is unavailable",
        "has been removed",
        "does not exist",
        "no longer available",
        "http error 404",
    )
    if any(marker in normalized for marker in unavailable_markers):
        return "content_unavailable"
    format_markers = (
        "requested format is not available",
        "requested format not available",
        "requested formats are not available",
        "no video formats found",
    )
    if any(marker in normalized for marker in format_markers):
        return "format_unavailable"
    network_markers = (
        "timed out",
        "timeout",
        "connection reset",
        "connection refused",
        "connection aborted",
        "network is unreachable",
        "temporary failure",
        "temporary error",
        "failed to connect",
    )
    if any(marker in normalized for marker in network_markers):
        return "network_error"
    return "unclassified_error"
