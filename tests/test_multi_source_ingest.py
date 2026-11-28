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
from pipelines import (
    curated_seed,
    popup_ingest,
    run_seed,
    seoul_ingest,
    seoul_reservation_ingest,
    tour_ingest,
)
from tests.test_rpc_idempotency import _FakeSupabase

NOW = datetime(2026, 11, 28, 15, 0, tzinfo=KST)
_CLIENT_INIT = httpx.Client.__init__
FAKE_SEOUL_KEY = "d7-fake-seoul-key-0123456789abcdef"
# data.go.kr keys hold `+`, `/` and `=`; the portal also shows a URL-encoded copy.
FAKE_TOUR_KEY = "d7FakeTour+Key/0123456789=="
FAKE_TOUR_KEY_ENCODED = "d7FakeTour%2BKey%2F0123456789%3D%3D"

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
        if request.url.host == "shynewsky.github.io":
            return httpx.Response(200, json=pages.get("popup", _popup_payload([])))
        if request.url.host == "apis.data.go.kr" and "tour" in pages:
            return httpx.Response(200, json=pages["tour"], request=request)
        if request.url.host != "openapi.seoul.go.kr":
            raise httpx.ConnectError("network access is blocked in this test", request=request)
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
# popup-map-kr
# --------------------------------------------------------------------------


def _popup_record(**overrides: Any) -> dict[str, Any]:
    """A live popup-map-kr record (2026-11-22 build), shape unchanged."""
    record = {
        "id": "popply-6551",
        "title": "상수리나무 아래 X 잊혀진 들판 팝업",
        "brandName": "상수리나무 아래",
        "category": "전시·체험",
        "region": "서울",
        "venue": {
            "name": "더현대 서울 5층 에픽서울",
            "address": "서울 영등포구 여의대로 108",
            "latitude": 37.5266691,
            "longitude": 126.9271941,
        },
        "period": {"start": "2026-11-19", "end": "2026-12-03"},
        "verificationStatus": "auto_parsed",
        "confidence": 0.82,
        "imageUrl": "https://d8nffddmkwqeq.cloudfront.net/store/983918fa%2C3ef1",
        "source": {"name": "팝플리", "type": "platform", "url": "https://popply.co.kr/popup/6551"},
        "sources": [
            {"name": "팝플리", "type": "platform", "url": "https://popply.co.kr/popup/6551"}
        ],
        "firstSeenAt": "2026-11-04T01:02:14.000Z",
        "lastVerifiedAt": "2026-11-22T00:19:23.671Z",
    }
    record.update(overrides)
    return record


def _popup_payload(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "generatedAt": "2026-11-22T00:19:23.671Z",
        "window": {"start": "2026-11-23", "end": "2026-11-29", "timeZone": "Asia/Seoul"},
        "license": "Source-dependent. Each record includes its source URL.",
        "items": records,
    }


def test_popup_record_maps_to_event_columns() -> None:
    event = popup_ingest.parse_record(_popup_record(), now=NOW)
    assert event is not None
    assert (event["source"], event["external_id"]) == ("popup_map_kr", "popply-6551")
    assert event["category"] == "exhibition" and event["raw_category"] == "팝업/전시·체험"
    assert event["organizer"] == "상수리나무 아래"
    assert (event["area"], event["region"]) == ("yongsan-yeouido", "영등포구")
    assert event["official_url"] == "https://popply.co.kr/popup/6551"
    assert event["image_url"].startswith("https://d8nffddmkwqeq.cloudfront.net/")
    assert event["is_free"] is True and event["fee"] is None and event["fee_ja"] is None
    assert event["end_date"] == "2026-12-03T23:59:59+09:00"
    kept = event["source_data"]
    assert kept["confidence"] == 0.82 and kept["verificationStatus"] == "auto_parsed"
    assert kept["source"]["name"] == "팝플리" and len(kept["sources"]) == 1
    assert popup_ingest.parse_record(_popup_record(id=""), now=NOW) is None


