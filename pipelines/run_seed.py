"""Seed and ingest entry point: `python -m pipelines.run_seed`.

Steps, each reporting its counts:

1. always: the KOREC Shinchon indoor demo event and its two required missions
   (same values as `supabase/migrations/0003_seed_korec_demo.sql`)
2. when `SEOUL_OPEN_API_KEY` is set: fetch the Seoul OA-15486 feed and upsert `events`
   (`source='seoul_culture'`)
3. when `SEOUL_OPEN_API_KEY` is set: the Seoul OA-2269 reservation feed
   (`source='seoul_reservation'`)
4. the popup-map-kr pop-up store feed, no key (`source='popup_map_kr'`)
5. when `TOUR_API_KEY` is set: KTO TourAPI Japanese festivals in Seoul (`source='kto_tour'`)
6. hand-checked rows from `pipelines/data/curated_events.json` (`source='curated'`)
7. when `OPENAI_API_KEY` is set: Japanese titles for a bounded number of events
   of every ingested source that have none, then (`pipelines.translate_details`) Japanese
   address, hours, fee, how-to-join and description texts where those are empty
8. LINE alerts for the events created by this run that match a saved condition
   (`pipelines.notify_new_events`; the push is skipped without
   `LINE_MESSAGING_CHANNEL_ACCESS_TOKEN`)

Every step has a `--skip-*` flag, and `--dry-run` writes nothing in any of them.

Running it again creates no duplicates. Do not run two copies at the same time:
`missions` has no unique key, so the check-then-insert here is not atomic.
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.time import KST, now_kst
from app.db.supabase import get_supabase
from pipelines import (
    curated_seed,
    notify_new_events,
    popup_ingest,
    seoul_ingest,
    seoul_reservation_ingest,
    tour_ingest,
    translate_details,
)
from pipelines.seoul_ingest import TRANSLATE_DEFAULT_LIMIT, SeoulApiError

DEMO_SOURCE = "seed"
DEMO_EXTERNAL_ID = "demo-korec-shinchon-2026"

# Column for column the row inserted by 0003_seed_korec_demo.sql.
DEMO_EVENT: dict[str, Any] = {
    "source": DEMO_SOURCE,
    "external_id": DEMO_EXTERNAL_ID,
    "title": "신촌 한일 컬처 데모 페스타",
    "title_ja": "新村・日韓カルチャー体験フェスタ",
    "category": "festival",
    "raw_category": "한일교류",
    "area": "mapo-seodaemun",
    "region": "서대문구",
    "start_date": "2026-11-26T00:00:00+09:00",
    "end_date": "2026-12-05T23:59:00+09:00",
    "venue_name": "KOREC 신촌",
    "venue_name_ja": "KOREC 新村",
    "address": "서울특별시 서대문구 명물길 46, 4·5층",
    "address_ja": "ソウル特別市 西大門区 名物キル 46, 4・5階",
    "hours": "매일 09:30 – 20:00",
    "hours_ja": "毎日 09:30 – 20:00",
    "is_free": True,
    "fee": None,
    "fee_ja": None,
    "reservation_required": False,
    "how_to_join": "현장 방문 후 개찰 인증을 눌러 참여하세요",
    "how_to_join_ja": "会場に着いたら「改札できます」を押して参加してください",
    "description": (
        "KOREC 신촌에서 진행되는 한일 청년 문화 교류 및 해커톤 현장 체험 데모 행사입니다."
    ),
    "description_ja": (
        "KOREC新村で開催される日韓カルチャー交流＆ハッカソン現地体験デモイベントです。"
    ),
    "lat": 37.558514,
    "lng": 126.939060,
    "verification_radius": 500,
    "organizer": "KOREC / DigiMan Team 3",
}

# The columns the SQL seed's `ON CONFLICT ... DO UPDATE` refreshes (plus `updated_at`).
DEMO_EVENT_REFRESH_COLUMNS: tuple[str, ...] = (
    "title_ja",
    "start_date",
    "end_date",
    "lat",
    "lng",
    "verification_radius",
)

# `event_id` is added at write time. Rows are matched on `(event_id, sort_order)`.
DEMO_MISSIONS: list[dict[str, Any]] = [
    {
        "title": "행사장 포토존 인증샷",
        "title_ja": "会場のフォトスポットを撮ろう",
        "description": "행사장 분위기를 담은 사진 1장을 올려주세요.",
        "description_ja": "会場の雰囲気が伝わる写真を1枚アップしよう！",
        "difficulty": "easy",
        "verification_method": "photo",
        "required": True,
        "is_published": True,
        "source": "manual",
        "sort_order": 1,
    },
    {
        "title": "오늘의 한 줄 소감 남기기",
        "title_ja": "今日のひとこと感想を書こう",
        "description": "행사에 참여한 소감을 200자 이내로 남겨주세요.",
        "description_ja": "参加した感想を200文字以内で残そう！",
        "difficulty": "easy",
        "verification_method": "text",
        "required": True,
        "is_published": True,
        "source": "manual",
        "sort_order": 2,
    },
]

# Sources whose rows the translation step fills in when `title_ja` is empty.
TRANSLATE_SOURCES: tuple[str, ...] = (
    seoul_ingest.SOURCE,
    seoul_reservation_ingest.SOURCE,
    popup_ingest.SOURCE,
    tour_ingest.SOURCE,
    curated_seed.SOURCE,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_CONFIGURED = 2


def seed_demo(client: Any, *, now: datetime | None = None) -> dict[str, int]:
    """Insert the demo event and its missions, or refresh the event when it exists.

    Returns `{"event_inserted", "event_updated", "missions_inserted", "missions_existing"}`.
    """
    found = (
        client.table("events")
        .select("id")
        .eq("source", DEMO_SOURCE)
        .eq("external_id", DEMO_EXTERNAL_ID)
        .limit(1)
        .execute()
    )
    if found.data:
        event_id = found.data[0]["id"]
        patch = {column: DEMO_EVENT[column] for column in DEMO_EVENT_REFRESH_COLUMNS}
        patch["updated_at"] = (now or now_kst()).astimezone(KST).isoformat(timespec="seconds")
        client.table("events").update(patch).eq("id", event_id).execute()
        event_inserted, event_updated = 0, 1
    else:
        created = client.table("events").insert(dict(DEMO_EVENT)).execute()
        event_id = created.data[0]["id"]
        event_inserted, event_updated = 1, 0

    sort_orders = [mission["sort_order"] for mission in DEMO_MISSIONS]
    existing = (
        client.table("missions")
        .select("sort_order")
        .eq("event_id", event_id)
        .in_("sort_order", sort_orders)
        .execute()
    )
    present = {row["sort_order"] for row in (existing.data or [])}
    missing = [
        {**mission, "event_id": event_id}
        for mission in DEMO_MISSIONS
        if mission["sort_order"] not in present
    ]
    if missing:
        client.table("missions").insert(missing).execute()
    return {
        "event_inserted": event_inserted,
        "event_updated": event_updated,
        "missions_inserted": len(missing),
        "missions_existing": len(DEMO_MISSIONS) - len(missing),
    }


def _secrets(settings: Settings) -> tuple[str, ...]:
    return (
        settings.supabase_service_role_key,
        settings.supabase_anon_key,
        settings.seoul_open_api_key,
        settings.tour_api_key,
        settings.openai_api_key,
        settings.line_messaging_channel_access_token,
    )


def _describe(exc: Exception, settings: Settings) -> str:
    """One line for an unexpected error: its class and, when present, a database error code.

    The exception text is left out for anything but a PostgREST error, because
    an HTTP client error carries the request URL.
    """
    code = getattr(exc, "code", None)
    message = getattr(exc, "message", None)
    if isinstance(code, str) and isinstance(message, str):
        line = " ".join(f"{type(exc).__name__} {code}: {message}".split())
        return seoul_ingest.redact(line, *_secrets(settings))
    return type(exc).__name__


def _error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipelines.run_seed",
        description=(
            "Seed the KOREC Shinchon demo event and its two missions, then ingest Seoul "
            "cultural events and Seoul reservation programmes (when SEOUL_OPEN_API_KEY is "
            "set), pop-up stores, Korea Tourism festivals in Japanese (when TOUR_API_KEY is "
            "set) and hand-checked curated rows, and add Japanese titles (when OPENAI_API_KEY "
            "is set). Safe to run again."
        ),
    )
    parser.add_argument(
        "--skip-seoul", action="store_true", help="do not fetch the Seoul OA-15486 feed"
    )
    parser.add_argument(
        "--skip-reservation",
        action="store_true",
        help="do not fetch the Seoul OA-2269 reservation feed",
    )
    parser.add_argument(
        "--skip-popup", action="store_true", help="do not fetch the popup-map-kr feed"
    )
    parser.add_argument(
        "--skip-tour", action="store_true", help="do not fetch KTO TourAPI festivals"
    )
    parser.add_argument(
        "--skip-curated", action="store_true", help="do not load the curated rows file"
    )
    parser.add_argument(
        "--curated-file",
        type=Path,
        default=curated_seed.DATA_PATH,
        metavar="PATH",
        help="curated rows to load (default: pipelines/data/curated_events.json)",
    )
    parser.add_argument(
        "--skip-translate",
        action="store_true",
        help="do not translate titles or detail texts to Japanese",
    )
    parser.add_argument(
        "--max-rows",
        type=_positive_int,
        default=None,
        metavar="N",
        help="fetch at most N rows of each feed (default: all)",
    )
    parser.add_argument(
        "--include-ended",
        action="store_true",
        help="also store events that have already ended (default: leave them out)",
    )
    parser.add_argument(
        "--include-paid",
        action="store_true",
        help="reservation feed: also store paid programmes (default: free only)",
    )
    parser.add_argument(
        "--include-closed",
        action="store_true",
        help="reservation feed: also store programmes that can no longer be booked",
    )
    parser.add_argument(
        "--include-unmapped-classes",
        action="store_true",
        help="reservation feed: also store classes with no category, as festival",
    )
    parser.add_argument(
        "--translate-limit",
        type=_non_negative_int,
        default=TRANSLATE_DEFAULT_LIMIT,
        metavar="N",
        help=f"translate at most N events per run (default: {TRANSLATE_DEFAULT_LIMIT}; 0 = none)",
    )
    parser.add_argument(
        "--translate-details-limit",
        type=_non_negative_int,
        default=translate_details.DEFAULT_LIMIT,
        metavar="N",
        help="translate at most N distinct detail texts per run "
        f"(default: {translate_details.DEFAULT_LIMIT}; 0 = none)",
    )
    parser.add_argument(
        "--skip-notify", action="store_true", help="do not send new-event LINE alerts"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="write nothing: fetch and parse only, then report what would be written",
    )
    return parser


def _ingest_seoul(client: Any, settings: Settings, args: argparse.Namespace) -> None:
    rows = seoul_ingest.fetch_all(settings.seoul_open_api_key, max_rows=args.max_rows)
    events, stats = seoul_ingest.transform_rows(rows, include_ended=args.include_ended)
    summary = (
        f"fetched={stats['fetched']} dropped={stats['dropped']} ended={stats['ended']} "
        f"without_coords={stats['without_coords']}"
    )
    if args.dry_run:
        unique = len(seoul_ingest.dedupe_events(events))
        print(f"seoul ingest (dry run): {summary} would_write={unique}")
        return
    counts = seoul_ingest.upsert_events(client, events)
    print(
        f"seoul ingest: {summary} duplicates={counts['duplicates']} "
        f"inserted={counts['inserted']} updated={counts['updated']}"
    )


def _ingest_reservation(client: Any, settings: Settings, args: argparse.Namespace) -> None:
    rows = seoul_reservation_ingest.fetch_all(settings.seoul_open_api_key, max_rows=args.max_rows)
    events, stats = seoul_reservation_ingest.transform_rows(
        rows,
        include_ended=args.include_ended,
        include_paid=args.include_paid,
        include_closed=args.include_closed,
        include_unmapped=args.include_unmapped_classes,
    )
    summary = seoul_reservation_ingest.format_stats(stats)
    if args.dry_run:
        unique = len(seoul_ingest.dedupe_events(events))
        print(f"seoul reservation (dry run): {summary} would_write={unique}")
        return
    counts = seoul_ingest.upsert_events(client, events)
    print(
        f"seoul reservation: {summary} duplicates={counts['duplicates']} "
        f"inserted={counts['inserted']} updated={counts['updated']}"
    )


def _ingest_popup(client: Any, args: argparse.Namespace) -> None:
    records = popup_ingest.fetch_records()
    if args.max_rows is not None:
        records = records[: args.max_rows]
    events, stats = popup_ingest.transform_records(records, include_ended=args.include_ended)
    summary = popup_ingest.format_stats(stats)
    if args.dry_run:
        unique = len(seoul_ingest.dedupe_events(events))
        print(f"popup ingest (dry run): {summary} would_write={unique}")
        return
    counts = seoul_ingest.upsert_events(client, events)
    print(
        f"popup ingest: {summary} duplicates={counts['duplicates']} "
        f"inserted={counts['inserted']} updated={counts['updated']}"
    )


def _ingest_tour(client: Any, settings: Settings, args: argparse.Namespace) -> None:
    items = tour_ingest.fetch_festivals(settings.tour_api_key, max_rows=args.max_rows)
    events, stats = tour_ingest.transform_items(items, include_ended=args.include_ended)
    summary = tour_ingest.format_stats(stats)
    if args.dry_run:
        unique = len(seoul_ingest.dedupe_events(events))
        print(f"kto tour (dry run): {summary} would_write={unique}")
        return
    counts = seoul_ingest.upsert_events(client, events)
    print(
        f"kto tour: {summary} duplicates={counts['duplicates']} "
        f"inserted={counts['inserted']} updated={counts['updated']}"
    )


def _seed_curated(client: Any, args: argparse.Namespace) -> None:
    events = curated_seed.load_curated(args.curated_file)
    summary = f"rows={len(events)} ended={curated_seed.count_ended(events)}"
    if args.dry_run:
        print(f"curated seed (dry run): {summary} would_write={len(events)}")
        return
    counts = seoul_ingest.upsert_events(client, events)
    print(f"curated seed: {summary} inserted={counts['inserted']} updated={counts['updated']}")


def _step(name: str, action: Any, settings: Settings) -> bool:
    """Run one ingest step. Returns False, after one error line, when it failed."""
    try:
        action()
    except (
        SeoulApiError,
        popup_ingest.PopupApiError,
        tour_ingest.TourApiError,
        curated_seed.CuratedDataError,
    ) as exc:
        _error(f"{name} failed: {seoul_ingest.redact(str(exc), *_secrets(settings))}")
        return False
    except Exception as exc:
        _error(f"{name} failed: {_describe(exc, settings)}")
        return False
    return True


def _run(args: argparse.Namespace) -> int:
    settings = get_settings()

    client: Any = None
    if not args.dry_run:
        try:
            client = get_supabase()
        except AppError as exc:
            _error(exc.message)
            return EXIT_NOT_CONFIGURED

    exit_code = EXIT_OK
    started = now_kst()  # events created from here on are this run's new events

    # 1. Demo event and missions (INV-10): always.
    if args.dry_run:
        print(f"demo seed (dry run): would write 1 event and {len(DEMO_MISSIONS)} missions")
    else:
        try:
            demo = seed_demo(client)
        except Exception as exc:
            _error(f"demo seed failed: {_describe(exc, settings)}")
            return EXIT_FAILED
        print(
            f"demo seed: event inserted={demo['event_inserted']} "
            f"updated={demo['event_updated']}, missions inserted={demo['missions_inserted']} "
            f"existing={demo['missions_existing']}"
        )

    # 2. Seoul OA-15486.
    if args.skip_seoul:
        print("seoul ingest: skipped (--skip-seoul)")
    elif not settings.seoul_open_api_key:
        print("seoul ingest: skipped (SEOUL_OPEN_API_KEY is not set)")
    else:
        try:
            _ingest_seoul(client, settings, args)
        except SeoulApiError as exc:
            _error(f"seoul ingest failed: {exc}")
            exit_code = EXIT_FAILED
        except Exception as exc:
            _error(f"seoul ingest failed: {_describe(exc, settings)}")
            exit_code = EXIT_FAILED

    # 3. Seoul OA-2269 reservation programmes.
    if args.skip_reservation:
        print("seoul reservation: skipped (--skip-reservation)")
    elif not settings.seoul_open_api_key:
        print("seoul reservation: skipped (SEOUL_OPEN_API_KEY is not set)")
    elif not _step(
        "seoul reservation", lambda: _ingest_reservation(client, settings, args), settings
    ):
        exit_code = EXIT_FAILED

    # 4. popup-map-kr pop-up stores (no key).
    if args.skip_popup:
        print("popup ingest: skipped (--skip-popup)")
    elif not _step("popup ingest", lambda: _ingest_popup(client, args), settings):
        exit_code = EXIT_FAILED

    # 5. KTO TourAPI festivals in Japanese.
    if args.skip_tour:
        print("kto tour: skipped (--skip-tour)")
    elif not settings.tour_api_key:
        print("kto tour: skipped (TOUR_API_KEY is not set)")
    elif not _step("kto tour", lambda: _ingest_tour(client, settings, args), settings):
        exit_code = EXIT_FAILED

    # 6. Hand-checked curated rows (a file that fails validation writes nothing).
    if args.skip_curated:
        print("curated seed: skipped (--skip-curated)")
    elif not _step("curated seed", lambda: _seed_curated(client, args), settings):
        exit_code = EXIT_FAILED

    # 7. Japanese titles. This step never fails the run.
    if args.skip_translate or args.translate_limit == 0:
        print("ja translation: skipped")
    elif not settings.openai_api_key:
        print("ja translation: skipped (OPENAI_API_KEY is not set)")
    elif args.dry_run:
        print(f"ja translation (dry run): would translate up to {args.translate_limit} events")
    else:
        counts = seoul_ingest.translate_missing_ja(
            client, limit=args.translate_limit, sources=TRANSLATE_SOURCES
        )
        print(
            f"ja translation: selected={counts['selected']} "
            f"translated={counts['translated']} failed={counts['failed']}"
        )

    # 7b. Japanese detail texts (address, hours, fee, how to join, description), after
    # the titles. This step never fails the run.
    if args.skip_translate or args.translate_details_limit == 0:
        print("ja details: skipped")
    elif not settings.openai_api_key:
        print("ja details: skipped (OPENAI_API_KEY is not set)")
    elif args.dry_run:
        print(f"ja details (dry run): would translate up to {args.translate_details_limit} texts")
    else:
        try:
            details = translate_details.translate_details(
                client,
                translate_details.make_openai_client(settings),
                sources=TRANSLATE_SOURCES,
                model=settings.openai_model,
                limit=args.translate_details_limit,
            )
            print(f"ja details: {details.summary(dry_run=False)}")
        except Exception as exc:
            _error(f"ja details failed: {_describe(exc, settings)}")

    # 8. New-event LINE alerts. This step never fails the run.
    if args.skip_notify:
        print("line alerts: skipped (--skip-notify)")
    elif args.dry_run:
        print("line alerts (dry run): nothing was written, so no event is new")
    else:
        try:
            counts = notify_new_events.notify_since(client, settings, started)
            print(f"line alerts: {counts.summary()}")
        except Exception as exc:
            _error(f"line alerts failed: {_describe(exc, settings)}")

    return exit_code


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    # httpx logs request URLs at INFO, and the Seoul URL contains the API key.
    with seoul_ingest.quiet_http_logs():
        return _run(args)


if __name__ == "__main__":
    sys.exit(main())
