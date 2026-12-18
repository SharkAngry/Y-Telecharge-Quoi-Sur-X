from http.client import IncompleteRead
import ipaddress
import math
import os
import re
import socket
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from download_errors import DownloadFailure, classify_http_status
from media_processing import FFMPEG_INSTALL_HINT, find_ffmpeg
from models import (
    AuthorizationBasis,
    AudioQuality,
    AudioQualitySelection,
    AudioQualitySelectionStatus,
    Candidate,
    DownloadOptions,
    MediaMode,
    PermissionState,
    VideoContainer,
)
from yt_dlp_support import YtDlpUnavailable, classify_yt_dlp_error, load_yt_dlp


class _PublicHttpsRedirectHandler(HTTPRedirectHandler):
    def __init__(self, source: str):
        super().__init__()
        self.source = source

    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        _validate_public_https_url(new_url, self.source)
        return super().redirect_request(
            request, file_pointer, code, message, headers, new_url
        )


def _validate_public_https_url(url: str, source: str) -> None:
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError as exc:
        raise DownloadFailure(
            source,
            "invalid_download_url",
            "Only public HTTPS URLs without embedded credentials are accepted.",
        ) from exc

    if parsed.scheme != "https" or not hostname or parsed.username or parsed.password:
        raise DownloadFailure(
            source,
            "invalid_download_url",
            "Only public HTTPS URLs without embedded credentials are accepted.",
        )

    hostname = hostname.lower()
    if hostname == "localhost" or hostname.endswith((".localhost", ".local")):
        raise DownloadFailure(
            source, "private_download_host", "Local network destinations are not allowed."
        )

    try:
        addresses = {ipaddress.ip_address(hostname)}
    except ValueError:
        try:
            addresses = {
                ipaddress.ip_address(result[4][0])
                for result in socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
            }
        except (OSError, socket.gaierror) as exc:
            raise DownloadFailure(
                source, "download_host_error", str(exc)
            ) from exc

    if not addresses or any(not address.is_global for address in addresses):
        raise DownloadFailure(
            source, "private_download_host", "Local or non-public IP destinations are not allowed."
        )


def _safe_open(request: Request, timeout: int, source: str):
    _validate_public_https_url(request.full_url, source)
    opener = build_opener(_PublicHttpsRedirectHandler(source))
    return opener.open(request, timeout=timeout)


