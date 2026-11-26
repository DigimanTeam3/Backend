"""뱃지·Experience Card 발급 규칙 (기획서 6.8, 6.12, 6.13).

- 위치 인증 성공 → 참여 뱃지
- 공개된 필수 미션을 모두 승인받음 → 완료 뱃지 + Experience Card
모두 멱등: 이미 있으면 새로 만들지 않고 기존 것을 돌려준다. 커밋은 호출한 쪽에서 한다.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.enums import BadgeType, MissionVerificationMethod, SubmissionStatus
from app.core.time import KST, as_utc, utcnow
from app.models import Badge, Event, ExperienceCard, Mission, MissionSubmission, Participation


def badge_image_url(badge_type: BadgeType) -> str:
    return f"{settings.PUBLIC_BASE_URL.rstrip('/')}/static/badges/badge-{badge_type.value}.svg"


def get_or_issue_badge(db: Session, user_id: int, event_id: int, badge_type: BadgeType) -> Badge:
    badge = db.scalar(
        select(Badge).where(Badge.user_id == user_id, Badge.event_id == event_id, Badge.badge_type == badge_type)
    )
    if badge is None:
        badge = Badge(
            user_id=user_id,
            event_id=event_id,
            badge_type=badge_type,
            badge_image=badge_image_url(badge_type),
            acquired_at=utcnow(),
        )
        db.add(badge)
        db.flush()
    return badge


def required_mission_ids(db: Session, event_id: int) -> list[int]:
    return list(
        db.scalars(
            select(Mission.id).where(
                Mission.event_id == event_id, Mission.required.is_(True), Mission.is_published.is_(True)
            )
        )
    )


def completed_required_count(db: Session, user_id: int, mission_ids: list[int]) -> int:
    if not mission_ids:
        return 0
    return db.scalar(
        select(func.count(MissionSubmission.id)).where(
            MissionSubmission.user_id == user_id,
            MissionSubmission.mission_id.in_(mission_ids),
            MissionSubmission.verification_status == SubmissionStatus.approved,
        )
    ) or 0


def try_complete_event(
    db: Session, user_id: int, event: Event, participation: Participation
) -> tuple[Badge | None, ExperienceCard | None]:
    """필수 미션을 모두 채웠으면 완료 뱃지와 카드를 발급한다. 필수 미션이 없는 행사는 발급하지 않는다."""
    mission_ids = required_mission_ids(db, event.id)
    if not mission_ids or completed_required_count(db, user_id, mission_ids) < len(mission_ids):
        return None, None

    participation_badge = get_or_issue_badge(db, user_id, event.id, BadgeType.participation)
    complete_badge = get_or_issue_badge(db, user_id, event.id, BadgeType.complete)

    card = db.scalar(select(ExperienceCard).where(ExperienceCard.user_id == user_id, ExperienceCard.event_id == event.id))
    if card is None:
        first_photo = db.scalar(
            select(MissionSubmission.image)
            .join(Mission, Mission.id == MissionSubmission.mission_id)
            .where(
                MissionSubmission.user_id == user_id,
                Mission.event_id == event.id,
                MissionSubmission.submission_type == MissionVerificationMethod.photo,
                MissionSubmission.image.is_not(None),
            )
            .order_by(MissionSubmission.submitted_at, MissionSubmission.id)
            .limit(1)
        )
        attended_at = as_utc(participation.verified_at or utcnow())
        card = ExperienceCard(
            user_id=user_id,
            event_id=event.id,
            participation_badge_id=participation_badge.id,
            complete_badge_id=complete_badge.id,
            event_image=event.thumbnail_image,
            user_image=first_photo,
            event_date=attended_at.astimezone(KST).date(),
            venue=event.venue_name,
        )
        db.add(card)
        db.flush()
    return complete_badge, card
