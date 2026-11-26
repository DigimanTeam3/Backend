from pydantic import BaseModel, Field

from app.core.enums import MissionDifficulty, MissionVerificationMethod, SubmissionStatus
from app.schemas.badge import BadgeOut, ExperienceCardOut
from app.schemas.common import KSTDateTime, ORMModel


class SubmissionOut(ORMModel):
    id: int
    mission_id: int
    user_id: int
    submission_type: MissionVerificationMethod
    text: str | None
    image: str | None
    verification_status: SubmissionStatus
    submitted_at: KSTDateTime


class MissionOut(BaseModel):
    id: int
    event_id: int
    title: str
    description: str | None
    difficulty: MissionDifficulty
    verification_method: MissionVerificationMethod
    required: bool
    sort_order: int
    my_submission: SubmissionOut | None  # 로그인했을 때만


class MissionListResponse(BaseModel):
    items: list[MissionOut]
    required_count: int
    my_completed_required_count: int
    is_verified: bool  # 내가 이 행사 위치 인증을 했는지 (미션 제출 가능 여부)


class SubmissionCreate(BaseModel):
    """photo 미션: image(/uploads/images로 받은 URL) 필수 / text 미션: text 필수."""

    text: str | None = Field(None, max_length=2000)
    image: str | None = Field(None, max_length=500)


class SubmissionResult(BaseModel):
    submission: SubmissionOut
    complete_badge: BadgeOut | None  # 이번 제출로 필수 미션을 모두 채웠으면 발급
    experience_card: ExperienceCardOut | None