class HttpDownloader:
    audio_extensions = {
        ".aac",
        ".aif",
        ".aiff",
        ".flac",
        ".m4a",
        ".mp3",
        ".oga",
        ".ogg",
        ".opus",
        ".wav",
        ".webm",
    }
    mime_extensions = {
        "audio/aac": ".aac",
        "audio/aiff": ".aiff",
        "audio/flac": ".flac",
        "audio/mp4": ".m4a",
        "audio/mpeg": ".mp3",
        "audio/ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/wav": ".wav",
        "audio/webm": ".webm",
        "audio/x-aiff": ".aiff",
        "audio/x-wav": ".wav",
        "application/ogg": ".ogg",
    }

    def download(
        self,
        candidate: Candidate,
        output_dir: Path,
        file_stem: str,
        download_options: DownloadOptions = DownloadOptions(),
    ) -> Path:
        if candidate.permission.state is not PermissionState.ALLOWED:
            raise DownloadFailure(
                candidate.source,
                "download_not_authorized",
                "The candidate does not have explicit download permission.",
            )
        if download_options.mode is not MediaMode.AUDIO:
            raise DownloadFailure(
                candidate.source,
                "unsupported_media_mode",
                "The HTTP downloader supports audio files only.",
            )
        if not candidate.download_url:
            raise DownloadFailure(
                candidate.source, "missing_download_url", "No direct download URL is available."
            )
        if urlparse(candidate.download_url).scheme != "https":
            raise DownloadFailure(
                candidate.source, "invalid_download_url", "Only HTTPS download URLs are accepted."
            )

        try:
            request = Request(
                candidate.download_url,
                headers={"User-Agent": "PlaylistAudioSearch/1.0"},
            )
        except ValueError as exc:
            raise DownloadFailure(
                candidate.source, "invalid_download_url", str(exc)
            ) from exc
        temporary_path = None
        try:
            response = _safe_open(request, timeout=30, source=candidate.source)
        except HTTPError as exc:
            raise DownloadFailure(
                candidate.source,
                classify_http_status(exc.code),
                f"HTTP {exc.code}: {exc.reason}",
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise DownloadFailure(
                candidate.source, "network_error", str(exc)
            ) from exc

        try:
            with response:
                content_type = response.headers.get_content_type().lower()
                if not (
                    content_type.startswith("audio/")
                    or content_type in {"application/octet-stream", "application/ogg"}
                ):
                    raise DownloadFailure(
                        candidate.source,
                        "unexpected_content_type",
                        f"Expected audio content, received {content_type}.",
                    )

                extension = self.mime_extensions.get(content_type)
                if not extension:
                    suffix = Path(urlparse(candidate.download_url).path).suffix.lower()
                    if suffix not in self.audio_extensions:
                        raise DownloadFailure(
                            candidate.source,
                            "unknown_audio_format",
                            "The source did not identify a supported audio format.",
                        )
                    extension = suffix
                output_path = output_dir / f"{file_stem}{extension}"
                if output_path.exists():
                    raise DownloadFailure(
                        candidate.source,
                        "file_exists",
                        f"Refusing to overwrite existing file: {output_path.name}",
                    )

                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    prefix=".audio-download-",
                    suffix=".part",
                    dir=output_dir,
                    delete=False,
                ) as temporary_file:
                    temporary_path = Path(temporary_file.name)
                    while True:
                        try:
                            chunk = response.read(64 * 1024)
                        except (IncompleteRead, URLError, TimeoutError, OSError) as exc:
                            raise DownloadFailure(
                                candidate.source, "network_error", str(exc)
                            ) from exc
                        if not chunk:
                            break
                        try:
                            temporary_file.write(chunk)
                        except OSError as exc:
                            raise DownloadFailure(
                                candidate.source, "download_io_error", str(exc)
                            ) from exc

            if temporary_path.stat().st_size == 0:
                raise DownloadFailure(
                    candidate.source, "empty_download", "The source returned an empty file."
                )
            os.link(temporary_path, output_path)
            return output_path
        except DownloadFailure:
            raise
        except HTTPError as exc:
            raise DownloadFailure(
                candidate.source,
                classify_http_status(exc.code),
                f"HTTP {exc.code}: {exc.reason}",
            ) from exc
        except FileExistsError as exc:
            raise DownloadFailure(
                candidate.source,
                "file_exists",
                f"Refusing to overwrite existing file: {output_path.name}",
            ) from exc
        except (IncompleteRead, URLError, TimeoutError) as exc:
            raise DownloadFailure(candidate.source, "network_error", str(exc)) from exc
        except OSError as exc:
            raise DownloadFailure(
                candidate.source, "download_io_error", str(exc)
            ) from exc
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink()


