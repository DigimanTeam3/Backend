"""Catalog missions for events without missions (D11): `python -m pipelines.assign_missions`.

    [--dry-run]          read and decide, write nothing
    [--event ID ...]     only these events (an event with missions is reported as skipped)
    [--limit N]          at most N events
    [--report PATH]      JSON with every decision (no secret in it)

Each target event gets one photo and one text mission (`source = 'catalog'`), chosen by the
local decision model among the missions that fit its kind, or by the rule when the model fails.
An event that has any mission row is never touched, so a second run is a no-op.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.time import now_kst
from app.db.supabase import get_supabase
from app.services import mission_assignment
from app.services.mission_assignment import make_decider
from pipelines import seoul_ingest

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_CONFIGURED = 2


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipelines.assign_missions",
        description="Give every event without missions one photo and one text catalog mission.",
    )
    parser.add_argument("--dry-run", action="store_true", help="decide but write nothing")
    parser.add_argument("--event", type=int, nargs="+", metavar="ID", help="only these events")
    parser.add_argument("--limit", type=_positive, metavar="N", help="at most N events")
    parser.add_argument("--report", type=Path, metavar="PATH", help="write a JSON report")
    return parser


def _write_report(
    path: Path, run: mission_assignment.AssignmentRun, model: str, base_url: str, dry_run: bool
) -> None:
    data = {
        "generated_at": now_kst().isoformat(timespec="seconds"),
        "model": model,
        "base_url": base_url,
        "dry_run": dry_run,
        "counts": run.counts.__dict__,
        "per_key": run.per_key,
        "skipped_event_ids": run.skipped_ids,
        "events": [
            {
                "id": a.event_id,
                "kind": a.kind,
                "photo": a.photo.as_report(),
                "text": a.text.as_report(),
            }
            for a in run.assignments
        ],
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _run(args: argparse.Namespace) -> int:
    try:  # a broken catalog stops the run before the database is opened
        catalog = mission_assignment.load_catalog()
    except mission_assignment.CatalogError as exc:
        print(f"error: mission catalog: {exc}", file=sys.stderr)
        return EXIT_FAILED
    settings = get_settings()
    try:
        client = get_supabase()
    except AppError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return EXIT_NOT_CONFIGURED

    decider = make_decider(
        settings.decision_api_base_url,
        settings.decision_model,
        timeout=settings.decision_timeout_seconds,
    )
    try:
        run = mission_assignment.assign_missions(
            client,
            catalog,
            decider,
            event_ids=args.event,
            limit=args.limit,
            dry_run=args.dry_run,
        )
    except Exception as exc:  # a database error stops the run
        print(f"error: database: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILED

    if args.report:
        _write_report(
            args.report, run, settings.decision_model, settings.decision_api_base_url, args.dry_run
        )
    for key, count in run.per_key.items():
        print(f"{key}={count}")
    if run.model_stopped:
        print(
            f"decision model: stopped after {mission_assignment.MAX_DECISION_FAILURES} "
            "consecutive failures; the rule answered the rest"
        )
    label = "mission assignment (dry run)" if args.dry_run else "mission assignment"
    print(f"{label}: {run.counts.summary(args.dry_run)}")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    with seoul_ingest.quiet_http_logs():
        return _run(args)


if __name__ == "__main__":
    sys.exit(main())
