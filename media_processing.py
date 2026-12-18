import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from download_errors import DownloadFailure
from models import (
    AudioFormat,
    AudioQuality,
    DownloadOptions,
    MediaMode,
    VideoContainer,
)


FFMPEG_INSTALL_HINT = (
    "Install FFmpeg and make sure 'ffmpeg' is available on PATH "
    "(Ubuntu/Debian: 'sudo apt install ffmpeg'; macOS: 'brew install ffmpeg'; "
    "Windows: install FFmpeg and add its bin directory to PATH)."
)


def find_ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


def find_ffprobe() -> str | None:
    return shutil.which("ffprobe")


MP3_VBR_QUALITY = {
    AudioQuality.LOW: 7,
    AudioQuality.MEDIUM: 4,
    AudioQuality.HIGH: 2,
}


def effective_audio_quality(download_options: DownloadOptions) -> AudioQuality:
    return download_options.quality or AudioQuality.MEDIUM


class MediaProcessor:
    def process(
        self,
        source_path: Path,
        output_dir: Path,
        file_stem: str,
        download_options: DownloadOptions,
    ) -> Path:
        if download_options.mode is MediaMode.AUDIO:
            target_format = download_options.output_format
            if not isinstance(target_format, AudioFormat):
                raise DownloadFailure(
                    "media",
                    "invalid_media_format",
                    "AUDIO mode accepts only MP3.",
                )
            target_extension = f".{target_format.value}"
            output_path = output_dir / f"{file_stem}{target_extension}"
            if (
                source_path.suffix.lower() == target_extension
                and self._is_mp3_audio(source_path)
            ):
                return self._publish(source_path, output_path)
            self._transcode_audio(
                source_path,
                output_path,
                target_format,
                effective_audio_quality(download_options),
            )
            return output_path

        target_format = download_options.output_format
        if not isinstance(target_format, VideoContainer):
            raise DownloadFailure(
                "media",
                "invalid_media_format",
                "VIDEO mode accepts only MP4 or WebM.",
            )
        target_extension = f".{target_format.value}"
        output_path = output_dir / f"{file_stem}{target_extension}"
        if source_path.suffix.lower() == target_extension:
            return self._publish(source_path, output_path)
        self._remux_video(source_path, output_path, target_format)
        return output_path

    def _transcode_audio(
        self,
        source_path: Path,
        output_path: Path,
        target_format: AudioFormat,
        quality: AudioQuality,
    ) -> None:
        ffmpeg = self._require_ffmpeg(source_path)
        if target_format is not AudioFormat.MP3:
            raise DownloadFailure(
                "media", "invalid_media_format", "Only MP3 audio output is supported."
            )
        self._run_ffmpeg(
            ffmpeg,
            [
                "-i",
                str(source_path),
                "-vn",
                "-codec:a",
                "libmp3lame",
                "-q:a",
                str(MP3_VBR_QUALITY[quality]),
                "-f",
                "mp3",
            ],
            output_path,
        )

    @staticmethod
    def _is_mp3_audio(source_path: Path) -> bool:
        ffprobe = find_ffprobe()
        if ffprobe is None:
            return False
        try:
            result = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "format=format_name:stream=codec_name",
                    "-of",
                    "json",
                    str(source_path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DownloadFailure(
                "media", "media_probe_error", f"Could not inspect {source_path.name}: {exc}"
            ) from exc
        if result.returncode:
            return False
        try:
            probe = json.loads(result.stdout)
        except json.JSONDecodeError:
            return False
        streams = probe.get("streams") if isinstance(probe, dict) else None
        container = probe.get("format") if isinstance(probe, dict) else None
        codec = (
            streams[0].get("codec_name")
            if isinstance(streams, list)
            and streams
            and isinstance(streams[0], dict)
            else None
        )
        format_name = (
            container.get("format_name")
            if isinstance(container, dict)
            else None
        )
        return (
            codec == "mp3"
            and isinstance(format_name, str)
            and "mp3" in format_name.split(",")
        )

    def _remux_video(
        self,
        source_path: Path,
        output_path: Path,
        target_format: VideoContainer,
    ) -> None:
        ffmpeg = self._require_ffmpeg(source_path)
        self._run_ffmpeg(
            ffmpeg,
            ["-i", str(source_path), "-map", "0", "-c", "copy", "-f", target_format.value],
            output_path,
        )

    @staticmethod
    def _require_ffmpeg(source_path: Path) -> str:
        ffmpeg = find_ffmpeg()
        if ffmpeg is None:
            raise DownloadFailure(
                "media",
                "missing_dependency",
                f"FFmpeg is required to process {source_path.name}. {FFMPEG_INSTALL_HINT}",
            )
        return ffmpeg

    @staticmethod
    def _run_ffmpeg(ffmpeg: str, arguments: list[str], output_path: Path) -> None:
        if output_path.exists():
            raise DownloadFailure(
                "media",
                "file_exists",
                f"Refusing to overwrite existing file: {output_path.name}",
            )
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=".media-process-",
                suffix=output_path.suffix,
                dir=output_path.parent,
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
            result = subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    *arguments,
                    str(temporary_path),
                ],
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            if result.returncode:
                detail = result.stderr.strip() or "FFmpeg returned an error."
                raise DownloadFailure(
                    "media", "media_processing_error", detail
                )
            if not temporary_path.is_file() or temporary_path.stat().st_size == 0:
                raise DownloadFailure(
                    "media",
                    "media_processing_error",
                    "FFmpeg completed without producing a non-empty output file.",
                )
            os.link(temporary_path, output_path)
        except DownloadFailure:
            raise
        except FileExistsError as exc:
            raise DownloadFailure(
                "media",
                "file_exists",
                f"Refusing to overwrite existing file: {output_path.name}",
            ) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DownloadFailure("media", "media_processing_error", str(exc)) from exc
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink()

    @staticmethod
    def _publish(source_path: Path, output_path: Path) -> Path:
        if source_path.resolve() == output_path.resolve():
            return output_path
        try:
            os.link(source_path, output_path)
        except FileExistsError as exc:
            raise DownloadFailure(
                "media",
                "file_exists",
                f"Refusing to overwrite existing file: {output_path.name}",
            ) from exc
        except OSError as exc:
            raise DownloadFailure("media", "media_processing_error", str(exc)) from exc
        return output_path
