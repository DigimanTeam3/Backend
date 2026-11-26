from pydantic import BaseModel, Field

from app.core.enums import ParticipationStatus, ParticipationVerificationMethod
from app.schemas.badge import BadgeOut
from app.schemas.common import KSTDateTime, ORMModel


class ParticipationOut(ORMModel):
    id: int
    event_id: int
    user_id: int
    status: ParticipationStatus
    verification_method: ParticipationVerificationMethod | None
    verified_at: KSTDateTime | None
    created_at: KSTDateTime


class VerifyRequest(BaseModel):
    """브라우저 Geolocation 값 그대로. 서버는 판정에만 쓰고 저장하지 않는다."""

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy: float | None = Field(None, ge=0, description="GeolocationCoordinates.accuracy (m)")


class VerifyResult(BaseModel):
    participation: ParticipationOut
    distance_m: float
    badge: BadgeOut