def test_popup_category_table_defaults_to_exhibition() -> None:
    assert popup_ingest.map_category("전시·체험") == "exhibition"
    assert popup_ingest.map_category("처음 보는 분류") == "exhibition"
    assert set(popup_ingest.POPUP_CATEGORY_TO_CATEGORY.values()) <= {
        "festival",
        "exhibition",
        "performance",
    }


def test_popup_filters_count_each_rule() -> None:
    records = [
        _popup_record(),
        _popup_record(id="busan-1", region="부산"),
        _popup_record(id="weak-1", confidence=0.5),
        _popup_record(id="none-1", confidence=None),
        _popup_record(id="old-1", period={"start": "2026-11-01", "end": "2026-11-26"}),
        _popup_record(id="far-1", venue={"name": "x", "address": "서울 중구", "latitude": 35.1}),
        _popup_record(id="swap-1", venue={"latitude": 126.9271941, "longitude": 37.5266691}),
        _popup_record(id="", title="아이디 없음"),
    ]
    events, stats = popup_ingest.transform_records(records, now=NOW)
    assert [event["external_id"] for event in events] == ["popply-6551", "far-1", "swap-1"]
    assert {k: v for k, v in stats.items() if k != "confidence"} == {
        "fetched": 8,
        "dropped": 1,
        "outside_seoul": 1,
        "low_confidence": 2,
        "ended": 1,
        "without_coords": 1,
        "parsed": 3,
    }
    assert stats["confidence"] == {"0.82": 4, "0.5": 1, "none": 1}
    by_id = {event["external_id"]: event for event in events}
    assert (by_id["far-1"]["lat"], by_id["far-1"]["lng"]) == (None, None)
    assert (by_id["swap-1"]["lat"], by_id["swap-1"]["lng"]) == (37.5266691, 126.9271941)
    assert "low_confidence=2" in popup_ingest.format_stats(stats)


def test_popup_upsert_twice_inserts_nothing_the_second_time(db: _FakeSupabase) -> None:
    payload = _popup_payload([_popup_record(), _popup_record(id="popply-2", title="둘째")])
    records = popup_ingest.records_of(payload)
    first = seoul_ingest.upsert_events(db, popup_ingest.transform_records(records, now=NOW)[0])
    second = seoul_ingest.upsert_events(db, popup_ingest.transform_records(records, now=NOW)[0])
    assert first["inserted"] == 2 and second == {"inserted": 0, "updated": 2, "duplicates": 0}
    stored = _events(db, "popup_map_kr")
    assert len(stored) == 2
    assert all(row["is_free"] and row["fee"] is None and row["fee_ja"] is None for row in stored)


def test_popup_fetch_errors_are_short_and_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(200, text='{"items": [', request=request)  # cut-off body
        return httpx.Response(200, json=_popup_payload([_popup_record()]), request=request)

    monkeypatch.setattr(popup_ingest.time, "sleep", lambda _seconds: None)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert len(popup_ingest.fetch_records(client=client)) == 1
    assert len(calls) == 2

    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not Found", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(missing)) as client,
        pytest.raises(popup_ingest.PopupApiError, match="HTTP-404"),
    ):
        popup_ingest.fetch_records(client=client)


# --------------------------------------------------------------------------
# KTO TourAPI JpnService2 searchFestival2 (not yet run against the live API)
# --------------------------------------------------------------------------


def _tour_item(**overrides: Any) -> dict[str, Any]:
    """Fields of the published searchFestival2 response schema (data.go.kr Swagger)."""
    item = {
        "contentid": "2786391",
        "contenttypeid": "85",
        "title": "ソウル・ランタンフェスティバル",
        "addr1": "ソウル特別市 中区 世宗大路 110",
        "addr2": "清渓川一帯",
        "zipcode": "04524",
        "tel": "02-2133-0000",
        "eventstartdate": "20261120",
        "eventenddate": "20261214",
        "firstimage": "https://tong.visitkorea.or.kr/cms/resource/1.jpg",
        "firstimage2": "https://tong.visitkorea.or.kr/cms/resource/1_s.jpg",
        "cpyrhtDivCd": "Type3",
        "mapx": "126.9779",
        "mapy": "37.5663",
        "mlevel": "6",
        "lDongRegnCd": "11",
        "lDongSignguCd": "140",
        "lclsSystm1": "EV",
        "lclsSystm2": "EV01",
        "lclsSystm3": "EV010100",
        "createdtime": "20261001000000",
        "modifiedtime": "20261101000000",
    }
    item.update(overrides)
    return item


