import ipaddress
import os
import socket
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from models import Candidate, PermissionState


class DownloadFailure(Exception):
    def __init__(self, source: str, code: str, message: str):
        super().__init__(message)
        self.source = source
        self.code = code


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
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise DownloadFailure(
            source,
            "invalid_download_url",
            "Only public HTTPS URLs without embedded credentials are accepted.",
        )

    hostname = parsed.hostname.lower()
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

    def download(self, candidate: Candidate, output_dir: Path, file_stem: str) -> Path:
        if candidate.permission.state is not PermissionState.ALLOWED:
            raise DownloadFailure(
                candidate.source,
                "download_not_authorized",
                "The candidate does not have explicit download permission.",
            )
        if not candidate.download_url:
            raise DownloadFailure(
                candidate.source, "missing_download_url", "No direct download URL is available."
            )
        if urlparse(candidate.download_url).scheme != "https":
            raise DownloadFailure(
                candidate.source, "invalid_download_url", "Only HTTPS download URLs are accepted."
            )

        request = Request(
            candidate.download_url,
            headers={"User-Agent": "PlaylistAudioSearch/1.0"},
        )
        temporary_path = None
        try:
            with _safe_open(request, timeout=30, source=candidate.source) as response:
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
                    while chunk := response.read(64 * 1024):
                        temporary_file.write(chunk)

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
                candidate.source, "http_error", f"HTTP {exc.code}: {exc.reason}"
            ) from exc
        except FileExistsError as exc:
            raise DownloadFailure(
                candidate.source,
                "file_exists",
                f"Refusing to overwrite existing file: {output_path.name}",
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise DownloadFailure(candidate.source, "download_error", str(exc)) from exc
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink()


class YtDlpDownloader:
    def download(self, candidate: Candidate, output_dir: Path, file_stem: str) -> Path:
        if candidate.permission.state is not PermissionState.ALLOWED:
            raise DownloadFailure(
                candidate.source,
                "download_not_authorized",
                "The candidate does not have explicit download permission.",
            )
        if not candidate.download_url:
            raise DownloadFailure(
                candidate.source, "missing_download_url", "No authorized URL is available."
            )

        try:
            from yt_dlp import YoutubeDL
        except ModuleNotFoundError as exc:
            if exc.name != "yt_dlp":
                raise
            raise DownloadFailure(
                candidate.source,
                "missing_dependency",
                "yt-dlp is missing; install it with 'python -m pip install -r requirements.txt'.",
            ) from exc

        template = str(output_dir / f"{file_stem}.%(ext)s")
        options = {
            "format": "bestaudio",
            "noplaylist": True,
            "outtmpl": template,
            "windowsfilenames": True,
        }
        with YoutubeDL(options) as ydl:
            result = ydl.download([candidate.download_url])
        if result:
            raise DownloadFailure(candidate.source, "yt_dlp_error", "yt-dlp returned an error.")

        downloaded_files = [
            path
            for path in output_dir.iterdir()
            if path.is_file() and path.name.startswith(f"{file_stem}.")
        ]
        audio_files = [
            path
            for path in downloaded_files
            if path.suffix.lower() in HttpDownloader.audio_extensions
        ]
        if not audio_files:
            raise DownloadFailure(
                candidate.source, "missing_output_file", "yt-dlp reported success but no audio file exists."
            )
        return audio_files[0]
