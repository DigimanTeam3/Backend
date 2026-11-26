"""서울 열린데이터광장 '서울시 문화행사 정보'(OA-15486, culturalEventInfo) → events 테이블.

    python -m scripts.import_seoul_events                    # 전체 조회, 끝나지 않은 행사만 저장
    python -m scripts.import_seoul_events --max 200          # 앞에서 200건만 조회
    python -m scripts.import_seoul_events --include-ended    # 끝난 행사도 저장
    python -m scripts.import_seoul_events --key sample       # 서울시 테스트키 (최대 5건)

.env 의 SEOUL_OPEN_API_KEY 가 필요하다 (https://data.seoul.go.kr 에서 발급).
같은 행사는 external_id로 판별해 갱신한다. 좌표가 없는 행사는 건너뛴다.
이 데이터에는 미션이 없으므로, 미션은 운영자 등록 또는 AI 후보 생성(SHOULD)으로 추가한다.
"""

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.core.enums import SEOUL_GU_TO_REGION, EventCategory, SeoulRegion
from app.core.time import KST, UTC, utcnow
from app.db.session import SessionLocal
from app.models import Event

SERVICE = "culturalEventInfo"
BASE_URL = "http://openapi.seoul.go.kr:8088"
PAGE_SIZE = 1000  # API 한 번에 최대 1000건
SOURCE = "seoul_culture"

# 서울시 분류(CODENAME) → 서비스 카테고리
CATEGORY_MAP: dict[str, EventCategory] = {
    "교육/체험": EventCategory.experience,
    "국악": EventCategory.traditional,
    "축제-전통/역사": EventCategory.traditional,
    "전시/미술": EventCategory.exhibition,
    "뮤지컬/오페라": EventCategory.performance,
    "연극": EventCategory.performance,
    "무용": EventCategory.performance,
    "콘서트": EventCategory.performance,
    "클래식": EventCategory.performance,
    "독주/독창회": EventCategory.performance,
    "영화": EventCategory.performance,
}


def map_category(codename: str | None) -> EventCategory:
    if not codename:
        return EventCategory.etc
    if codename in CATEGORY_MAP:
        return CATEGORY_MAP[codename]
    if codename.startswith("축제"):
        return EventCategory.festival
    return EventCategory.etc


def _parse_dt(value: str | None) -> datetime | None:
    """'2026-11-28 00:00:00.0' 형식 (KST)."""
    if not value:
        return None
    text = value.strip().split(".")[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=KST).astimezone(UTC)
        except ValueError:
            continue
    return None


def _parse_coords(row: dict[str, Any]) -> tuple[float, float] | None:
    """LAT·LOT 값이 뒤바뀐 행이 있어, 서울 위도 범위(33~39)에 드는 쪽을 위도로 본다."""
    try:
        a, b = float(row.get("LAT") or 0), float(row.get("LOT") or 0)
    except ValueError:
        return None
    for lat, lng in ((a, b), (b, a)):
        if 33 <= lat <= 39 and 124 <= lng <= 132:
            return lat, lng
    return None


def _external_id(row: dict[str, Any]) -> str:
    # 원본에 고유 ID가 없어 제목·시작일·장소로 만든다
    key = f"{row.get('TITLE', '')}|{row.get('STRTDATE', '')}|{row.get('PLACE', '')}"
    return f"seoul-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:20]}"


def parse_row(row: dict[str, Any]) -> dict[str, Any] | None:
    """API 한 행 → Event 필드 dict. 필수 값이 없으면 None."""
    title = (row.get("TITLE") or "").strip()
    start = _parse_dt(row.get("STRTDATE"))
    end = _parse_dt(row.get("END_DATE"))
    coords = _parse_coords(row)
    if not title or start is None or coords is None:
        return None
    if end is None or end < start:
        end = start
    # 종료일이 날짜만 있으면 그날 23:59까지 인증 가능하도록
    end = end + timedelta(hours=23, minutes=59) if end.astimezone(KST).hour == 0 else end

    is_free = (row.get("IS_FREE") or "").strip() == "무료"
    fee = (row.get("USE_FEE") or "").strip() or None
    return {
        "source": SOURCE,
        "external_id": _external_id(row),
        "name": title[:200],
        "description": "\n".join(
            p for p in ((row.get("PROGRAM") or "").strip(), (row.get("ETC_DESC") or "").strip()) if p
        )
        or None,
        "category": map_category(row.get("CODENAME")),
        "start_datetime": start,
        "end_datetime": end,
        "venue_name": ((row.get("PLACE") or "").strip() or "장소 미정")[:200],
        "address": None,
        "region": SEOUL_GU_TO_REGION.get((row.get("GUNAME") or "").strip(), SeoulRegion.etc),
        "latitude": coords[0],
        "longitude": coords[1],
        "verification_radius": settings.DEFAULT_VERIFICATION_RADIUS_M,
        "is_free": is_free,
        "fee_text": None if is_free else (fee[:300] if fee else None),
        "participation_information": "\n".join(
            f"{label}: {value}"
            for label, value in (
                ("이용대상", (row.get("USE_TRGT") or "").strip()),
                ("시간", (row.get("PRO_TIME") or "").strip()),
                ("요금", fee or ""),
            )
            if value
        )
        or None,
        "organizer": ((row.get("ORG_NAME") or "").strip() or None),
        "official_url": ((row.get("HMPG_ADDR") or row.get("ORG_LINK") or "").strip()[:500] or None),
        "thumbnail_image": ((row.get("MAIN_IMG") or "").strip()[:500] or None),
        # 원본 전체 보관 (AI 미션 생성 입력용). 앞뒤 공백만 정리
        "source_data": {k: (v.strip() if isinstance(v, str) else v) for k, v in row.items()},
    }


