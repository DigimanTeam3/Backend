"""SQLAlchemy 모델 모음. 새 모델은 여기서 import 해야 Alembic autogenerate가 인식한다."""

from app.db.base import Base
from app.models.badge import Badge, ExperienceCard
from app.models.event import Event
from app.models.mission import Mission, MissionSubmission
from app.models.participation import Participation
from app.models.recruitment import Comment, RecruitmentPost
from app.models.user import User

__all__ = [
    "Badge",
    "Base",
    "Comment",
    "Event",
    "ExperienceCard",
    "Mission",
    "MissionSubmission",
    "Participation",
    "RecruitmentPost",
    "User",
]
