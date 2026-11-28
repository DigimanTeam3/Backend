"""D7 multi-source ingest: Seoul OA-2269 reservations, KTO TourAPI, popup-map-kr, curated rows.

No network and no database. HTTP goes through `httpx.MockTransport`; writes go to
the schema-checking in-memory Supabase of `test_rpc_idempotency` (NOT NULL, CHECK
and the partial unique index on `events (source, external_id)` are enforced).
"""

import json
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any

import httpx
import pytest

from app.core.config import get_settings
from app.core.time import KST
from pipelines import run_seed, seoul_ingest, seoul_reservation_ingest
from tests.test_rpc_idempotency import _FakeSupabase

NOW = datetime(2026, 11, 28, 15, 0, tzinfo=KST)
FAKE_SEOUL_KEY = "d7-fake-seoul-key-0123456789abcdef"

# Settings that would reach a real service. The worktree `.env` is read even after
# `delenv`, so each one is set to "" instead.
_HERMETIC = {
    "SUPABASE_URL": "",
    "SUPABASE_SERVICE_ROLE_KEY": "",
    "SUPABASE_ANON_KEY": "",
    "SEOUL_OPEN_API_KEY": "",
    "TOUR_API_KEY": "",
    "OPENAI_API_KEY": "",
}


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in _HERMETIC.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def db() -> _FakeSupabase:
    return _FakeSupabase()


def _events(db: _FakeSupabase, source: str) -> list[dict[str, Any]]:
    return db.rows("events", source=source)


# --------------------------------------------------------------------------
# Seoul OA-2269 reservation feed
# --------------------------------------------------------------------------

_DETAIL_HTML = (
    " 1. 공공시설 예약서비스 이용시 필수 준수사항  모든 서비스의 이용은 담당 기관의 규정에 따릅니다"
    "  2. 시설예약  비회원일 경우에는 실명 확인을 통하여 사용하실 수 있으며  3. 상세내용  \r\n"
    "<p>백인제가옥은 북촌의 대표적인 근대한옥으로,</p><br/>전시해설 &rarr; 예약&nbsp;진행"
    "<script>x</script>"
)


def _reservation_row(**overrides: Any) -> dict[str, Any]:
    """Shape and values of a live OA-2269 row (2026-11-28)."""
    row = {
        "GUBUN": "자체",
        "SVCID": "S261020095302613204",
        "MAXCLASSNM": "문화체험",
        "MINCLASSNM": "전시/관람",
        "SVCSTATNM": "접수중",
        "SVCNM": "2026 백인제가옥 전시해설 예약",
        "PAYATNM": "무료",
        "PLACENM": "서울역사박물관>백인제가옥",
        "USETGTINFO": " 제한없음",
        "SVCURL": "https://yeyak.seoul.go.kr/web/reservation/selectReservView.do?rsv_svc_id=S261020095302613204",
        "X": "126.98409156389061",
        "Y": "37.580446301109994",
        "SVCOPNBGNDT": "2026-11-01 00:00:00.0",
        "SVCOPNENDDT": "2026-11-30 00:00:00.0",
        "RCPTBGNDT": "2026-10-20 10:30:00.0",
        "RCPTENDDT": "2026-11-29 17:30:00.0",
        "AREANM": "종로구",
        "IMGURL": "https://yeyak.seoul.go.kr/web/common/file/FileDown.do?file_id=1",
        "DTLCONT": _DETAIL_HTML,
        "TELNO": "02-724-0200",
    }
    row.update(overrides)
    return row


def test_reservation_row_maps_to_event_columns() -> None:
    event = seoul_reservation_ingest.parse_row(_reservation_row(), now=NOW)
    assert event is not None
    assert event["source"] == "seoul_reservation"
    assert event["external_id"] == "S261020095302613204"
    assert event["raw_category"] == "전시/관람" and event["category"] == "exhibition"
    assert event["official_url"].startswith("https://yeyak.seoul.go.kr/")
    assert event["reservation_required"] is True
    assert event["is_free"] is True and event["fee"] is None
    assert (event["lat"], event["lng"]) == (37.580446301109994, 126.98409156389062)
    assert (event["area"], event["region"]) == ("jongno-jung", "종로구")
    assert event["start_date"] == "2026-11-01T00:00:00+09:00"
    assert event["end_date"] == "2026-11-30T23:59:59+09:00"
    assert "예약 접수: 2026-10-20 10:30 ~ 2026-11-29 17:30" in event["how_to_join"]
    assert event["address"] == "서울특별시 종로구 서울역사박물관>백인제가옥"
    assert "DTLCONT" not in event["source_data"]
    assert not any(column.endswith("_ja") for column in event)


