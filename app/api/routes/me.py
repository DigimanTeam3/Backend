from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api.deps import CurrentUser, DbSession, Pagination
from app.api.routes.recruitments import recruitment_page
from app.core.enums import BadgeType, ParticipationStatus
from app.core.exceptions import AppError
from app.core.time import utcnow
from app.models import Badge, ExperienceCard, Participation, RecruitmentPost
from app.schemas.badge import BadgeOut, ExperienceCardOut
from app.schemas.common import Page
from app.schemas.event import EventSummary
from app.schemas.participation import ParticipationOut
from app.schemas.user import MySummary, UserOut, UserUpdate
from app.services.events import to_summary
from app.schemas.recruitment import RecruitmentOut
from app.services.media import ensure_own_media_url

router = APIRouter(prefix="/me", tags=["me"])


class MyParticipation(BaseModel):
    participation: ParticipationOut
    event: EventSummary


def _count(db, stmt) -> int:
    return db.scalar(select(func.count()).select_from(stmt.subquery())) or 0


@router.get("", response_model=UserOut)
def get_me(user: CurrentUser) -> UserOut:
    return UserOut.model_validate(user)


@router.patch("", response_model=UserOut)
def update_me(body: UserUpdate, db: DbSession, user: CurrentUser) -> UserOut:
    changes = body.model_dump(exclude_unset=True)
    if "nickname" in changes and changes["nickname"] is None:
        raise AppError(422, "VALIDATION_ERROR", "nickname은 비울 수 없습니다.")
    if "language" in changes and changes["language"] is None:
        raise AppError(422, "VALIDATION_ERROR", "language는 비울 수 없습니다.")
    if "profile_image" in changes:
        ensure_own_media_url(changes["profile_image"], "profile_image")
    for field, value in changes.items():
        setattr(user, field, value)
    db.commit()
    db.refresh(user)
    return UserOut.model_validate(user)


@router.get("/summary", response_model=MySummary)
def my_summary(db: DbSession, user: CurrentUser) -> MySummary:
    participations = select(Participation.id).where(Participation.user_id == user.id)
    badges = select(Badge.id).where(Badge.user_id == user.id)
    return MySummary(
        participated_event_count=_count(db, participations),
        verified_event_count=_count(db, participations.where(Participation.status == ParticipationStatus.verified)),
        participation_badge_count=_count(db, badges.where(Badge.badge_type == BadgeType.participation)),
        complete_badge_count=_count(db, badges.where(Badge.badge_type == BadgeType.complete)),
        experience_card_count=_count(db, select(ExperienceCard.id).where(ExperienceCard.user_id == user.id)),
        recruitment_count=_count(db, select(RecruitmentPost.id).where(RecruitmentPost.user_id == user.id)),
    )


@router.get("/participations", response_model=Page[MyParticipation])
def my_participations(
    db: DbSession,
    user: CurrentUser,
    pagination: Pagination,
    status: ParticipationStatus | None = Query(None),
) -> Page[MyParticipation]:
    stmt = select(Participation).where(Participation.user_id == user.id)
    if status is not None:
        stmt = stmt.where(Participation.status == status)
    total = _count(db, stmt)
    rows = db.scalars(
        stmt.order_by(Participation.created_at.desc(), Participation.id.desc())
        .offset(pagination.offset)
        .limit(pagination.size)
    )
    now = utcnow()
    # 내 참여 목록에서는 모집글 수가 필요 없어 0으로 둔다 (상세에서 확인)
    items = [
        MyParticipation(participation=ParticipationOut.model_validate(p), event=to_summary(p.event, 0, now))
        for p in rows
    ]
    return Page(items=items, total=total, page=pagination.page, size=pagination.size)


@router.get("/recruitments", response_model=Page[RecruitmentOut])
def my_recruitments(db: DbSession, user: CurrentUser, pagination: Pagination) -> Page[RecruitmentOut]:
    stmt = select(RecruitmentPost).where(RecruitmentPost.user_id == user.id)
    return recruitment_page(db, stmt, pagination, user)


@router.get("/badges", response_model=Page[BadgeOut])
def my_badges(
    db: DbSession, user: CurrentUser, pagination: Pagination, badge_type: BadgeType | None = Query(None)
) -> Page[BadgeOut]:
    stmt = select(Badge).where(Badge.user_id == user.id)
    if badge_type is not None:
        stmt = stmt.where(Badge.badge_type == badge_type)
    total = _count(db, stmt)
    rows = db.scalars(
        stmt.order_by(Badge.acquired_at.desc(), Badge.id.desc()).offset(pagination.offset).limit(pagination.size)
    )
    return Page(
        items=[BadgeOut.model_validate(b) for b in rows], total=total, page=pagination.page, size=pagination.size
    )


@router.get("/experience-cards", response_model=Page[ExperienceCardOut])
def my_experience_cards(db: DbSession, user: CurrentUser, pagination: Pagination) -> Page[ExperienceCardOut]:
    stmt = select(ExperienceCard).where(ExperienceCard.user_id == user.id)
    total = _count(db, stmt)
    rows = db.scalars(
        stmt.order_by(ExperienceCard.created_at.desc(), ExperienceCard.id.desc())
        .offset(pagination.offset)
        .limit(pagination.size)
    )
    return Page(
        items=[ExperienceCardOut.model_validate(c) for c in rows],
        total=total,
        page=pagination.page,
        size=pagination.size,
    )
