from pathlib import Path

from models import DownloadOptions, TrackOutcome, TrackRequest
from orchestrator import run_batch
from sources.base import SearchConnector
from sources.registry import default_connectors


def process_tracks(
    tracks: list[TrackRequest],
    output_dir: Path,
    download_options: DownloadOptions = DownloadOptions(),
    connectors: list[SearchConnector] | None = None,
    authorized_youtube_ids: set[str] | None = None,
) -> list[TrackOutcome]:
    active_connectors = default_connectors() if connectors is None else connectors
    return run_batch(
        tracks,
        active_connectors,
        output_dir,
        download_options,
        authorized_youtube_ids or set(),
    )