def _tour_payload(items: Any, total: int | None = None) -> dict[str, Any]:
    count = total if total is not None else (len(items) if isinstance(items, list) else 1)
    return {
        "response": {
            "header": {"resultCode": "0000", "resultMsg": "OK"},
            "body": {
                "items": {"item": items} if items != "" else "",
                "numOfRows": 100,
                "pageNo": 1,
                "totalCount": count,
            },
        }
    }


def test_tour_item_maps_japanese_text_and_district() -> None:
    event = tour_ingest.parse_item(_tour_item(), now=NOW)
    assert event is not None
    assert (event["source"], event["external_id"]) == ("kto_tour", "2786391")
    assert event["title"] == event["title_ja"] == "ソウル・ランタンフェスティバル"
    assert event["address_ja"] == "ソウル特別市 中区 世宗大路 110 清渓川一帯"
    assert event["venue_name_ja"] == "清渓川一帯"
    assert event["category"] == "festival"
    assert (event["lat"], event["lng"]) == (37.5663, 126.9779)
    assert (event["region"], event["area"]) == ("중구", "jongno-jung")
    assert event["start_date"] == "2026-11-20T00:00:00+09:00"
    assert event["end_date"] == "2026-12-14T23:59:59+09:00"
    assert event["is_free"] is True and event["fee"] is None and event["fee_ja"] is None

    # No district code: the Japanese address names the district.
    by_address = tour_ingest.parse_item(_tour_item(lDongSignguCd="", addr1="ソウル 麻浦区"))
    assert by_address is not None and by_address["region"] == "마포구"
    assert tour_ingest.parse_item(_tour_item(eventstartdate="2026-11-20")) is None


def test_tour_filters_seoul_ended_and_coordinates() -> None:
    items = [
        _tour_item(),
        _tour_item(contentid="2", lDongRegnCd="26"),  # Busan
        _tour_item(contentid="3", eventenddate="20261127"),
        _tour_item(contentid="4", mapx="37.5663", mapy="126.9779"),  # swapped
        _tour_item(contentid="5", mapx="129.07", mapy="35.17"),
        _tour_item(contentid="", title="no id"),
    ]
    events, stats = tour_ingest.transform_items(items, now=NOW)
    assert [event["external_id"] for event in events] == ["2786391", "4", "5"]
    assert stats == {
        "fetched": 6,
        "dropped": 1,
        "outside_seoul": 1,
        "ended": 1,
        "without_coords": 1,
        "parsed": 3,
    }
    assert (events[1]["lat"], events[1]["lng"]) == (37.5663, 126.9779)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_tour_payload([_tour_item(), _tour_item(contentid="2")]), (2, 2)),
        (_tour_payload(_tour_item()), (1, 1)),  # one result comes as an object
        (_tour_payload("", total=0), (0, 0)),  # no result: `items` is ""
    ],
)
def test_tour_page_parser_is_tolerant(payload: dict[str, Any], expected: tuple[int, int]) -> None:
    total, items = tour_ingest.parse_page(payload, FAKE_TOUR_KEY)
    assert (total, len(items)) == expected


def _tour_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_tour_fetch_sends_the_documented_parameters_with_the_decoded_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_tour_payload([_tour_item()]), request=request)

    with _tour_client(handler) as client:
        items = tour_ingest.fetch_festivals(
            FAKE_TOUR_KEY_ENCODED, start_date=NOW.date(), client=client
        )
    assert len(items) == 1
    (request,) = seen
    assert str(request.url).startswith(
        "https://apis.data.go.kr/B551011/JpnService2/searchFestival2?"
    )
    assert dict(request.url.params) == {
        "serviceKey": FAKE_TOUR_KEY,
        "MobileOS": "ETC",
        "MobileApp": "DigiMan",
        "_type": "json",
        "eventStartDate": "20261128",
        "lDongRegnCd": "11",
        "numOfRows": "100",
        "pageNo": "1",
    }