def test_reservation_detail_html_becomes_capped_plain_text() -> None:
    text = seoul_reservation_ingest.html_to_text(_DETAIL_HTML)
    assert text.startswith("백인제가옥은 북촌의")
    assert "필수 준수사항" not in text  # the site's standard terms are dropped
    assert "<" not in text and "&" not in text and "→ 예약 진행" in text
    capped = seoul_reservation_ingest.html_to_text("가" * 5000, limit=100)
    assert len(capped) == 100 and capped.endswith("…")
    assert seoul_reservation_ingest.html_to_text(None) == ""


@pytest.mark.parametrize(
    ("x", "y", "expected"),
    [
        ("126.9840", "37.5804", (37.5804, 126.984)),
        ("37.5804", "126.9840", (37.5804, 126.984)),  # swapped
        ("128.0391", "37.4771", (None, None)),  # Hoengseong, outside Seoul
        ("", "", (None, None)),
    ],
)
def test_reservation_coordinates_are_bounded_and_repaired(
    x: str, y: str, expected: tuple[Any, Any]
) -> None:
    event = seoul_reservation_ingest.parse_row(_reservation_row(X=x, Y=y), now=NOW)
    assert event is not None
    assert (event["lat"], event["lng"]) == expected


def test_reservation_filters_count_each_rule() -> None:
    rows = [
        _reservation_row(),
        _reservation_row(SVCID="S2", SVCNM="유료 해설", PAYATNM="유료"),
        _reservation_row(SVCID="S3", SVCNM="요금 문의", PAYATNM="유료(요금안내문의)"),
        _reservation_row(SVCID="S4", SVCNM="마감", SVCSTATNM="예약마감"),
        _reservation_row(SVCID="S5", SVCNM="종료", SVCSTATNM="접수종료"),
        _reservation_row(SVCID="S6", SVCNM="안내중 행사", SVCSTATNM="안내중"),
        _reservation_row(SVCID="S7", SVCNM="지난 행사", SVCOPNENDDT="2026-11-27 00:00:00.0"),
        _reservation_row(SVCID="S8", SVCNM="숲 체험", MINCLASSNM="산림여가"),
        _reservation_row(SVCID="S9", SVCNM="수업", MINCLASSNM="교육체험"),
        _reservation_row(SVCID="S10", SVCNM="수업2", MINCLASSNM="교육체험"),
        _reservation_row(SVCID="S11", SVCNM="과천", AREANM="과천시"),
        _reservation_row(SVCID="", SVCNM="아이디 없음"),
    ]
    events, stats = seoul_reservation_ingest.transform_rows(rows, now=NOW)
    assert {event["external_id"] for event in events} == {"S261020095302613204", "S6"}
    assert stats == {
        "fetched": 12,
        "dropped": 1,
        "outside_seoul": 1,
        "ended": 1,
        "paid": 2,
        "closed": 2,
        "unmapped_class": 3,
        "skipped_classes": {"산림여가": 1, "교육체험": 2},
        "monthly_duplicates": 0,
        "without_coords": 0,
        "parsed": 2,
    }
    line = seoul_reservation_ingest.format_stats(stats)
    assert "paid=2" in line and "skipped_classes=교육체험:2,산림여가:1" in line

    wide, _ = seoul_reservation_ingest.transform_rows(
        rows,
        now=NOW,
        include_ended=True,
        include_paid=True,
        include_closed=True,
        include_unmapped=True,
    )
    assert len(wide) == 10  # everything but the row without an id and the one outside Seoul
    assert {e["category"] for e in wide if e["raw_category"] != "전시/관람"} == {"festival"}
    assert {e["fee"] for e in wide if not e["is_free"]} == {"유료", "유료(요금안내문의)"}


def test_every_mapped_class_is_a_frontend_category() -> None:
    assert set(seoul_reservation_ingest.CLASS_TO_CATEGORY.values()) <= {
        None,
        "festival",
        "exhibition",
        "performance",
    }


