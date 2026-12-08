import argparse
from pathlib import Path
import sys

from models import TrackStatus
from orchestrator import read_track_list, report_dict, run_batch, write_report
from sources.registry import default_connectors


EXIT_OK = 0
EXIT_INVALID_INPUT = 2
EXIT_NO_AUTHORIZED_SOURCE = 3
EXIT_PARTIAL_FAILURE = 4


def main() -> int:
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
        "--report",
        type=Path,
        help="Chemin du rapport JSON (défaut : <output>/results.json)",
    )
    args = parser.parse_args()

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

    outcomes = run_batch(tracks, default_connectors(), output_dir)
    report_path = (
        args.report.expanduser().resolve()
        if args.report
        else output_dir / "results.json"
    )
    try:
        write_report(report_path, report_dict(outcomes, input_errors))
    except OSError as exc:
        print(f"Impossible d'écrire le rapport JSON : {exc}", file=sys.stderr)
        return EXIT_PARTIAL_FAILURE

    _print_summary(outcomes, input_errors, report_path)
    if any(
        outcome.status
        in {TrackStatus.NO_AUTHORIZED_SOURCE, TrackStatus.NO_CONFIDENT_MATCH}
        and not outcome.search_incomplete
        for outcome in outcomes
    ):
        return EXIT_NO_AUTHORIZED_SOURCE
    if any(
        outcome.status in {TrackStatus.SOURCE_ERROR, TrackStatus.DOWNLOAD_ERROR}
        or outcome.search_incomplete
        or any(failure.code != "missing_credentials" for failure in outcome.failures)
        for outcome in outcomes
    ):
        return EXIT_PARTIAL_FAILURE
    if any(
        outcome.status
        in {TrackStatus.NO_AUTHORIZED_SOURCE, TrackStatus.NO_CONFIDENT_MATCH}
        for outcome in outcomes
    ):
        return EXIT_NO_AUTHORIZED_SOURCE
    if input_errors:
        return EXIT_INVALID_INPUT
    return EXIT_OK


def _print_summary(outcomes, input_errors, report_path: Path) -> None:
    for outcome in outcomes:
        request = outcome.request
        print(f"[{outcome.status.value}] {request.artist} - {request.title}")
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
    print(f"Rapport complet : {report_path}")


if __name__ == "__main__":
    raise SystemExit(main())
