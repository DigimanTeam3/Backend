from datetime import date, datetime, timedelta

from sqlalchemy import ColumnElement, Select, exists, func, or_, select
from sqlalchemy.orm import Session

from app.core.enums import EventCategory, EventStatus, SeoulRegion
from app.core.exceptions import AppError
from app.core.time import as_utc, kst_day_start_utc
from app.models import Event, Mission, RecruitmentPost
from app.schemas.event import EventSummary
from app.services.geo import haversine_m


def get_event_or_404(db: Session, event_id: int) -> Event:
    event = db.get(Event, event_id)
    if event is None:
        raise AppError(404, "EVENT_NOT_FOUND", "행사를 찾을 수 없습니다.")
    return event


def event_status(event: Event, now: datetime) -> EventStatus:
    if now < as_utc(event.start_datetime):
        return EventStatus.upcoming
    if now > as_utc(event.end_datetime):
        return EventStatus.ended
    return EventStatus.ongoing


def recruitment_count_expr() -> ColumnElement[int]:
    return (
        select(func.count(RecruitmentPost.id))
        .where(RecruitmentPost.event_id == Event.id)
        .correlate(Event)
        .scalar_subquery()
    )


def mission_count(db: Session, event_id: int) -> int:
    return db.scalar(
        select(func.count(Mission.id)).where(Mission.event_id == event_id, Mission.is_published.is_(True))
    ) or 0


def to_summary(
    event: Event, recruitment_count: int, now: datetime, origin: tuple[float, float] | None = None
) -> EventSummary:
    status = event_status(event, now)
    distance = None
    if origin is not None:
        distance = round(haversine_m(origin[0], origin[1], event.latitude, event.longitude), 1)
    return EventSummary(
        id=event.id,
        name=event.name,
        category=event.category,
        thumbnail_image=event.thumbnail_image,
        start_datetime=event.start_datetime,
        end_datetime=event.end_datetime,
        venue_name=event.venue_name,
        region=event.region,
        latitude=event.latitude,
        longitude=event.longitude,
        is_free=event.is_free,
        fee_text=event.fee_text,
        status=status,
        is_verifiable_now=status == EventStatus.ongoing,
        recruitment_count=recruitment_count,
        distance_m=distance,
    )


def filtered_events_query(
    *,
    now: datetime,
    q: str | None = None,
    categories: list[EventCategory] | None = None,
    regions: list[SeoulRegion] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    is_free: bool | None = None,
    recruiting: bool | None = None,
    verifiable: bool | None = None,
    include_ended: bool = False,
) -> Select:
    """Event와 모집글 수를 함께 조회하는 select. 날짜는 KST 기준."""
    stmt = select(Event, recruitment_count_expr().label("recruitment_count"))

    if q:
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Event.name.ilike(pattern),
                Event.venue_name.ilike(pattern),
                Event.address.ilike(pattern),
                Event.description.ilike(pattern),
            )
        )
    if categories:
        stmt = stmt.where(Event.category.in_(categories))
    if regions:
        stmt = stmt.where(Event.region.in_(regions))
    # 기간이 겹치는 행사: 시작 <= 조회 끝 AND 종료 >= 조회 시작
    if date_from:
        stmt = stmt.where(Event.end_datetime >= kst_day_start_utc(date_from))
    if date_to:
        stmt = stmt.where(Event.start_datetime < kst_day_start_utc(date_to + timedelta(days=1)))
    if is_free is not None:
        stmt = stmt.where(Event.is_free.is_(is_free))
    has_recruitment = exists().where(RecruitmentPost.event_id == Event.id)
    if recruiting is True:
        stmt = stmt.where(has_recruitment)
    elif recruiting is False:
        stmt = stmt.where(~has_recruitment)
    if verifiable:
        stmt = stmt.where(Event.start_datetime <= now, Event.end_datetime >= now)
    if not include_ended:
        stmt = stmt.where(Event.end_datetime >= now)
    return stmt