def test_reservation_monthly_listings_keep_the_current_then_the_next() -> None:
    november = _reservation_row(SVCID="NOV")
    december = _reservation_row(
        SVCID="DEC", SVCOPNBGNDT="2026-12-01 00:00:00.0", SVCOPNENDDT="2026-12-31 00:00:00.0"
    )
    january = _reservation_row(
        SVCID="JAN", SVCOPNBGNDT="2027-01-01 00:00:00.0", SVCOPNENDDT="2027-01-31 00:00:00.0"
    )
    other_place = _reservation_row(SVCID="ELSEWHERE", PLACENM="다른 장소")

    events, stats = seoul_reservation_ingest.transform_rows(
        [january, december, november, other_place], now=NOW
    )
    assert [event["external_id"] for event in events] == ["NOV", "ELSEWHERE"]
    assert stats["monthly_duplicates"] == 2

    # November is fully booked: the December listing is kept instead.
    booked = {**november, "SVCSTATNM": "예약마감"}
    events, _ = seoul_reservation_ingest.transform_rows([booked, january, december], now=NOW)
    assert [event["external_id"] for event in events] == ["DEC"]


def _seoul_transport(
    pages: dict[str, dict[str, Any]], seen: list[str] | None = None
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        service = request.url.path.split("/")[3]
        return httpx.Response(200, json=pages[service], request=request)

    return httpx.MockTransport(handler)


def _reservation_payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "ListPublicReservationCulture": {
            "list_total_count": len(rows),
            "RESULT": {"CODE": "INFO-000", "MESSAGE": "정상 처리되었습니다"},
            "row": rows,
        }
    }


def test_reservation_fetch_uses_the_oa_2269_service() -> None:
    seen: list[str] = []
    payload = _reservation_payload([_reservation_row()])
    with httpx.Client(
        transport=_seoul_transport({"ListPublicReservationCulture": payload}, seen)
    ) as client:
        rows = seoul_reservation_ingest.fetch_all(FAKE_SEOUL_KEY, client=client)
    assert [row["SVCID"] for row in rows] == ["S261020095302613204"]
    assert seen == [
        f"http://openapi.seoul.go.kr:8088/{FAKE_SEOUL_KEY}/json/ListPublicReservationCulture/1/1000/"
    ]


def test_reservation_api_error_never_shows_the_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = f"<RESULT><CODE>INFO-100</CODE><MESSAGE>bad {FAKE_SEOUL_KEY}</MESSAGE></RESULT>"
        return httpx.Response(200, text=body, headers={"content-type": "text/xml"})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(seoul_ingest.SeoulApiError) as caught,
    ):
        seoul_reservation_ingest.fetch_all(FAKE_SEOUL_KEY, client=client)
    assert caught.value.code == "INFO-100"
    assert FAKE_SEOUL_KEY not in str(caught.value)


def test_reservation_upsert_twice_inserts_nothing_the_second_time(db: _FakeSupabase) -> None:
    rows = [_reservation_row(), _reservation_row(SVCID="S6", SVCNM="두번째", SVCSTATNM="안내중")]
    events, _ = seoul_reservation_ingest.transform_rows(rows, now=NOW)
    first = seoul_ingest.upsert_events(db, events)
    again, _ = seoul_reservation_ingest.transform_rows(rows, now=NOW)
    second = seoul_ingest.upsert_events(db, again)
    assert first == {"inserted": 2, "updated": 0, "duplicates": 0}
    assert second == {"inserted": 0, "updated": 2, "duplicates": 0}
    stored = _events(db, "seoul_reservation")
    assert len(stored) == 2
    assert all(row["reservation_required"] and row["title_ja"] is None for row in stored)


# --------------------------------------------------------------------------
# run_seed: steps, skips, dry run, translation sources, secret hygiene
# --------------------------------------------------------------------------


def _patch_http(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    """Every `httpx.Client()` the pipelines open uses `transport`."""
    original = httpx.Client.__init__

    def init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", init)


def _set_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch, db: _FakeSupabase) -> Callable[..., int]:
    """`run(argv)`: run_seed against the fake database."""
    monkeypatch.setattr(run_seed, "get_supabase", lambda: db)

    def run(*argv: str) -> int:
        return run_seed.main(list(argv))

    return run


def _culture_payload() -> dict[str, Any]:
    return {
        "culturalEventInfo": {
            "list_total_count": 0,
            "RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."},
        }
    }


