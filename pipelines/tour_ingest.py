"""Korea Tourism Organization TourAPI 4.0, Japanese service -> Supabase `events`.

`GET https://apis.data.go.kr/B551011/JpnService2/searchFestival2`: festivals and
events with original Japanese titles and addresses. Parameter names follow the
Swagger embedded in https://www.data.go.kr/data/15101760/openapi.do (read
2026-11-28): `serviceKey`, `MobileOS`, `MobileApp`, `_type`, `eventStartDate`
(required) and `lDongRegnCd`, `numOfRows`, `pageNo` (optional; `areaCode` is
marked for deletion). Seoul is `lDongRegnCd=11`, the national legal-dong code.

Not yet run against the live API with a key: the parser accepts a list or a single
item, an empty `items` string, and both error envelopes data.go.kr is known to use.

Secret hygiene: the key travels as a query parameter, so no URL, no request and
no httpx exception text is ever logged or put in an error; `TourApiError`
messages are redacted.
"""

import json
import math
import re
import time
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any
from urllib.parse import quote, unquote

import httpx

from app.core.mapping import map_seoul_area
from app.core.time import KST, now_kst
from pipelines import seoul_ingest
from pipelines.seoul_ingest import UNKNOWN_VENUE, _fit, _iso, _text

SOURCE = "kto_tour"
BASE_URL = "https://apis.data.go.kr/B551011/JpnService2"
OPERATION = "searchFestival2"
MOBILE_APP = "DigiMan"
SEOUL_LDONG_REGN_CD = "11"
CATEGORY = "festival"
PAGE_SIZE = 100
MAX_PAGES = 20
HTTP_TIMEOUT_SECONDS = 30.0
OK_CODE = "0000"

# The list gives no price. Festivals are stored as free with no fee text, as pop-ups are
# (owner's decision, 2026-11-28 16:44 KST): `is_free=false` made the frontend print "paid".

# Legal-dong district codes in Seoul (`lDongSignguCd`, last 3 digits of the 5-digit code).
SEOUL_SIGNGU_TO_GU: dict[str, str] = {
    "110": "종로구",
    "140": "중구",
    "170": "용산구",
    "200": "성동구",
    "215": "광진구",
    "230": "동대문구",
    "260": "중랑구",
    "290": "성북구",
    "305": "강북구",
    "320": "도봉구",
    "350": "노원구",
    "380": "은평구",
    "410": "서대문구",
    "440": "마포구",
    "470": "양천구",
    "500": "강서구",
    "530": "구로구",
    "545": "금천구",
    "560": "영등포구",
    "590": "동작구",
    "620": "관악구",
    "650": "서초구",
    "680": "강남구",
    "710": "송파구",
    "740": "강동구",
}

# Japanese spellings of the districts, for rows without a district code.
JA_GU_TO_GU: dict[str, str] = {
    "鍾路区": "종로구",
    "中区": "중구",
    "龍山区": "용산구",
    "城東区": "성동구",
    "広津区": "광진구",
    "東大門区": "동대문구",
    "中浪区": "중랑구",
    "城北区": "성북구",
    "江北区": "강북구",
    "道峰区": "도봉구",
    "蘆原区": "노원구",
    "恩平区": "은평구",
    "西大門区": "서대문구",
    "麻浦区": "마포구",
    "陽川区": "양천구",
    "江西区": "강서구",
    "九老区": "구로구",
    "衿川区": "금천구",
    "永登浦区": "영등포구",
    "銅雀区": "동작구",
    "冠岳区": "관악구",
    "瑞草区": "서초구",
    "江南区": "강남구",
    "松坡区": "송파구",
    "江東区": "강동구",
}
# Longest first, so `東大門区` is tried before a shorter name it might contain.
_JA_GU_NAMES = sorted(JA_GU_TO_GU, key=len, reverse=True)

TITLE_JA_WIDTH = 255
ADDRESS_JA_WIDTH = 500