class YtDlpDownloader:
    def download(
        self,
        candidate: Candidate,
        output_dir: Path,
        file_stem: str,
        download_options: DownloadOptions = DownloadOptions(),
    ) -> Path:
        user_attested = (
            candidate.download_authorization is not None
            and candidate.download_authorization.basis
            is AuthorizationBasis.USER_ATTESTATION
        )
        youtube_unknown_is_downloadable = (
            candidate.source == "youtube"
            and candidate.permission.state is PermissionState.UNKNOWN
        )
        if (
            candidate.permission.state is PermissionState.DENIED
            or (
                candidate.permission.state is not PermissionState.ALLOWED
                and not youtube_unknown_is_downloadable
                and not user_attested
            )
        ):
            raise DownloadFailure(
                candidate.source,
                "download_not_authorized",
                "No source permission or explicit user attestation is available.",
            )
        if candidate.source != "youtube":
            raise DownloadFailure(
                candidate.source,
                "unsupported_source",
                "yt-dlp is only configured for YouTube candidates.",
            )

        try:
            page = urlparse(candidate.page_url)
            hostname = page.hostname
        except ValueError as exc:
            raise DownloadFailure(
                candidate.source,
                "invalid_video_url",
                "A valid YouTube page URL is required.",
            ) from exc
        if (
            page.scheme != "https"
            or hostname not in {"youtube.com", "www.youtube.com"}
            or page.path != "/watch"
            or not candidate.source_id
        ):
            raise DownloadFailure(
                candidate.source,
                "invalid_video_url",
                "A valid YouTube watch URL is required.",
            )
        video_ids = parse_qs(page.query, keep_blank_values=True).get("v", [])
        if len(video_ids) != 1:
            raise DownloadFailure(
                candidate.source,
                "invalid_video_url",
                "The YouTube watch URL must contain exactly one video ID.",
            )
        if video_ids[0] != candidate.source_id:
            raise DownloadFailure(
                candidate.source,
                "video_id_mismatch",
                "The video ID in the YouTube URL does not match the candidate ID.",
            )

        try:
            yt_dlp = load_yt_dlp()
        except YtDlpUnavailable as exc:
            raise DownloadFailure(
                candidate.source,
                "missing_dependency",
                "yt-dlp is missing; install it with 'python -m pip install -r requirements.txt'.",
            ) from exc

        template = str(output_dir / f"{file_stem}.%(ext)s")
        options = {
            "noplaylist": True,
            "outtmpl": template,
            "windowsfilenames": True,
        }
        ffmpeg = None
        if download_options.mode is MediaMode.VIDEO:
            target_format = download_options.output_format
            if not isinstance(target_format, VideoContainer):
                raise DownloadFailure(
                    candidate.source,
                    "invalid_media_format",
                    "VIDEO mode accepts only MP4 or WebM.",
                )
            target = target_format.value
            ffmpeg = find_ffmpeg()
            if ffmpeg:
                audio_extension = "m4a" if target == "mp4" else "webm"
                options["format"] = (
                    f"best[ext={target}]"
                    f"/bestvideo[ext={target}]+bestaudio[ext={audio_extension}]"
                )
                options["merge_output_format"] = target
                options["ffmpeg_location"] = ffmpeg
            else:
                options["format"] = f"best[ext={target}]"
        else:
            options["format"] = "bestaudio"
            if download_options.quality is not None:
                candidate.audio_quality_selection = AudioQualitySelection(
                    requested=download_options.quality,
                    status=AudioQualitySelectionStatus.NOT_SELECTED,
                    reason="Audio format inspection has not completed.",
                )
                selection_options = {
                    "quiet": True,
                    "no_warnings": True,
                    "skip_download": True,
                    "noplaylist": True,
                }
                try:
                    with yt_dlp.YoutubeDL(selection_options) as ydl:
                        info = ydl.extract_info(candidate.page_url, download=False)
                except yt_dlp.utils.DownloadError as exc:
                    raise DownloadFailure(
                        candidate.source,
                        classify_yt_dlp_error(str(exc)),
                        str(exc),
                    ) from exc
                except (ConnectionError, TimeoutError) as exc:
                    raise DownloadFailure(
                        candidate.source, "network_error", str(exc)
                    ) from exc
                except OSError as exc:
                    raise DownloadFailure(
                        candidate.source, "download_io_error", str(exc)
                    ) from exc

                selection = _select_audio_quality(
                    info,
                    download_options.quality,
                )
                candidate.audio_quality_selection = selection
                if selection.status is AudioQualitySelectionStatus.SELECTED:
                    options["format"] = selection.format_id
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                result = ydl.download([candidate.page_url])
        except yt_dlp.utils.DownloadError as exc:
            error_code = classify_yt_dlp_error(str(exc))
            error_message = str(exc)
            if (
                download_options.mode is MediaMode.VIDEO
                and ffmpeg is None
                and error_code == "format_unavailable"
            ):
                error_code = "ffmpeg_required"
                error_message = (
                    "No single-file video in the requested container was available. "
                    "FFmpeg may allow yt-dlp to merge separate streams. "
                    f"'ffmpeg' is not installed or is not on PATH. {FFMPEG_INSTALL_HINT}"
                )
            raise DownloadFailure(
                candidate.source,
                error_code,
                error_message,
            ) from exc
        except (ConnectionError, TimeoutError) as exc:
            raise DownloadFailure(
                candidate.source, "network_error", str(exc)
            ) from exc
        except OSError as exc:
            raise DownloadFailure(
                candidate.source, "download_io_error", str(exc)
            ) from exc
        if result:
            raise DownloadFailure(
                candidate.source,
                "technical_error",
                "yt-dlp returned an error code.",
            )

        try:
            downloaded_files = [
                path
                for path in output_dir.iterdir()
                if path.is_file() and path.name.startswith(f"{file_stem}.")
            ]
        except OSError as exc:
            raise DownloadFailure(
                candidate.source, "download_io_error", str(exc)
            ) from exc
        expected_suffix = (
            f".{download_options.output_format.value}"
            if download_options.mode is MediaMode.VIDEO
            and isinstance(download_options.output_format, VideoContainer)
            else None
        )
        matching_files = [
            path
            for path in downloaded_files
            if path.suffix.lower() == expected_suffix
        ] if expected_suffix else []
        audio_files = [
            path
            for path in downloaded_files
            if path.suffix.lower() in HttpDownloader.audio_extensions
        ]
        if expected_suffix and not matching_files:
            raise DownloadFailure(
                candidate.source,
                "format_unavailable",
                f"yt-dlp did not produce the requested {expected_suffix[1:].upper()} container.",
            )
        if download_options.mode is MediaMode.AUDIO and not audio_files:
            raise DownloadFailure(
                candidate.source, "missing_output_file", "yt-dlp reported success but no audio file exists."
            )
        return (matching_files or audio_files)[0]


