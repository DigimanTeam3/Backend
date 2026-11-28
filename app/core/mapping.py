"""Seoul Open API values -> frontend contract enums (3 categories, 4 areas).

The database keeps the originals (`events.raw_category`, `events.region`) next to
the mapped values (`events.category`, `events.area`), so nothing is lost.
"""

from typing import Literal, get_args

EventCategory = Literal["festival", "exhibition", "performance"]
EventArea = Literal["jongno-jung", "mapo-seodaemun", "yongsan-yeouido", "gangnam-songpa"]

VALID_CATEGORIES: tuple[EventCategory, ...] = get_args(EventCategory)
VALID_AREAS: tuple[EventArea, ...] = get_args(EventArea)

# Same values as the column defaults in supabase/migrations/0001_initial_schema.sql.
DEFAULT_CATEGORY: EventCategory = "festival"
DEFAULT_AREA: EventArea = "jongno-jung"

# Seoul `CODENAME` values with an exact mapping. Every `축제-*` codename is matched by
# prefix, and anything else (`교육/체험`, `한일교류`, `기타`, unknown) is a festival.
SEOUL_CODENAME_TO_CATEGORY: dict[str, EventCategory] = {
    "전시/미술": "exhibition",
    "뮤지컬/오페라": "performance",
    "연극": "performance",
    "무용": "performance",
    "콘서트": "performance",
    "클래식": "performance",
    "독주/독창회": "performance",
    "국악": "performance",
    "영화": "performance",
    "교육/체험": "festival",
    "한일교류": "festival",
    "기타": "festival",
}

# The 8 internal category codes of the retired backend branch.
LEGACY_CATEGORY_TO_CATEGORY: dict[str, EventCategory] = {
    "festival": "festival",
    "exhibition": "exhibition",
    "performance": "performance",
    "sports": "festival",
    "traditional": "festival",
    "experience": "festival",
    "korea_japan": "festival",
    "etc": "festival",
}

# All 25 Seoul districts (`GUNAME`) -> 4 frontend areas.
SEOUL_GU_TO_AREA: dict[str, EventArea] = {
    # 鍾路・中区
    "종로구": "jongno-jung",
    "중구": "jongno-jung",
    "성북구": "jongno-jung",
    "동대문구": "jongno-jung",
    "성동구": "jongno-jung",
    "광진구": "jongno-jung",
    "중랑구": "jongno-jung",
    "노원구": "jongno-jung",
    "도봉구": "jongno-jung",
    "강북구": "jongno-jung",
    # 麻浦・西大門
    "마포구": "mapo-seodaemun",
    "서대문구": "mapo-seodaemun",
    "은평구": "mapo-seodaemun",
    "강서구": "mapo-seodaemun",
    "양천구": "mapo-seodaemun",
    "구로구": "mapo-seodaemun",
    "금천구": "mapo-seodaemun",
    # 龍山・汝矣島
    "용산구": "yongsan-yeouido",
    "영등포구": "yongsan-yeouido",
    "동작구": "yongsan-yeouido",
    "관악구": "yongsan-yeouido",
    # 江南・松坡
    "강남구": "gangnam-songpa",
    "서초구": "gangnam-songpa",
    "송파구": "gangnam-songpa",
    "강동구": "gangnam-songpa",
}


def map_seoul_category(raw_codename: str | None) -> EventCategory:
    """Map a Seoul `CODENAME` (or a legacy internal code) to one of the 3 categories."""
    name = (raw_codename or "").strip()
    if not name:
        return DEFAULT_CATEGORY
    if name in SEOUL_CODENAME_TO_CATEGORY:
        return SEOUL_CODENAME_TO_CATEGORY[name]
    if name.startswith("축제"):
        return "festival"
    return LEGACY_CATEGORY_TO_CATEGORY.get(name.lower(), DEFAULT_CATEGORY)


def map_seoul_area(gu_name: str | None) -> EventArea:
    """Map a Seoul district name (`종로구`, or `종로` without the suffix) to one of the 4 areas."""
    name = (gu_name or "").strip()
    if not name:
        return DEFAULT_AREA
    if name in SEOUL_GU_TO_AREA:
        return SEOUL_GU_TO_AREA[name]
    return SEOUL_GU_TO_AREA.get(f"{name}구", DEFAULT_AREA)
