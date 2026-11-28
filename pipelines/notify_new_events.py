"""New-event LINE alerts (D9): `python -m pipelines.notify_new_events`.

    --since <ISO time> [--dry-run]       alerts for events created at or after that time
    --test-user <userId> --event <id>    write one notification for that user and event
                                         and push it (limits do not apply)

The push is skipped when `LINE_MESSAGING_CHANNEL_ACCESS_TOKEN` is empty; rows are
still written. `run_seed` calls `notify_since` as its last step.
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.time import KST
from app.db.supabase import get_supabase
from app.services import event_alerts
from app.services.line_messaging import make_pusher
from pipelines import seoul_ingest

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_CONFIGURED = 2


def notify_since(
    client: Any, settings: Settings, since: datetime, *, dry_run: bool = False
) -> event_alerts.AlertCounts:
    events = event_alerts.new_events_since(client, since)
    return event_alerts.notify_events(
        client,
        events,
        push=None if dry_run else make_pusher(settings.line_messaging_channel_access_token),
        frontend_base_url=settings.frontend_base_url,
        max_per_user=settings.alert_max_per_user,
        max_per_run=settings.alert_max_per_run,
        max_rows_per_user=settings.alert_max_rows_per_user,
        dry_run=dry_run,
    )


def _iso_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an ISO-8601 time") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=KST)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipelines.notify_new_events",
        description="Write notifications and push LINE messages for new events "
        "that match a saved condition.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--since", type=_iso_time, metavar="ISO", help="events created since then")
    mode.add_argument("--test-user", type=int, metavar="USER_ID", help="one test notification")
    parser.add_argument("--event", type=int, metavar="EVENT_ID", help="event for --test-user")
    parser.add_argument("--dry-run", action="store_true", help="write and send nothing")
    return parser


def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        client = get_supabase()
    except AppError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return EXIT_NOT_CONFIGURED

    if args.test_user is not None:
        result = event_alerts.notify_test_user(
            client,
            args.test_user,
            args.event,
            push=make_pusher(settings.line_messaging_channel_access_token),
            frontend_base_url=settings.frontend_base_url,
        )
        print(
            f"test alert: notification={result['notificationId']} "
            f"created={result['created']} pushed={result['pushed']} "
            f"reason={result['reason'] or '-'}"
        )
        return EXIT_OK if result["pushed"] else EXIT_FAILED

    counts = notify_since(client, settings, args.since, dry_run=args.dry_run)
    label = "line alerts (dry run)" if args.dry_run else "line alerts"
    print(f"{label}: {counts.summary()}")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.test_user is not None and args.event is None:
        parser.error("--test-user needs --event")
    if args.test_user is not None and args.dry_run:
        parser.error("--dry-run does not apply to --test-user")
    with seoul_ingest.quiet_http_logs():
        try:
            return _run(args)
        except LookupError as exc:
            print(f"error: {exc.args[0]}", file=sys.stderr)
            return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