def _select_audio_quality(
    info: object,
    requested: AudioQuality,
) -> AudioQualitySelection:
    fallback = AudioQualitySelection(
        requested=requested,
        status=AudioQualitySelectionStatus.FALLBACK,
        reason=(
            "yt-dlp did not provide enough distinct, comparable audio format "
            "metadata; using its bestaudio selection."
        ),
    )
    if not isinstance(info, dict):
        return fallback

    formats = info.get("formats")
    duration = _positive_number(info.get("duration"))
    if not isinstance(formats, list):
        return fallback

    ranked_formats = []
    for item in formats:
        if not isinstance(item, dict):
            continue
        acodec = item.get("acodec")
        if acodec == "none":
            continue
        if not isinstance(acodec, str) or not acodec:
            continue
        vcodec = item.get("vcodec")
        if vcodec != "none":
            continue

        format_id = item.get("format_id")
        if not isinstance(format_id, (str, int)) or isinstance(format_id, bool):
            continue
        format_id = str(format_id)
        if not re.fullmatch(r"[A-Za-z0-9._-]+", format_id):
            continue

        abr = _positive_number(item.get("abr"))
        filesize = _positive_integer(item.get("filesize"))
        filesize_approx = _positive_integer(item.get("filesize_approx"))
        bitrate = abr
        if bitrate is None:
            size = filesize or filesize_approx
            if size is None or duration is None:
                continue
            bitrate = size * 8 / duration / 1000

        ranked_formats.append(
            (
                bitrate,
                format_id,
                abr,
                _positive_integer(item.get("asr")),
                acodec,
                filesize,
                filesize_approx,
            )
        )

    if not ranked_formats or len({item[0] for item in ranked_formats}) < 2:
        return fallback

    ranked_formats.sort(key=lambda item: item[0])
    if requested is AudioQuality.LOW:
        selected_index = 0
    elif requested is AudioQuality.MEDIUM:
        selected_index = len(ranked_formats) // 2
    else:
        selected_index = len(ranked_formats) - 1

    _, format_id, abr, asr, acodec, filesize, filesize_approx = ranked_formats[
        selected_index
    ]
    return AudioQualitySelection(
        requested=requested,
        status=AudioQualitySelectionStatus.SELECTED,
        reason=(
            "Selected by relative ranking using abr or file size per duration "
            "(low=min, medium=upper median, high=max); these are technical "
            "proxies, not perceptual guarantees."
        ),
        selection_level=requested,
        format_id=format_id,
        abr=abr,
        asr=asr,
        acodec=acodec,
        filesize=filesize,
        filesize_approx=filesize_approx,
    )


def _positive_number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _positive_integer(value: object) -> int | None:
    number = _positive_number(value)
    return int(number) if number is not None else None