def test_run_seed_runs_reservation_after_culture_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
    seeded: Callable[..., int],
    db: _FakeSupabase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch, SEOUL_OPEN_API_KEY=FAKE_SEOUL_KEY)
    rows = [
        _reservation_row(SVCOPNENDDT="2099-11-30 00:00:00.0"),
        _reservation_row(SVCID="PAID", SVCNM="유료", PAYATNM="유료"),
    ]
    pages = {
        "culturalEventInfo": _culture_payload(),
        "ListPublicReservationCulture": _reservation_payload(rows),
    }
    _patch_http(monkeypatch, _seoul_transport(pages))

    assert seeded("--skip-translate") == run_seed.EXIT_OK
    first = capsys.readouterr()
    assert seeded("--skip-translate") == run_seed.EXIT_OK
    second = capsys.readouterr()

    lines = first.out.splitlines()
    assert lines[0].startswith("demo seed:") and lines[1].startswith("seoul ingest:")
    assert lines[2].startswith("seoul reservation: fetched=2 ") and "paid=1" in lines[2]
    assert "inserted=1 updated=0" in lines[2]
    assert "inserted=0 updated=1" in second.out
    assert len(_events(db, "seoul_reservation")) == 1
    assert FAKE_SEOUL_KEY not in first.out + first.err + second.out + second.err


def test_run_seed_skip_flags_and_missing_key(
    seeded: Callable[..., int], db: _FakeSupabase, capsys: pytest.CaptureFixture[str]
) -> None:
    assert seeded("--skip-translate") == run_seed.EXIT_OK
    out = capsys.readouterr().out
    assert "seoul reservation: skipped (SEOUL_OPEN_API_KEY is not set)" in out

    assert seeded("--skip-seoul", "--skip-reservation", "--skip-translate") == run_seed.EXIT_OK
    out = capsys.readouterr().out
    assert "seoul reservation: skipped (--skip-reservation)" in out
    assert [row["source"] for row in db.rows("events")] == ["seed"]


def test_run_seed_dry_run_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    seeded: Callable[..., int],
    db: _FakeSupabase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch, SEOUL_OPEN_API_KEY=FAKE_SEOUL_KEY)
    pages = {
        "culturalEventInfo": _culture_payload(),
        "ListPublicReservationCulture": _reservation_payload([_reservation_row()]),
    }
    _patch_http(monkeypatch, _seoul_transport(pages))
    assert seeded("--dry-run", "--skip-translate") == run_seed.EXIT_OK
    out = capsys.readouterr().out
    assert "seoul reservation (dry run): fetched=1 " in out and "would_write=1" in out
    assert db.rows("events") == []


def test_run_seed_reservation_failure_is_one_redacted_line(
    monkeypatch: pytest.MonkeyPatch, seeded: Callable[..., int], capsys: pytest.CaptureFixture[str]
) -> None:
    _set_env(monkeypatch, SEOUL_OPEN_API_KEY=FAKE_SEOUL_KEY)

    def handler(request: httpx.Request) -> httpx.Response:
        if "ListPublicReservationCulture" in request.url.path:
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
        return httpx.Response(200, json=_culture_payload(), request=request)

    _patch_http(monkeypatch, httpx.MockTransport(handler))
    monkeypatch.setattr(seoul_ingest.time, "sleep", lambda _seconds: None)
    assert seeded("--skip-translate") == run_seed.EXIT_FAILED
    captured = capsys.readouterr()
    assert "error: seoul reservation failed: NETWORK" in captured.err
    assert FAKE_SEOUL_KEY not in captured.out + captured.err


def test_translation_selects_untranslated_rows_of_the_new_sources() -> None:
    assert {"seoul_culture", "seoul_reservation"} <= set(run_seed.TRANSLATE_SOURCES)

    db = _FakeSupabase()
    events, _ = seoul_reservation_ingest.transform_rows(
        [_reservation_row(SVCOPNENDDT="2099-11-30 00:00:00.0")], now=NOW
    )
    seoul_ingest.upsert_events(db, events)
    (row,) = _events(db, "seoul_reservation")

    class _Completions:
        def create(self, **_: Any) -> Any:
            item = {"id": row["id"], "title_ja": "白寅済家屋 展示解説", "venue_name_ja": "家屋"}
            content = json.dumps({"items": [item]}, ensure_ascii=False)
            message = type("M", (), {"content": content})
            return type("R", (), {"choices": [type("C", (), {"message": message})]})

    openai = type("O", (), {"chat": type("Ch", (), {"completions": _Completions()})})
    counts = seoul_ingest.translate_missing_ja(
        db, api_key="", openai_client=openai, sources=run_seed.TRANSLATE_SOURCES, now=NOW
    )
    assert counts == {"selected": 1, "translated": 1, "failed": 0}
    assert _events(db, "seoul_reservation")[0]["title_ja"] == "白寅済家屋 展示解説"