API_ERRORS = {
    "INFO-100": "인증키가 유효하지 않습니다. 서울 열린데이터광장(data.seoul.go.kr)에서 발급한 '일반 인증키'인지 확인하세요.",
    "ERROR-336": "한 번에 1000건까지만 요청할 수 있습니다.",
    "INFO-200": "해당하는 데이터가 없습니다.",
}


class SeoulApiError(RuntimeError):
    pass


def _get_with_retry(url: str, attempts: int = 3) -> httpx.Response:
    """서울시 서버가 가끔 빈 응답·잘린 JSON을 돌려줘서 몇 번 다시 시도한다."""
    for attempt in range(1, attempts + 1):
        try:
            res = httpx.get(url, timeout=60)
            res.raise_for_status()
            if "json" in res.headers.get("content-type", ""):
                json.loads(res.text)  # 잘린 응답이면 여기서 실패 → 재시도
            return res
        except (httpx.HTTPError, json.JSONDecodeError):
            if attempt == attempts:
                raise
            time.sleep(2 * attempt)
    raise RuntimeError("unreachable")


def fetch_page(api_key: str, start: int, end: int) -> tuple[int, list[dict[str, Any]]]:
    url = f"{BASE_URL}/{api_key.strip()}/json/{SERVICE}/{start}/{end}/"
    res = _get_with_retry(url)
    # 인증키 오류 등은 json을 요청해도 XML(<RESULT><CODE>INFO-100</CODE>...)로 온다
    if "json" not in res.headers.get("content-type", ""):
        match = re.search(r"<CODE>([^<]+)</CODE>", res.text)
        code = match.group(1) if match else "UNKNOWN"
        raise SeoulApiError(f"{code}: {API_ERRORS.get(code, '서울시 API 오류')}")
    data = res.json()
    body = data.get(SERVICE)
    if body is None:
        result = data.get("RESULT", {})
        code = result.get("CODE", "UNKNOWN")
        raise SeoulApiError(f"{code}: {API_ERRORS.get(code, result.get('MESSAGE', '서울시 API 오류'))}")
    return int(body.get("list_total_count", 0)), body.get("row", [])


def main() -> None:
    parser = argparse.ArgumentParser(description="서울시 문화행사 정보 가져오기")
    parser.add_argument("--max", type=int, default=None, help="최대 조회 건수 (API 기준)")
    parser.add_argument("--include-ended", action="store_true", help="이미 끝난 행사도 저장 (기본: 건너뜀)")
    parser.add_argument("--key", default=None, help="인증키 직접 지정 (기본: .env의 SEOUL_OPEN_API_KEY, 테스트는 sample)")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    api_key = args.key or settings.SEOUL_OPEN_API_KEY
    if not api_key:
        raise SystemExit("SEOUL_OPEN_API_KEY가 .env에 없습니다.")

    now = utcnow()
    created = updated = skipped = ended = 0
    with SessionLocal() as db:
        start, total = 1, None
        while total is None or start <= total:
            end = start + PAGE_SIZE - 1
            if args.max:
                end = min(end, args.max)
            try:
                total, rows = fetch_page(api_key, start, end)
            except SeoulApiError as exc:
                raise SystemExit(f"서울시 API 오류: {exc}") from exc
            if args.max:
                total = min(total, args.max)
            for row in rows:
                data = parse_row(row)
                if data is None:
                    skipped += 1
                    continue
                if not args.include_ended and data["end_datetime"] < now:
                    ended += 1
                    continue
                event = db.scalar(select(Event).where(Event.external_id == data["external_id"]))
                if event is None:
                    db.add(Event(**data))
                    created += 1
                else:
                    radius = event.verification_radius  # 운영자가 조정한 반경은 유지
                    for key, value in data.items():
                        setattr(event, key, value)
                    event.verification_radius = radius
                    updated += 1
            db.commit()
            if not rows:
                break
            start = end + 1
    print(f"완료: 추가 {created}, 갱신 {updated}, 종료돼서 제외 {ended}, 필수값 없어 제외 {skipped}")


if __name__ == "__main__":
    main()
