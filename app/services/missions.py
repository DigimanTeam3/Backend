"""Mission list, mission submission and experience-card assembly (S11 to S14).

Submissions go through the `submit_mission_and_unlock_reward` Postgres RPC, which writes
`mission_submissions`, `badges`, `experience_cards` and the participation status in one
transaction (INV-7). This module never writes those tables itself: it validates the
request, calls the RPC, maps its exceptions, and re-reads the rows the RPC created.
"""

from typing import Any

from postgrest.exceptions import APIError
from supabase import Client

from app.core.exceptions import AppError
from app.schemas.mission import (
    MissionItem,
    MissionList,
    MissionProgress,
    MissionSubmission,
    SubmissionCreate,
    SubmissionProgress,
    SubmissionResponse,
)
from app.schemas.reward import Badge, ExperienceCard
from app.services.storage import is_public_storage_url

MAX_SUBMISSION_TEXT = 200  # mission_submissions.text_content is VARCHAR(200)

# Participation states that the RPC accepts for a submission (M2 NOT_VERIFIED gate).
_SUBMIT_STATUSES = frozenset({"verified", "completed"})

# RAISE EXCEPTION messages of the submit RPC -> (HTTP status, code, client message).
_RPC_ERRORS: dict[str, tuple[int, str, str]] = {
    "MISSION_NOT_FOUND": (404, "MISSION_NOT_FOUND", "Mission not found"),
    "NOT_VERIFIED": (403, "NOT_VERIFIED", "Arrival verification is required first"),
    "ALREADY_SUBMITTED": (409, "ALREADY_SUBMITTED", "Mission already submitted"),
}

_UNIQUE_VIOLATION = "23505"


def build_experience_cards(client: Client, card_rows: list[dict]) -> list[ExperienceCard]:
    """Map experience_cards rows to models, in the same order.

    One `badges` query (`in_ id` over every participation_badge_id / complete_badge_id
    that is not None) and one `events` query (`in_ id`, for the titles). Skips a query
    when its id list is empty.
    """
    badge_ids: list[int] = []
    event_ids: list[int] = []
    for row in card_rows:
        for key in ("participation_badge_id", "complete_badge_id"):
            badge_id = row.get(key)
            if badge_id is not None and badge_id not in badge_ids:
                badge_ids.append(badge_id)
        event_id = row.get("event_id")
        if event_id is not None and event_id not in event_ids:
            event_ids.append(event_id)

    badges: dict[int, Badge] = {}
    if badge_ids:
        rows = client.table("badges").select("*").in_("id", badge_ids).execute().data
        badges = {r["id"]: Badge.from_row(r) for r in rows}

    events: dict[int, dict[str, Any]] = {}
    if event_ids:
        rows = (
            client.table("events").select("id,title,title_ja").in_("id", event_ids).execute().data
        )
        events = {r["id"]: r for r in rows}

    cards: list[ExperienceCard] = []
    for row in card_rows:
        event = events.get(row.get("event_id"), {})
        part_id = row.get("participation_badge_id")
        comp_id = row.get("complete_badge_id")
        cards.append(
            ExperienceCard.from_row(
                row,
                participation_badge=badges.get(part_id) if part_id is not None else None,
                complete_badge=badges.get(comp_id) if comp_id is not None else None,
                event_title=event.get("title"),
                event_title_ja=event.get("title_ja"),
            )
        )
    return cards


def list_missions(client: Client, *, event_id: int, user_id: int | None) -> MissionList:
    """Published missions of an event with the caller's progress (A5). 404 if no event."""
    if not client.table("events").select("id").eq("id", event_id).execute().data:
        raise AppError(404, "EVENT_NOT_FOUND", "Event not found")

    mission_rows = (
        client.table("missions")
        .select("*")
        .eq("event_id", event_id)
        .eq("is_published", True)
        .order("sort_order")
        .order("id")
        .execute()
        .data
    )
    required_ids = {row["id"] for row in mission_rows if row["required"] is True}

    can_submit = False
    submissions: dict[int, dict[str, Any]] = {}
    if user_id is not None:
        participation_rows = (
            client.table("participations")
            .select("status")
            .eq("user_id", user_id)
            .eq("event_id", event_id)
            .execute()
            .data
        )
        # Mirrors the RPC gate, so the flag stays true after `completed` (optional missions).
        can_submit = bool(participation_rows) and participation_rows[0]["status"] in (
            _SUBMIT_STATUSES
        )
        mission_ids = [row["id"] for row in mission_rows]
        if mission_ids:
            submission_rows = (
                client.table("mission_submissions")
                .select("*")
                .eq("user_id", user_id)
                .in_("mission_id", mission_ids)
                .execute()
                .data
            )
            submissions = {row["mission_id"]: row for row in submission_rows}

    # Same count as the RPC: approved submissions of published required missions.
    completed_required = sum(
        1
        for mission_id, row in submissions.items()
        if mission_id in required_ids and row["verification_status"] == "approved"
    )

    items = [
        MissionItem.from_row(
            row,
            my_submission=(
                MissionSubmission.from_row(submissions[row["id"]])
                if row["id"] in submissions
                else None
            ),
        )
        for row in mission_rows
    ]
    return MissionList(
        event_id=event_id,
        can_submit=can_submit,
        progress=MissionProgress(
            completed_required=completed_required, total_required=len(required_ids)
        ),
        items=items,
    )


