from fastapi import APIRouter, Response, status
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession
from app.core.config import settings
from app.core.enums import BadgeType, EventStatus, ParticipationStatus, ParticipationVerificationMethod
from app.core.exceptions import AppError
from app.core.time import to_kst, utcnow
from app.models import Participation
from app.schemas.badge import BadgeOut
from app.schemas.participation import ParticipationOut, VerifyRequest, VerifyResult
from app.services.events import event_status, get_event_or_404
from app.services.geo import haversine_m
from app.services.rewards import get_or_issue_badge

router = APIRouter(tags=["participations"])


@router.post(
    "/events/{event_id}/participation",
    response_model=ParticipationOut,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": ParticipationOut, "description": "이미 참여 기록이 있으면 기존 기록 반환"}},
)
def create_participation(event_id: int, db: DbSession, user: CurrentUser, response: Response) -> ParticipationOut:
    """행사 참여 기록 생성. 이미 있으면 중복 생성하지 않고 기존 기록을 200으로 돌려준다."""
    event = get_event_or_404(db, event_id)
    existing = db.scalar(select(Participation).where(Participation.user_id == user.id, Participation.event_id == event.id))
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return ParticipationOut.model_validate(existing)
    if event_status(event, utcnow()) == EventStatus.ended:
        raise AppError(400, "EVENT_ENDED", "종료된 행사입니다.")
    participation = Participation(user_id=user.id, event_id=event.id)
    db.add(participation)
    db.commit()
    db.refresh(participation)
    return ParticipationOut.model_validate(participation)


@router.get("/events/{event_id}/participation", response_model=ParticipationOut)
def get_my_participation(event_id: int, db: DbSession, user: CurrentUser) -> ParticipationOut:
    get_event_or_404(db, event_id)
    participation = db.scalar(
        select(Participation).where(Participation.user_id == user.id, Participation.event_id == event_id)
    )
    if participation is None:
        raise AppError(404, "PARTICIPATION_NOT_FOUND", "참여 기록이 없습니다.")
    return ParticipationOut.model_validate(participation)


@router.post("/participations/{participation_id}/verify", response_model=VerifyResult)
def verify_participation(participation_id: int, body: VerifyRequest, db: DbSession, user: CurrentUser) -> VerifyResult:
    """위치 기반 참여 인증 (기획서 6.7). 성공하면 참여 뱃지를 발급한다.

    좌표는 거리 판정에만 쓰고 저장하지 않는다.
    """
    participation = db.get(Participation, participation_id)
    if participation is None:
        raise AppError(404, "PARTICIPATION_NOT_FOUND", "참여 기록이 없습니다.")
    if participation.user_id != user.id:
        raise AppError(403, "FORBIDDEN", "본인의 참여 기록만 인증할 수 있습니다.")
    if participation.status == ParticipationStatus.verified:
        raise AppError(
            409,
            "ALREADY_VERIFIED",
            "이미 인증한 행사입니다.",
            {"participation": ParticipationOut.model_validate(participation).model_dump(mode="json")},
        )

    event = participation.event
    now = utcnow()
    current = event_status(event, now)
    period = {
        "start_datetime": to_kst(event.start_datetime).isoformat(),
        "end_datetime": to_kst(event.end_datetime).isoformat(),
    }
    if current == EventStatus.upcoming:
        raise AppError(400, "EVENT_NOT_STARTED", "아직 시작하지 않은 행사입니다.", period)
    if current == EventStatus.ended:
        raise AppError(400, "EVENT_ENDED", "종료된 행사입니다.", period)

    if body.accuracy is not None and body.accuracy > settings.MAX_LOCATION_ACCURACY_M:
        raise AppError(
            400,
            "LOW_ACCURACY",
            "위치 정확도가 낮습니다. 잠시 후 다시 시도해 주세요.",
            {"accuracy": body.accuracy, "max_accuracy": settings.MAX_LOCATION_ACCURACY_M},
        )

    distance = round(haversine_m(body.latitude, body.longitude, event.latitude, event.longitude), 1)
    if distance > event.verification_radius:
        raise AppError(
            400,
            "OUT_OF_RANGE",
            "행사장 인증 범위 밖입니다.",
            {"distance_m": distance, "radius_m": event.verification_radius},
        )

    participation.status = ParticipationStatus.verified
    participation.verification_method = ParticipationVerificationMethod.gps
    participation.verified_at = now
    badge = get_or_issue_badge(db, user.id, event.id, BadgeType.participation)
    db.commit()
    db.refresh(participation)
    db.refresh(badge)
    return VerifyResult(
        participation=ParticipationOut.model_validate(participation),
        distance_m=distance,
        badge=BadgeOut.model_validate(badge),
    )
