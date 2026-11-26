"""시간 유틸. DB에는 UTC로 저장하고, 응답은 KST(+09:00)로 내려준다."""

from datetime import date, datetime, time, timedelta, timezone

UTC = timezone.utc
# 한국은 서머타임이 없어 고정 오프셋으로 충분하다 (Windows에서 tzdata 불필요).
KST = timezone(timedelta(hours=9), "KST")


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(dt: datetime) -> datetime:
    """타임존 없는 값은 UTC로 간주한다 (SQLite 테스트 DB는 타임존을 저장하지 않음)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_kst(dt: datetime) -> datetime:
    return as_utc(dt).astimezone(KST)


def kst_day_start_utc(day: date) -> datetime:
    """KST 기준 날짜의 0시를 UTC로."""
    return datetime.combine(day, time.min, KST).astimezone(UTC)