def test_tour_fetch_pages_until_total() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["pageNo"])
        items = [_tour_item(contentid=f"{page}-{n}") for n in range(2 if page < 3 else 1)]
        return httpx.Response(200, json=_tour_payload(items, total=5), request=request)

    with _tour_client(handler) as client:
        items = tour_ingest.fetch_festivals(FAKE_TOUR_KEY, client=client, page_size=2)
    assert [item["contentid"] for item in items] == ["1-0", "1-1", "2-0", "2-1", "3-0"]


_GATEWAY_401 = (
    '{"OpenAPI_ServiceResponse": {"cmmMsgHeader": {"errMsg": '
    '"SERVICE_KEY_IS_NOT_REGISTERED_ERROR", "returnAuthMsg": "x", "returnReasonCode": "30"}}}'
)
_GATEWAY_XML = (
    "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
    "<returnReasonCode>22</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>"
)
_ECHOED_KEY = (
    '{"response": {"header": {"resultCode": "10", "resultMsg": "INVALID ' + FAKE_TOUR_KEY + '"}}}'
)


@pytest.mark.parametrize(
    ("status", "body", "content_type", "code"),
    [
        (401, _GATEWAY_401, "application/json", "30"),
        (200, _GATEWAY_XML, "text/xml", "22"),
        (200, _ECHOED_KEY, "application/json", "10"),
    ],
)
def test_tour_errors_carry_the_code_and_never_the_key(
    status: int, body: str, content_type: str, code: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"content-type": content_type}
        return httpx.Response(status, text=body, headers=headers, request=request)

    with _tour_client(handler) as client, pytest.raises(tour_ingest.TourApiError) as caught:
        tour_ingest.fetch_festivals(FAKE_TOUR_KEY_ENCODED, client=client)
    assert caught.value.code == code
    text = str(caught.value)
    for secret in (FAKE_TOUR_KEY, FAKE_TOUR_KEY_ENCODED, "d7FakeTour"):
        assert secret not in text