def _validated_rpc_content(client: Client, body: SubmissionCreate) -> tuple[str | None, str | None]:
    """Return `(text_content, image_url)` for the RPC, or raise the A6 hand-check errors."""
    if body.submission_type == "photo":
        image_url = (body.image_url or "").strip()
        if not image_url:
            raise AppError(400, "IMAGE_REQUIRED", "An image is required", field="imageUrl")
        # R1: only public URLs of our own bucket, as returned by POST /uploads/images.
        if not is_public_storage_url(client, image_url):
            raise AppError(
                400, "IMAGE_REQUIRED", "Image must be an uploaded image URL", field="imageUrl"
            )
        return None, image_url

    # Length is measured after strip (brief); the stripped text is what gets stored,
    # so it always fits text_content VARCHAR(200).
    text = body.text.strip() if body.text is not None else ""
    if not 1 <= len(text) <= MAX_SUBMISSION_TEXT:
        raise AppError(
            400,
            "VALIDATION_ERROR",
            f"text must be 1 to {MAX_SUBMISSION_TEXT} characters",
            field="text",
        )
    return text, None


def _map_rpc_error(exc: APIError) -> AppError | None:
    if exc.code == _UNIQUE_VIOLATION:
        # A concurrent duplicate passed the RPC's EXISTS check and hit uq_submission_user_mission.
        status, code, message = _RPC_ERRORS["ALREADY_SUBMITTED"]
        return AppError(status, code, message)
    mapped = _RPC_ERRORS.get(exc.message) if isinstance(exc.message, str) else None
    if mapped is None:
        return None
    status, code, message = mapped
    return AppError(status, code, message)


def _fetch_by_id(client: Client, table: str, row_id: int) -> dict[str, Any]:
    rows = client.table(table).select("*").eq("id", row_id).execute().data
    if not rows:
        # The RPC just returned this id in the same request; a missing row is a server fault.
        raise RuntimeError(f"{table} row returned by the submit RPC was not found")
    return rows[0]


def submit_mission(
    client: Client, *, user_id: int, mission_id: int, body: SubmissionCreate
) -> SubmissionResponse:
    """Validate, call the submit RPC, and assemble the 201 body (A6)."""
    text_content, image_url = _validated_rpc_content(client, body)

    try:
        result = client.rpc(
            "submit_mission_and_unlock_reward",
            {
                "p_user_id": user_id,
                "p_mission_id": mission_id,
                "p_submission_type": body.submission_type,
                "p_text_content": text_content,
                "p_image_url": image_url,
            },
        ).execute()
    except APIError as exc:
        mapped = _map_rpc_error(exc)
        if mapped is None:
            # Unknown database error: let it surface as 500; never echo its text to the client.
            raise
        raise mapped from exc

    data: dict[str, Any] = result.data
    submission = MissionSubmission.from_row(
        _fetch_by_id(client, "mission_submissions", data["submission_id"])
    )

    complete_badge: Badge | None = None
    if data.get("complete_badge_id") is not None:
        complete_badge = Badge.from_row(_fetch_by_id(client, "badges", data["complete_badge_id"]))

    # R3: returned whenever the RPC returns the id, so later optional submissions repeat it.
    experience_card: ExperienceCard | None = None
    if data.get("experience_card_id") is not None:
        card_row = _fetch_by_id(client, "experience_cards", data["experience_card_id"])
        experience_card = build_experience_cards(client, [card_row])[0]

    return SubmissionResponse(
        submission=submission,
        progress=SubmissionProgress.from_row(data),
        complete_badge=complete_badge,
        experience_card=experience_card,
    )
