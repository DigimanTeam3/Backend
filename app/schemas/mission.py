"""Mission list and submission schemas (S10 to S13).

Request models hold only type constraints. The text length rule (`len(text.strip())`)
and the `IMAGE_REQUIRED` check live in the missions service, because they need their own
codes and semantics.
"""

from typing import Any, Literal

from app.core.time import to_kst_iso
from app.schemas.base import CamelModel
from app.schemas.reward import Badge, ExperienceCard


class MissionSubmission(CamelModel):
    id: int
    mission_id: int
    submission_type: Literal["photo", "text"]
    text: str | None
    image_url: str | None
    verification_status: Literal["approved", "pending", "rejected"]
    submitted_at: str
    # Frontend name (Δ6), always equal to image_url.
    image: str | None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "MissionSubmission":
        return cls(
            id=row["id"],
            mission_id=row["mission_id"],
            submission_type=row["submission_type"],
            # The only renamed column: `text_content` is `text` on the wire (S:213-221).
            text=row.get("text_content"),
            image_url=row.get("image_url"),
            verification_status=row["verification_status"],
            submitted_at=to_kst_iso(row["submitted_at"]),
            image=row.get("image_url"),
        )


class MissionItem(CamelModel):
    id: int
    event_id: int
    title: str
    title_ja: str | None
    description: str
    description_ja: str | None
    difficulty: Literal["easy", "normal", "hard"]
    verification_method: Literal["photo", "text"]
    required: bool
    sort_order: int
    my_submission: MissionSubmission | None = None

    @classmethod
    def from_row(
        cls, row: dict[str, Any], my_submission: MissionSubmission | None = None
    ) -> "MissionItem":
        return cls(
            id=row["id"],
            event_id=row["event_id"],
            title=row["title"],
            title_ja=row.get("title_ja"),
            description=row["description"],
            description_ja=row.get("description_ja"),
            difficulty=row["difficulty"],
            verification_method=row["verification_method"],
            required=row["required"],
            sort_order=row["sort_order"],
            my_submission=my_submission,
        )


class MissionProgress(CamelModel):
    completed_required: int
    total_required: int


class SubmissionProgress(MissionProgress):
    is_all_completed: bool

    @classmethod
    def from_row(cls, data: dict[str, Any]) -> "SubmissionProgress":
        """Build from the `submit_mission_and_unlock_reward` RPC result (snake_case keys)."""
        return cls(
            completed_required=data["completed_required"],
            total_required=data["total_required"],
            is_all_completed=data["is_all_completed"],
        )


class MissionList(CamelModel):
    """`GET /events/{eventId}/missions`. Not the paged list envelope."""

    event_id: int
    can_submit: bool
    progress: MissionProgress
    items: list[MissionItem]


class SubmissionCreate(CamelModel):
    # No length constraint on `text`: the service measures `len(text.strip())`.
    submission_type: Literal["photo", "text"]
    image_url: str | None = None
    text: str | None = None


class SubmissionResponse(CamelModel):
    submission: MissionSubmission
    progress: SubmissionProgress
    complete_badge: Badge | None
    experience_card: ExperienceCard | None
