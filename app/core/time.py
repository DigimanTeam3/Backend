"""Time helpers. The database stores UTC (`TIMESTAMPTZ`); the API answers in KST (`+09:00`)."""

from datetime import UTC, date, datetime, time, timedelta, timezone

# Korea has no daylight saving time, so a fixed offset is enough (no tzdata needed).
KST = timezone(timedelta(hours=9))


def utcnow() -> datetime:
    return datetime.now(UTC)


def now_kst() -> datetime:
    return datetime.now(KST)


def parse_datetime(value: str) -> datetime:
    """Parse an ISO-8601 string, e.g. a Supabase `timestamptz` (`...+00:00` or `...Z`)."""
    return datetime.fromisoformat(value)


def as_utc(dt: datetime) -> datetime:
    """A datetime without a timezone is taken to be UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_kst(dt: datetime) -> datetime:
    return as_utc(dt).astimezone(KST)


def to_kst_iso(dt: datetime | str | None) -> str | None:
    """ISO-8601 in KST with second precision, e.g. `2026-11-29T14:00:00+09:00`.

    Accepts a datetime or an ISO-8601 string (as returned by Supabase). A value
    without a timezone is taken to be UTC. `None` stays `None`.
    """
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = parse_datetime(dt)
    return to_kst(dt).isoformat(timespec="seconds")


def kst_day_start_utc(day: date) -> datetime:
    """Midnight of a KST calendar day, as UTC (for `dateFrom`/`dateTo` range filters)."""
    return datetime.combine(day, time.min, KST).astimezone(UTC)
