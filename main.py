import argparse
from pathlib import Path
import sys

from application import process_tracks
from models import (
    AudioQuality,
    DownloadOptions,
    MediaMode,
    PermissionState,
    TrackStatus,
)
from orchestrator import read_track_list, report_dict, write_report


EXIT_OK = 0
EXIT_INVALID_INPUT = 2
EXIT_NO_AUTHORIZED_SOURCE = 3
EXIT_PARTIAL_FAILURE = 4
EXIT_NO_COMPATIBLE_SOURCE = 5
EXIT_UNSUPPORTED_MEDIA_MODE = EXIT_NO_COMPATIBLE_SOURCE


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Recherche des chansons et télécharge celles autorisées."
    )
    parser.add_argument(
        "track_list",
        type=Path,
        help="Fichier UTF-8 : une ligne par chanson, artiste<TAB>titre",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("./musique"),
        help="Dossier de destination (défaut : ./musique)",
    )
    parser.add_argument(
        "--mode",
        type=str.lower,
        choices=[mode.value for mode in MediaMode],
        default=MediaMode.AUDIO.value,
        help="Type de média demandé : audio (défaut) ou video.",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        type=str.lower,
        choices=("mp3", "mp4", "webm"),
        help=(
            "Format audio MP3 ou conteneur vidéo MP4/WebM. "
            "Par défaut : MP3 en audio, MP4 en vidéo."
        ),
    )
    parser.add_argument(
        "--quality",
        type=str.lower,
        choices=[quality.value for quality in AudioQuality],
        help=(
            "Préférence du flux source (YouTube quand les métadonnées le permettent). "
            "MP3 VBR libmp3lame : low=q7, medium=q4, high=q2. Sans option : "
            "source bestaudio actuel et encodage medium."
        ),
    )
    parser.add_argument(
        "--authorize-youtube",
        action="append",
        default=[],
        metavar="VIDEO_ID",
        help=(
            "Attestez que vous avez l'autorisation de télécharger cette vidéo. "
            "Ce n'est pas une preuve de licence et ne contourne aucune restriction."
        ),
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="Chemin du rapport JSON (défaut : <output>/results.json)",
    )
    return parser


def parse_cli_args(
    argv: list[str] | None = None,
) -> tuple[argparse.Namespace, DownloadOptions]:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        options = DownloadOptions.from_values(
            args.mode, args.output_format, args.quality
        )
    except ValueError as exc:
        parser.error(str(exc))
    return args, options


def main() -> int:
    args, download_options = parse_cli_args()

    try:
        tracks, input_errors = read_track_list(args.track_list)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_INVALID_INPUT

    if not tracks and not input_errors:
        print("Le fichier ne contient aucune chanson.", file=sys.stderr)
        return EXIT_INVALID_INPUT

    output_dir = args.output.expanduser().resolve()
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Impossible de créer le dossier de sortie : {exc}", file=sys.stderr)
        return EXIT_INVALID_INPUT

    outcomes = process_tracks(
        tracks,
        output_dir,
        download_options,
        authorized_youtube_ids=set(args.authorize_youtube),
    )
    authorization_warnings = _authorization_warnings(
        outcomes, set(args.authorize_youtube)
    )
    report_path = (
        args.report.expanduser().resolve()
        if args.report
        else output_dir / "results.json"
    )
    try:
        write_report(
            report_path,
            report_dict(outcomes, input_errors, authorization_warnings),
        )
    except OSError as exc:
        print(f"Impossible d'écrire le rapport JSON : {exc}", file=sys.stderr)
        return EXIT_PARTIAL_FAILURE

    _print_summary(outcomes, input_errors, report_path, authorization_warnings)
    if any(
        outcome.status
        in {
            TrackStatus.SOURCE_ERROR,
            TrackStatus.DOWNLOAD_ERROR,
            TrackStatus.CONVERSION_ERROR,
        }
        or outcome.search_incomplete
        or any(failure.code != "missing_credentials" for failure in outcome.failures)
        for outcome in outcomes
    ):
        return EXIT_PARTIAL_FAILURE
    if input_errors:
        return EXIT_INVALID_INPUT
    if any(
        outcome.status
        in {TrackStatus.NO_AUTHORIZED_SOURCE, TrackStatus.NO_CONFIDENT_MATCH}
        for outcome in outcomes
    ):
        return EXIT_NO_AUTHORIZED_SOURCE
    if any(
        outcome.status
        in {
            TrackStatus.NO_COMPATIBLE_SOURCE,
            TrackStatus.UNSUPPORTED_MEDIA_MODE,
        }
        for outcome in outcomes
    ):
        return EXIT_NO_COMPATIBLE_SOURCE
    return EXIT_OK


