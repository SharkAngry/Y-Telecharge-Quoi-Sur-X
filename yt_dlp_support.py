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
    restricted_markers = (
        "age-restricted",
        "age restricted",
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
    return "technical_error"
