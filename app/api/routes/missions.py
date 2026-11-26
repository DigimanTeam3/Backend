from fastapi import APIRouter, status
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession, OptionalUser
from app.core.enums import MissionVerificationMethod, ParticipationStatus, SubmissionStatus
from app.core.exceptions import AppError
from app.core.time import utcnow
from app.models import Mission, MissionSubmission, Participation
from app.schemas.badge import BadgeOut, ExperienceCardOut
from app.schemas.mission import (
    MissionListResponse,
    MissionOut,
    SubmissionCreate,
    SubmissionOut,
    SubmissionResult,
)
from app.services.events import get_event_or_404
from app.services.media import ensure_own_media_url
from app.services.rewards import try_complete_event

router = APIRouter(tags=["missions"])


@router.get("/events/{event_id}/missions", response_model=MissionListResponse)
def list_missions(event_id: int, db: DbSession, user: OptionalUser) -> MissionListResponse:
    get_event_or_404(db, event_id)
    missions = list(
        db.scalars(
            select(Mission)
            .where(Mission.event_id == event_id, Mission.is_published.is_(True))
            .order_by(Mission.sort_order, Mission.id)
        )
    )

    my_submissions: dict[int, MissionSubmission] = {}
    is_verified = False
    if user is not None and missions:
        subs = db.scalars(
            select(MissionSubmission).where(
                MissionSubmission.user_id == user.id, MissionSubmission.mission_id.in_([m.id for m in missions])
            )
        )
        my_submissions = {s.mission_id: s for s in subs}
    if user is not None:
        is_verified = (
            db.scalar(
                select(Participation.id).where(
                    Participation.user_id == user.id,
                    Participation.event_id == event_id,
                    Participation.status == ParticipationStatus.verified,
                )
            )
            is not None
        )

    items = [
        MissionOut(
            id=m.id,
            event_id=m.event_id,
            title=m.title,
            description=m.description,
            difficulty=m.difficulty,
            verification_method=m.verification_method,
            required=m.required,
            sort_order=m.sort_order,
            my_submission=SubmissionOut.model_validate(my_submissions[m.id]) if m.id in my_submissions else None,
        )
        for m in missions
    ]
    required = [m for m in missions if m.required]
    completed = sum(
        1
        for m in required
        if m.id in my_submissions and my_submissions[m.id].verification_status == SubmissionStatus.approved
    )
    return MissionListResponse(
        items=items, required_count=len(required), my_completed_required_count=completed, is_verified=is_verified
    )


@router.post(
    "/missions/{mission_id}/submissions", response_model=SubmissionResult, status_code=status.HTTP_201_CREATED
)
def submit_mission(mission_id: int, body: SubmissionCreate, db: DbSession, user: CurrentUser) -> SubmissionResult:
    """미션 결과 제출. 위치 인증을 마친 사용자만 가능. MVP는 제출 즉시 승인한다.

    이번 제출로 필수 미션을 모두 채우면 완료 뱃지와 Experience Card를 함께 돌려준다.
    """
    mission = db.get(Mission, mission_id)
    if mission is None or not mission.is_published:
        raise AppError(404, "MISSION_NOT_FOUND", "미션을 찾을 수 없습니다.")

    participation = db.scalar(
        select(Participation).where(Participation.user_id == user.id, Participation.event_id == mission.event_id)
    )
    if participation is None or participation.status != ParticipationStatus.verified:
        raise AppError(403, "NOT_VERIFIED", "행사 위치 인증 후에 미션을 제출할 수 있습니다.")

    exists = db.scalar(
        select(MissionSubmission.id).where(MissionSubmission.mission_id == mission.id, MissionSubmission.user_id == user.id)
    )
    if exists is not None:
        raise AppError(409, "ALREADY_SUBMITTED", "이미 제출한 미션입니다.")

    text = body.text.strip() if body.text else None
    if mission.verification_method == MissionVerificationMethod.photo:
        if not body.image:
            raise AppError(422, "IMAGE_REQUIRED", "사진을 올려 주세요.")
        ensure_own_media_url(body.image, "image")
    elif mission.verification_method == MissionVerificationMethod.text and not text:
        raise AppError(422, "TEXT_REQUIRED", "내용을 입력해 주세요.")
    if body.image and mission.verification_method == MissionVerificationMethod.text:
        ensure_own_media_url(body.image, "image")

    submission = MissionSubmission(
        mission_id=mission.id,
        user_id=user.id,
        submission_type=mission.verification_method,
        text=text,
        image=body.image,
        verification_status=SubmissionStatus.approved,
        submitted_at=utcnow(),
    )
    db.add(submission)
    db.flush()

    complete_badge, card = try_complete_event(db, user.id, participation.event, participation)
    db.commit()
    db.refresh(submission)
    return SubmissionResult(
        submission=SubmissionOut.model_validate(submission),
        complete_badge=BadgeOut.model_validate(complete_badge) if complete_badge else None,
        experience_card=ExperienceCardOut.model_validate(card) if card else None,
    )
