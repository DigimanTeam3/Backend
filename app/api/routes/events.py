from datetime import date

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from app.api.deps import DbSession, OptionalUser, Pagination
from app.core.enums import EventCategory, EventSort, SeoulRegion
from app.core.exceptions import AppError
from app.core.time import utcnow
from app.models import Event, Participation
from app.schemas.common import Page
from app.schemas.event import EventDetail, EventMapResponse, EventSummary
from app.schemas.participation import ParticipationOut
from app.services import events as event_service

router = APIRouter(prefix="/events", tags=["events"])

MAP_LIMIT = 300
DISTANCE_SORT_LIMIT = 2000


@router.get("", response_model=Page[EventSummary])
def list_events(
    db: DbSession,
    pagination: Pagination,
    q: str | None = Query(None, max_length=100, description="행사명·장소·주소·소개 검색"),
    category: list[EventCategory] | None = Query(None),
    region: list[SeoulRegion] | None = Query(None),
    date_from: date | None = Query(None, description="이 날짜(KST)와 겹치는 행사부터"),
    date_to: date | None = Query(None),
    is_free: bool | None = None,
    recruiting: bool | None = Query(None, description="모집글이 있는 행사만"),
    verifiable: bool | None = Query(None, description="지금 인증 가능한(진행 중) 행사만"),
    include_ended: bool = False,
    sort: EventSort = EventSort.start_asc,
    lat: float | None = Query(None, ge=-90, le=90, description="거리 계산 기준 (저장하지 않음)"),
    lng: float | None = Query(None, ge=-180, le=180),
) -> Page[EventSummary]:
    now = utcnow()
    if (lat is None) != (lng is None):
        raise AppError(422, "LOCATION_REQUIRED", "lat과 lng는 함께 보내야 합니다.")
    origin = (lat, lng) if lat is not None and lng is not None else None
    if sort == EventSort.distance and origin is None:
        raise AppError(422, "LOCATION_REQUIRED", "거리순 정렬에는 lat, lng가 필요합니다.")

    stmt = event_service.filtered_events_query(
        now=now,
        q=q,
        categories=category,
        regions=region,
        date_from=date_from,
        date_to=date_to,
        is_free=is_free,
        recruiting=recruiting,
        verifiable=verifiable,
        include_ended=include_ended,
    )

    if sort == EventSort.distance:
        # MVP 데이터 규모(수백 건)에서는 파이썬 정렬로 충분. 커지면 PostGIS 등 검토.
        rows = db.execute(stmt.limit(DISTANCE_SORT_LIMIT)).all()
        summaries = sorted(
            (event_service.to_summary(e, rc, now, origin) for e, rc in rows), key=lambda s: s.distance_m or 0
        )
        items = summaries[pagination.offset : pagination.offset + pagination.size]
        return Page(items=items, total=len(summaries), page=pagination.page, size=pagination.size)

    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    order = Event.start_datetime.desc() if sort == EventSort.start_desc else Event.start_datetime.asc()
    rows = db.execute(stmt.order_by(order, Event.id).offset(pagination.offset).limit(pagination.size)).all()
    items = [event_service.to_summary(e, rc, now, origin) for e, rc in rows]
    return Page(items=items, total=total, page=pagination.page, size=pagination.size)


@router.get("/map", response_model=EventMapResponse)
def map_events(
    db: DbSession,
    sw_lat: float = Query(ge=-90, le=90, description="지도 남서쪽 위도 (카카오맵 getBounds)"),
    sw_lng: float = Query(ge=-180, le=180),
    ne_lat: float = Query(ge=-90, le=90),
    ne_lng: float = Query(ge=-180, le=180),
    category: list[EventCategory] | None = Query(None),
    date_from: date | None = None,
    date_to: date | None = None,
    include_ended: bool = False,
) -> EventMapResponse:
    if sw_lat > ne_lat or sw_lng > ne_lng:
        raise AppError(422, "INVALID_BOUNDS", "지도 범위가 올바르지 않습니다.")
    now = utcnow()
    stmt = event_service.filtered_events_query(
        now=now, categories=category, date_from=date_from, date_to=date_to, include_ended=include_ended
    ).where(
        Event.latitude.between(sw_lat, ne_lat),
        Event.longitude.between(sw_lng, ne_lng),
    )
    rows = db.execute(stmt.order_by(Event.start_datetime, Event.id).limit(MAP_LIMIT)).all()
    return EventMapResponse(items=[event_service.to_summary(e, rc, now) for e, rc in rows])


@router.get("/{event_id}", response_model=EventDetail)
def get_event(event_id: int, db: DbSession, user: OptionalUser) -> EventDetail:
    event = event_service.get_event_or_404(db, event_id)
    now = utcnow()
    rc = db.scalar(select(event_service.recruitment_count_expr()).select_from(Event).where(Event.id == event_id)) or 0
    summary = event_service.to_summary(event, rc, now)

    my_participation = None
    if user is not None:
        p = db.scalar(select(Participation).where(Participation.user_id == user.id, Participation.event_id == event_id))
        my_participation = ParticipationOut.model_validate(p) if p else None

    return EventDetail(
        **summary.model_dump(),
        description=event.description,
        address=event.address,
        verification_radius=event.verification_radius,
        participation_information=event.participation_information,
        organizer=event.organizer,
        official_url=event.official_url,
        mission_count=event_service.mission_count(db, event_id),
        my_participation=my_participation,
    )
