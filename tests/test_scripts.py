from sqlalchemy import func, select

from app.core.enums import EventCategory, SeoulRegion
from app.core.time import KST
from app.models import Event, Mission
from scripts import import_seoul_events as seoul
from scripts.seed import SEED_EVENTS, seed

SAMPLE_ROW = {
    "CODENAME": "축제-문화/예술",
    "GUNAME": "종로구",
    "TITLE": "서울 빛초롱 축제",
    "DATE": "2026-11-28~2026-12-14",
    "PLACE": "청계천",
    "ORG_NAME": "서울관광재단",
    "USE_TRGT": "누구나",
    "USE_FEE": "",
    "PROGRAM": "등불 전시",
    "ETC_DESC": "",
    "ORG_LINK": "https://example.org",
    "MAIN_IMG": "https://culture.seoul.go.kr/img.jpg",
    "STRTDATE": "2026-11-28 00:00:00.0",
    "END_DATE": "2026-12-14 00:00:00.0",
    "LAT": "126.9784",  # 원본에서 위경도가 뒤바뀐 경우
    "LOT": "37.5693",
    "IS_FREE": "무료",
    "HMPG_ADDR": "",
}


def test_parse_seoul_row():
    data = seoul.parse_row(SAMPLE_ROW)
    assert data is not None
    assert data["category"] == EventCategory.festival
    assert data["region"] == SeoulRegion.jongno
    assert (data["latitude"], data["longitude"]) == (37.5693, 126.9784)
    assert data["is_free"] is True
    end_kst = data["end_datetime"].astimezone(KST)
    assert (end_kst.day, end_kst.hour, end_kst.minute) == (14, 23, 59)
    assert data["external_id"] == seoul.parse_row(SAMPLE_ROW)["external_id"]
    # 원본 전체 보관
    assert data["source_data"]["CODENAME"] == "축제-문화/예술"
    assert set(data["source_data"]) == set(SAMPLE_ROW)


def test_imported_event_keeps_source_data(db):
    data = seoul.parse_row(SAMPLE_ROW)
    db.add(Event(**data))
    db.commit()
    event = db.query(Event).one()
    db.expire_all()
    assert db.get(Event, event.id).source_data["PROGRAM"] == "등불 전시"


def test_parse_seoul_row_skips_missing_coords():
    assert seoul.parse_row({**SAMPLE_ROW, "LAT": "", "LOT": ""}) is None


def test_category_mapping():
    assert seoul.map_category("전시/미술") == EventCategory.exhibition
    assert seoul.map_category("국악") == EventCategory.traditional
    assert seoul.map_category("축제-자연/경관") == EventCategory.festival
    assert seoul.map_category("새로운분류") == EventCategory.etc


def test_seed_is_idempotent(db):
    added, _ = seed(db)
    assert added == len(SEED_EVENTS)
    assert seed(db)[0] == 0
    assert db.scalar(select(func.count(Event.id))) == len(SEED_EVENTS)
    assert db.scalar(select(func.count(Mission.id))) == sum(len(e.missions) for e in SEED_EVENTS)