class TourApiError(RuntimeError):
    """A failed TourAPI call. The message never contains the key or a URL."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


# --------------------------------------------------------------------------
# Pure functions
# --------------------------------------------------------------------------


def service_key(raw: str) -> str:
    """The decoded key: data.go.kr also issues a URL-encoded copy that httpx would encode again."""
    key = raw.strip()
    return unquote(key) if "%" in key else key


def _parse_ymd(value: Any) -> datetime | None:
    text = str(value).strip() if value is not None else ""
    if not re.fullmatch(r"\d{8}", text):
        return None
    try:
        return datetime.strptime(text, "%Y%m%d").replace(tzinfo=KST)
    except ValueError:
        return None


def district(item: Mapping[str, Any]) -> str:
    """The Seoul district (Korean name) from the district code, else from the Japanese address."""
    code = _text(item, "lDongSignguCd")
    if code:
        gu = SEOUL_SIGNGU_TO_GU.get(code[-3:])
        if gu:
            return gu
    address = f"{_text(item, 'addr1')} {_text(item, 'addr2')}"
    for name in _JA_GU_NAMES:
        if name in address:
            return JA_GU_TO_GU[name]
    return ""


def is_outside_seoul(item: Mapping[str, Any]) -> bool:
    """True when the row names a province other than Seoul (rows without a code are kept)."""
    code = _text(item, "lDongRegnCd")
    return bool(code) and code != SEOUL_LDONG_REGN_CD


def parse_item(item: Mapping[str, Any], *, now: datetime | None = None) -> dict[str, Any] | None:
    """One `searchFestival2` item -> a dict of `events` columns, or None without id, title or start.

    The service has Japanese text only, so the Japanese title, venue and address
    also fill the Korean columns (the frontend shows the Korean column when a
    `*_ja` one is empty). Every dict has the same keys.
    """
    content_id = _text(item, "contentid")
    title_ja = _text(item, "title")[:TITLE_JA_WIDTH]
    start = _parse_ymd(item.get("eventstartdate"))
    if not content_id or not title_ja or start is None:
        return None
    end = _parse_ymd(item.get("eventenddate"))
    if end is None or end < start:
        end = start
    end = end.replace(hour=23, minute=59, second=59)

    lat, lng = seoul_ingest.normalize_coords(item.get("mapy"), item.get("mapx"))  # y=lat, x=lng
    gu = district(item)
    addr1, addr2 = _text(item, "addr1"), _text(item, "addr2")
    address_ja = " ".join(part for part in (addr1, addr2) if part)[:ADDRESS_JA_WIDTH]
    venue_ja = (addr2 or addr1 or "")[:TITLE_JA_WIDTH]
    tel = _text(item, "tel")
    stamp = _iso(now or now_kst())

    return {
        "source": SOURCE,
        "external_id": content_id,
        "title": _fit("title", title_ja),
        "title_ja": title_ja,
        "category": CATEGORY,
        "raw_category": _fit(
            "raw_category",
            _text(item, "lclsSystm3") or _text(item, "cat3") or OPERATION,
        ),
        "area": map_seoul_area(gu),
        "region": _fit("region", gu),
        "start_date": _iso(start),
        "end_date": _iso(end),
        "venue_name": _fit("venue_name", venue_ja or UNKNOWN_VENUE),
        "venue_name_ja": venue_ja or None,
        "address": _fit("address", address_ja),
        "address_ja": address_ja or None,
        "hours": None,
        "is_free": True,
        "fee": None,
        "fee_ja": None,
        "how_to_join": f"문의: {tel}" if tel else None,
        "how_to_join_ja": f"お問い合わせ: {tel}" if tel else None,
        "description": "",
        "lat": lat,
        "lng": lng,
        "image_url": _text(item, "firstimage") or _text(item, "firstimage2") or None,
        "organizer": "",
        "official_url": None,
        "source_data": {
            key: (value.strip() if isinstance(value, str) else value) for key, value in item.items()
        },
        "synced_at": stamp,
        "updated_at": stamp,
    }


def transform_items(
    items: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    include_ended: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Parse items. Returns the events to store and counts of what each rule dropped."""
    moment = now or now_kst()
    stats = {"fetched": 0, "dropped": 0, "outside_seoul": 0, "ended": 0, "without_coords": 0}
    events: list[dict[str, Any]] = []
    for item in items:
        stats["fetched"] += 1
        if is_outside_seoul(item):
            stats["outside_seoul"] += 1
            continue
        event = parse_item(item, now=moment)
        if event is None:
            stats["dropped"] += 1
            continue
        if not include_ended and datetime.fromisoformat(event["end_date"]) < moment:
            stats["ended"] += 1
            continue
        if event["lat"] is None:
            stats["without_coords"] += 1
        events.append(event)
    stats["parsed"] = len(events)
    return events, stats


# --------------------------------------------------------------------------
# Fetch (httpx)
# --------------------------------------------------------------------------


def _error(code: str, message: str, raw_key: str) -> TourApiError:
    key = service_key(raw_key)
    secrets = (raw_key, raw_key.strip(), key, quote(key, safe=""))
    return TourApiError(code, seoul_ingest.redact(message, *secrets) or "TourAPI error")