def _authorization_warnings(outcomes, requested_ids: set[str]) -> list[dict]:
    candidates = [
        candidate
        for outcome in outcomes
        for candidate in outcome.candidates
        if candidate.source == "youtube"
    ]
    warnings = []
    for video_id in sorted(requested_ids):
        matching = [candidate for candidate in candidates if candidate.source_id == video_id]
        if not matching:
            warnings.append(
                {
                    "code": "youtube_authorization_target_not_found",
                    "video_id": video_id,
                    "message": "No matching YouTube search result was found; no download was authorized.",
                }
            )
        elif all(
            candidate.permission.state is PermissionState.DENIED
            for candidate in matching
        ):
            warnings.append(
                {
                    "code": "youtube_authorization_denied_by_source",
                    "video_id": video_id,
                    "message": "The source explicitly denied permission; user attestation cannot override it.",
                }
            )
    return warnings


def _print_summary(
    outcomes, input_errors, report_path: Path, authorization_warnings=None
) -> None:
    for outcome in outcomes:
        request = outcome.request
        print(f"[{outcome.status.value}] {request.artist} - {request.title}")
        if outcome.status in {
            TrackStatus.NO_COMPATIBLE_SOURCE,
            TrackStatus.UNSUPPORTED_MEDIA_MODE,
        }:
            print(
                "  Aucun résultat YouTube compatible n'est disponible pour le "
                "mode vidéo.",
                file=sys.stderr,
            )
        if outcome.downloaded_path:
            print(f"  Fichier : {outcome.downloaded_path}")
            best_match = outcome.candidates[0] if outcome.candidates else None
            if (
                best_match
                and outcome.selected_candidate
                and (
                    best_match.source != outcome.selected_candidate.source
                    or best_match.source_id != outcome.selected_candidate.source_id
                )
            ):
                print(
                    f"  Meilleur résultat non choisi : {best_match.title} "
                    f"({best_match.source}) — {best_match.page_url}"
                )
                print(
                    f"  Permission : {best_match.permission.state.value} — "
                    f"{best_match.permission.reason}"
                )
        elif outcome.selected_candidate:
            candidate = outcome.selected_candidate
            print(f"  Meilleur résultat : {candidate.page_url}")
            print(f"  Permission : {candidate.permission.state.value} — {candidate.permission.reason}")
        if (
            outcome.selected_candidate
            and outcome.selected_candidate.download_authorization
        ):
            print(
                "  Autorisation : attestation utilisateur "
                "(non vérifiée comme preuve de licence)"
            )
        for failure in outcome.failures:
            print(
                f"  Source {failure.source} ({failure.code}) : {failure.message}",
                file=sys.stderr,
            )
    for error in input_errors:
        print(
            f"Ligne {error['line_number']} ({error['code']}) : {error['message']}",
            file=sys.stderr,
        )
    for warning in authorization_warnings or []:
        print(
            f"Avertissement ({warning['code']}) pour {warning['video_id']} : "
            f"{warning['message']}",
            file=sys.stderr,
        )
    print(f"Rapport complet : {report_path}")


if __name__ == "__main__":
    raise SystemExit(main())