def test_tour_network_failure_names_no_url(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    monkeypatch.setattr(tour_ingest.time, "sleep", lambda _seconds: None)
    with _tour_client(handler) as client, pytest.raises(tour_ingest.TourApiError) as caught:
        tour_ingest.fetch_festivals(FAKE_TOUR_KEY, client=client)
    assert str(caught.value) == "NETWORK: request failed after 3 attempts (ConnectError)"


def test_tour_without_key_raises_before_any_request() -> None:
    with pytest.raises(tour_ingest.TourApiError, match="NO_KEY"):
        tour_ingest.fetch_festivals("  ")


def test_tour_upsert_twice_inserts_nothing_the_second_time(db: _FakeSupabase) -> None:
    items = [_tour_item(), _tour_item(contentid="2", title="第二の祭り")]
    first = seoul_ingest.upsert_events(db, tour_ingest.transform_items(items, now=NOW)[0])
    second = seoul_ingest.upsert_events(db, tour_ingest.transform_items(items, now=NOW)[0])
    assert first["inserted"] == 2 and second == {"inserted": 0, "updated": 2, "duplicates": 0}
    stored = _events(db, "kto_tour")
    assert all(row["title_ja"] for row in stored)
    assert all(row["is_free"] and row["fee"] is None and row["fee_ja"] is None for row in stored)


# --------------------------------------------------------------------------
# run_seed: steps, skips, dry run, translation sources, secret hygiene
# --------------------------------------------------------------------------


def _patch_http(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    """Every `httpx.Client()` the pipelines open uses `transport` (the last call wins)."""

    def init(self: httpx.Client, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        _CLIENT_INIT(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", init)


def _set_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch, db: _FakeSupabase) -> Callable[..., int]:
    """`run(argv)`: run_seed against the fake database."""
    monkeypatch.setattr(run_seed, "get_supabase", lambda: db)
    _patch_http(monkeypatch, _seoul_transport({}))  # tests override; nothing reaches the network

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
    _set_env(monkeypatch, SEOUL_OPEN_API_KEY=FAKE_SEOUL_KEY, TOUR_API_KEY=FAKE_TOUR_KEY)
    rows = [
        _reservation_row(SVCOPNENDDT="2099-11-30 00:00:00.0"),
        _reservation_row(SVCID="PAID", SVCNM="유료", PAYATNM="유료"),
    ]
    pages = {
        "culturalEventInfo": _culture_payload(),
        "ListPublicReservationCulture": _reservation_payload(rows),
        "popup": _popup_payload(
            [_popup_record(period={"start": "2026-11-19", "end": "2099-12-03"})]
        ),
        "tour": _tour_payload([_tour_item(eventenddate="20991214")]),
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
    assert lines[3].startswith("popup ingest: fetched=1 ") and "inserted=1 updated=0" in lines[3]
    assert lines[4].startswith("kto tour: fetched=1 ") and "inserted=1 updated=0" in lines[4]
    assert lines[5] == "curated seed: rows=0 ended=0 inserted=0 updated=0"
    assert lines[6].startswith("ja translation: skipped")
    again = second.out.splitlines()
    assert all(line.endswith("inserted=0 updated=1") for line in again[2:5])
    assert len(_events(db, "seoul_reservation")) == 1
    assert len(_events(db, "popup_map_kr")) == 1
    assert len(_events(db, "kto_tour")) == 1
    everything = first.out + first.err + second.out + second.err
    assert FAKE_TOUR_KEY not in everything and FAKE_TOUR_KEY_ENCODED not in everything
    assert FAKE_SEOUL_KEY not in first.out + first.err + second.out + second.err


def test_run_seed_skip_flags_and_missing_key(
    seeded: Callable[..., int], db: _FakeSupabase, capsys: pytest.CaptureFixture[str]
) -> None:
    assert seeded("--skip-translate") == run_seed.EXIT_OK
    out = capsys.readouterr().out
    assert "seoul reservation: skipped (SEOUL_OPEN_API_KEY is not set)" in out
    assert "kto tour: skipped (TOUR_API_KEY is not set)" in out

    argv = (
        "--skip-seoul",
        "--skip-reservation",
        "--skip-popup",
        "--skip-tour",
        "--skip-curated",
        "--skip-translate",
    )
    assert seeded(*argv) == run_seed.EXIT_OK
    out = capsys.readouterr().out
    assert "seoul reservation: skipped (--skip-reservation)" in out
    assert "popup ingest: skipped (--skip-popup)" in out
    assert "kto tour: skipped (--skip-tour)" in out
    assert "curated seed: skipped (--skip-curated)" in out
    assert [row["source"] for row in db.rows("events")] == ["seed"]


def test_run_seed_dry_run_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    seeded: Callable[..., int],
    db: _FakeSupabase,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch, SEOUL_OPEN_API_KEY=FAKE_SEOUL_KEY, TOUR_API_KEY=FAKE_TOUR_KEY)
    pages = {
        "culturalEventInfo": _culture_payload(),
        "ListPublicReservationCulture": _reservation_payload([_reservation_row()]),
        "popup": _popup_payload([_popup_record()]),
        "tour": _tour_payload([_tour_item()]),
    }
    _patch_http(monkeypatch, _seoul_transport(pages))
    assert seeded("--dry-run", "--skip-translate") == run_seed.EXIT_OK
    out = capsys.readouterr().out
    assert "seoul reservation (dry run): fetched=1 " in out and "would_write=1" in out
    assert "popup ingest (dry run): fetched=1 " in out
    assert "kto tour (dry run): fetched=1 " in out and "would_write=1" in out
    assert "curated seed (dry run): rows=0 ended=0 would_write=0" in out
    assert db.rows("events") == []


def test_run_seed_reservation_failure_is_one_redacted_line(
    monkeypatch: pytest.MonkeyPatch, seeded: Callable[..., int], capsys: pytest.CaptureFixture[str]
) -> None:
    _set_env(monkeypatch, SEOUL_OPEN_API_KEY=FAKE_SEOUL_KEY)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "shynewsky.github.io":
            return httpx.Response(200, json=_popup_payload([]), request=request)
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
    assert {"seoul_culture", "seoul_reservation", "popup_map_kr", "kto_tour"} <= set(
        run_seed.TRANSLATE_SOURCES
    )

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


# --------------------------------------------------------------------------
# Curated rows (the shipped file is empty; the rows below are test data only)
# --------------------------------------------------------------------------


def _curated_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "external_id": "test-only-curated-1",
        "title": "테스트 전용 행사",
        "title_ja": "テスト専用イベント",
        "category": "festival",
        "start_date": "2026-11-26",
        "end_date": "2026-12-05",
        "venue_name": "테스트 장소",
        "address": "서울특별시 서대문구 테스트로 1",
        "region": "서대문구",
        "lat": 37.5582,
        "lng": 126.937,
        "is_free": True,
        "official_url": "https://example.org/test-only",
        "source_note": "test fixture, not a real event",
    }
    row.update(overrides)
    return row


def test_shipped_curated_file_is_an_empty_list() -> None:
    assert json.loads(curated_seed.DATA_PATH.read_text(encoding="utf-8")) == []
    assert curated_seed.load_curated() == []


def test_curated_row_maps_to_event_columns() -> None:
    (event,) = curated_seed.validate_rows([_curated_row(venue_name_ja="テスト会場")])
    assert (event["source"], event["external_id"]) == ("curated", "test-only-curated-1")
    assert event["title_ja"] == "テスト専用イベント" and event["venue_name_ja"] == "テスト会場"
    assert (event["area"], event["region"]) == ("mapo-seodaemun", "서대문구")
    assert event["start_date"] == "2026-11-26T00:00:00+09:00"
    assert event["end_date"] == "2026-12-05T23:59:59+09:00"
    assert event["source_data"] == {
        "source_note": "test fixture, not a real event",
        "official_url": "https://example.org/test-only",
    }
    assert event["raw_category"] == "curated" and event["fee"] is None
    other = curated_seed.validate_row(
        2, _curated_row(external_id="x2", fee="5,000원", is_free=False)
    )
    assert set(other) == set(event)  # every row has the same keys


def _without(field: str) -> dict[str, Any]:
    row = _curated_row()
    del row[field]
    return row


@pytest.mark.parametrize(
    ("row", "field"),
    [
        (_curated_row(titel="typo"), "titel: unknown key"),
        (_curated_row(external_id="Not A Slug"), "external_id"),
        (_without("title_ja"), "title_ja"),
        (_without("source_note"), "source_note"),
        (_curated_row(category="popup"), "category"),
        (_curated_row(region="과천시"), "region"),
        (_curated_row(start_date="11/26"), "start_date"),
        (_curated_row(start_date="2026-11-26T10:00:00"), "start_date"),  # no offset
        (_curated_row(end_date="2026-11-01"), "end_date: is before start_date"),
        (_curated_row(lat="37.5"), "lat/lng: must both be numbers"),
        (_curated_row(lat=35.1, lng=129.0), "lat/lng: outside Seoul"),
        (_curated_row(lat=126.937, lng=37.5582), "lat and lng look swapped"),
        (_curated_row(is_free="yes"), "is_free"),
        (_curated_row(fee="1,000원"), "fee: must be empty when is_free is true"),
        (_curated_row(official_url="ftp://example.org/x"), "official_url"),
        (_without("official_url"), "official_url"),
        (_curated_row(image_url="javascript:alert(1)"), "image_url"),
        (_curated_row(title="가" * 256), "title: longer than 255"),
        ("not an object", "row: must be a JSON object"),
    ],
)
def test_curated_file_is_refused_on_the_first_bad_row(row: Any, field: str) -> None:
    good = _curated_row(external_id="test-only-good")
    with pytest.raises(curated_seed.CuratedDataError) as caught:
        curated_seed.validate_rows([good, row, _curated_row(external_id="never-checked")])
    assert str(caught.value).startswith("row 2")
    assert field in str(caught.value)


def test_curated_file_level_errors(tmp_path: Any) -> None:
    with pytest.raises(curated_seed.CuratedDataError, match="appears twice"):
        curated_seed.validate_rows([_curated_row(), _curated_row()])
    with pytest.raises(curated_seed.CuratedDataError, match="JSON list"):
        curated_seed.validate_rows({"items": []})
    broken = tmp_path / "broken.json"
    broken.write_text("[{", encoding="utf-8")
    with pytest.raises(curated_seed.CuratedDataError, match="not valid JSON"):
        curated_seed.load_curated(broken)
    with pytest.raises(curated_seed.CuratedDataError, match="file not found"):
        curated_seed.load_curated(tmp_path / "missing.json")


def test_curated_upsert_twice_inserts_nothing_the_second_time(
    db: _FakeSupabase, tmp_path: Any
) -> None:
    path = tmp_path / "curated.json"
    rows = [_curated_row(), _curated_row(external_id="test-only-curated-2")]
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    first = seoul_ingest.upsert_events(db, curated_seed.load_curated(path, now=NOW))
    second = seoul_ingest.upsert_events(db, curated_seed.load_curated(path, now=NOW))
    assert first["inserted"] == 2 and second == {"inserted": 0, "updated": 2, "duplicates": 0}
    assert len(_events(db, "curated")) == 2


def test_run_seed_refuses_a_bad_curated_file_and_writes_none_of_it(
    seeded: Callable[..., int],
    db: _FakeSupabase,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "curated.json"
    path.write_text(json.dumps([_curated_row(), _curated_row(external_id="x", lat=1.0)]))
    assert seeded("--skip-translate", "--curated-file", str(path)) == run_seed.EXIT_FAILED
    captured = capsys.readouterr()
    assert "error: curated seed failed: row 2 (x): lat/lng: outside Seoul" in captured.err
    assert _events(db, "curated") == []

    path.write_text(json.dumps([_curated_row()]))
    assert seeded("--skip-translate", "--curated-file", str(path)) == run_seed.EXIT_OK
    assert "curated seed: rows=1 ended=0 inserted=1 updated=0" in capsys.readouterr().out
    assert seeded("--dry-run", "--skip-translate", "--curated-file", str(path)) == 0
    assert "curated seed (dry run): rows=1 ended=0 would_write=1" in capsys.readouterr().out
    assert len(_events(db, "curated")) == 1


# --------------------------------------------------------------------------
# official_url is stored only when it is an http(s) address
# --------------------------------------------------------------------------


def test_seoul_culture_stores_only_http_official_urls() -> None:
    row = {
        "TITLE": "서울 겨울 축제",
        "CODENAME": "축제-문화/예술",
        "GUNAME": "중구",
        "PLACE": "서울광장",
        "STRTDATE": "2026-11-20 00:00:00.0",
        "END_DATE": "2026-12-31 00:00:00.0",
        "HMPG_ADDR": "javascript:alert(1)",
        "ORG_LINK": " https://culture.seoul.go.kr/x ",
    }
    event = seoul_ingest.parse_row(row, now=NOW)
    assert event is not None and event["official_url"] == "https://culture.seoul.go.kr/x"
    event = seoul_ingest.parse_row({**row, "ORG_LINK": "data:text/html,x"}, now=NOW)
    assert event is not None and event["official_url"] is None


def test_reservation_stores_only_http_official_urls() -> None:
    event = seoul_reservation_ingest.parse_row(
        _reservation_row(SVCURL="javascript:alert(1)"), now=NOW
    )
    assert event is not None and event["official_url"] is None
    event = seoul_reservation_ingest.parse_row(
        _reservation_row(SVCURL="HTTPS://yeyak.seoul.go.kr/web/x"), now=NOW
    )
    assert event is not None and event["official_url"] == "HTTPS://yeyak.seoul.go.kr/web/x"


def test_popup_stores_only_http_official_and_image_urls() -> None:
    record = _popup_record(
        source={"name": "팝플리", "type": "platform", "url": "javascript:alert(1)"},
        imageUrl="data:image/png;base64,AAAA",
    )
    event = popup_ingest.parse_record(record, now=NOW)
    assert event is not None
    assert event["official_url"] is None and event["image_url"] is None