def parse_page(payload: Any, raw_key: str) -> tuple[int, list[dict[str, Any]]]:
    """`(totalCount, items)` from a decoded JSON body, or `TourApiError`."""
    if not isinstance(payload, dict):
        raise _error("UNKNOWN", "the response is not a JSON object", raw_key)
    gateway = payload.get("OpenAPI_ServiceResponse")
    if isinstance(gateway, dict):  # key and quota errors from the data.go.kr gateway
        header = gateway.get("cmmMsgHeader") or {}
        code = str(header.get("returnReasonCode") or "GATEWAY")
        raise _error(code, str(header.get("errMsg") or "gateway error"), raw_key)
    response = payload.get("response", payload)
    header = response.get("header") if isinstance(response, dict) else None
    if isinstance(header, dict):
        code = str(header.get("resultCode") or "")
        if code and code != OK_CODE:
            raise _error(code, str(header.get("resultMsg") or "TourAPI error"), raw_key)
    elif "resultCode" in payload and str(payload["resultCode"]) != OK_CODE:
        raise _error(str(payload["resultCode"]), str(payload.get("resultMsg") or ""), raw_key)
    body = response.get("body") if isinstance(response, dict) else None
    if not isinstance(body, dict):
        return 0, []
    items = body.get("items")
    found = items.get("item") if isinstance(items, dict) else None
    if isinstance(found, dict):
        found = [found]
    rows = [row for row in found or [] if isinstance(row, dict)]
    try:
        total = int(body.get("totalCount") or 0)
    except (TypeError, ValueError):
        total = len(rows)
    return total, rows


def _xml_error(text: str, raw_key: str) -> TourApiError:
    codes = [
        re.search(rf"<{tag}>([^<]+)</{tag}>", text) for tag in ("returnReasonCode", "resultCode")
    ]
    messages = [re.search(rf"<{tag}>([^<]+)</{tag}>", text) for tag in ("errMsg", "resultMsg")]
    code = next((match.group(1).strip() for match in codes if match), "UNKNOWN")
    message = next((match.group(1).strip() for match in messages if match), "non-JSON response")
    return _error(code, message, raw_key)


def fetch_page(
    raw_key: str,
    page: int,
    *,
    start_date: date,
    client: httpx.Client,
    page_size: int = PAGE_SIZE,
    attempts: int = 3,
    backoff_seconds: float = 2.0,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of Seoul festivals that run on or after `start_date`."""
    params = {
        "serviceKey": service_key(raw_key),
        "MobileOS": "ETC",
        "MobileApp": MOBILE_APP,
        "_type": "json",
        "eventStartDate": start_date.strftime("%Y%m%d"),
        "lDongRegnCd": SEOUL_LDONG_REGN_CD,
        "numOfRows": page_size,
        "pageNo": page,
    }
    url = f"{BASE_URL}/{OPERATION}"
    reason = "no attempt was made"
    for attempt in range(1, attempts + 1):
        try:
            with seoul_ingest.quiet_http_logs():
                response = client.get(url, params=params)
        except httpx.HTTPError as exc:
            reason = type(exc).__name__
        else:
            if response.status_code >= 500:
                reason = f"HTTP {response.status_code}"
            else:
                try:
                    payload = json.loads(response.text)
                except ValueError:
                    if response.status_code >= 400 or response.text.lstrip().startswith("<"):
                        raise _xml_error(response.text, raw_key) from None
                    reason = "response body is not valid JSON"
                else:
                    total, rows = parse_page(payload, raw_key)
                    if response.status_code >= 400:
                        raise _error(f"HTTP-{response.status_code}", "request rejected", raw_key)
                    return total, rows
        if attempt < attempts:
            time.sleep(backoff_seconds * attempt)
    raise TourApiError("NETWORK", f"request failed after {attempts} attempts ({reason})")


def fetch_festivals(
    raw_key: str,
    *,
    start_date: date | None = None,
    max_rows: int | None = None,
    client: httpx.Client | None = None,
    page_size: int = PAGE_SIZE,
    attempts: int = 3,
    backoff_seconds: float = 2.0,
) -> list[dict[str, Any]]:
    """Every Seoul festival item from `start_date` (default today, KST), page by page."""
    if not raw_key.strip():
        raise TourApiError("NO_KEY", "TOUR_API_KEY is not set")
    if max_rows is not None and max_rows <= 0:
        return []
    if client is None:
        with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as owned:
            return fetch_festivals(
                raw_key,
                start_date=start_date,
                max_rows=max_rows,
                client=owned,
                page_size=page_size,
                attempts=attempts,
                backoff_seconds=backoff_seconds,
            )
    day = start_date or now_kst().date()
    rows: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        total, items = fetch_page(
            raw_key,
            page,
            start_date=day,
            client=client,
            page_size=page_size,
            attempts=attempts,
            backoff_seconds=backoff_seconds,
        )
        rows.extend(items)
        limit = total if max_rows is None else min(total, max_rows)
        if not items or len(rows) >= limit or math.ceil(total / page_size) <= page:
            break
    return rows if max_rows is None else rows[:max_rows]


def format_stats(stats: Mapping[str, Any]) -> str:
    keys = ("fetched", "dropped", "outside_seoul", "ended", "without_coords")
    return " ".join(f"{key}={stats.get(key, 0)}" for key in keys)
