"""Participations and GPS arrival verification (S09-S10).

INV-6: the user's latitude, longitude and accuracy live only as local variables in
`verify_participation`. They are never written to a table, passed to the RPC, used
as a filter value, logged or put into an error message. The only value derived from
them that leaves this module is the rounded distance.

INV-7: the status change and the badge grant happen inside the Postgres RPC
`verify_participation_and_grant_badge`, never as separate writes from here.
"""

import math
from datetime import datetime, time, timedelta
from typing import Any

from postgrest.exceptions import APIError
from supabase import Client

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.time import parse_datetime, to_kst, to_kst_iso, utcnow
from app.schemas.participation import Participation, VerifyResponse
from app.schemas.reward import Badge, EventBrief

EARTH_RADIUS_M = 6_371_000

# Postgres SQLSTATE for a unique violation (uq_participations_user_event).
_UNIQUE_VIOLATION = "23505"
# Foreign-key violation: the event or the user row no longer exists (R21).
_FOREIGN_KEY_VIOLATION = "23503"

# RAISE EXCEPTION messages of verify_participation_and_grant_badge (0002_rpc_functions.sql).
_RPC_ERRORS: dict[str, tuple[int, str, str]] = {
    "PARTICIPATION_NOT_FOUND": (404, "PARTICIPATION_NOT_FOUND", "Participation not found"),
    "ALREADY_VERIFIED": (409, "ALREADY_VERIFIED", "Participation is already verified"),
}


def current_time() -> datetime:
    """Clock seam for the event time window; tests replace it with monkeypatch."""
    return utcnow()


def haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in metres between two WGS84 points."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, a)))


def _participation_not_found() -> AppError:
    return AppError(404, "PARTICIPATION_NOT_FOUND", "Participation not found")


def _get_event(client: Client, event_id: int) -> dict[str, Any] | None:
    rows = client.table("events").select("*").eq("id", event_id).execute().data
    return rows[0] if rows else None


def _get_user_participation(client: Client, user_id: int, event_id: int) -> dict[str, Any] | None:
    rows = (
        client.table("participations")
        .select("*")
        .eq("user_id", user_id)
        .eq("event_id", event_id)
        .execute()
        .data
    )
    return rows[0] if rows else None


def create_participation(
    client: Client, *, user_id: int, event_id: int
) -> tuple[Participation, bool]:
    """Join an event idempotently. Returns `(participation, created)`."""
    if _get_event(client, event_id) is None:
        raise AppError(404, "EVENT_NOT_FOUND", "Event not found")

    existing = _get_user_participation(client, user_id, event_id)
    if existing is not None:
        return Participation.from_row(existing), False

    try:
        rows = (
            client.table("participations")
            .insert({"user_id": user_id, "event_id": event_id})
            .execute()
            .data
        )
    except APIError as exc:
        if exc.code == _FOREIGN_KEY_VIOLATION:
            # R21: either the event or the user row vanished after the checks above.
            if _get_event(client, event_id) is None:
                raise AppError(404, "EVENT_NOT_FOUND", "Event not found") from None
            raise AppError(401, "UNAUTHORIZED", "The signed-in user no longer exists") from None
        if exc.code != _UNIQUE_VIOLATION:
            raise
        # A concurrent request inserted the row first; return that row.
        existing = _get_user_participation(client, user_id, event_id)
        if existing is None:
            raise
        return Participation.from_row(existing), False

    if rows:
        return Participation.from_row(rows[0]), True
    # insert returns the written row by default; fall back to a read if it did not.
    created = _get_user_participation(client, user_id, event_id)
    if created is None:
        raise RuntimeError("participation insert returned no row")
    return Participation.from_row(created), True


def get_participation(client: Client, *, user_id: int, event_id: int) -> Participation:
    row = _get_user_participation(client, user_id, event_id)
    if row is None:
        raise _participation_not_found()
    return Participation.from_row(row)


def _check_time_window(event: dict[str, Any], now: datetime) -> None:
    """L6: a midnight-KST end means the event runs through that whole KST day."""
    start = parse_datetime(event["start_date"])
    if now < start:
        raise AppError(400, "EVENT_NOT_STARTED", "Event has not started yet")

    end_kst = to_kst(parse_datetime(event["end_date"]))
    if end_kst.time() == time(0, 0, 0):
        if now >= end_kst + timedelta(days=1):
            raise AppError(400, "EVENT_ENDED", "Event has ended")
    elif now > end_kst:
        raise AppError(400, "EVENT_ENDED", "Event has ended")


def verify_participation(
    client: Client,
    *,
    user_id: int,
    participation_id: int,
    latitude: float,
    longitude: float,
    accuracy: float | None,
) -> VerifyResponse:
    """Run the seven checks of the brief in order, then the atomic RPC."""
    # 1. ownership
    rows = client.table("participations").select("*").eq("id", participation_id).execute().data
    if not rows:
        raise _participation_not_found()
    participation = rows[0]
    if participation["user_id"] != user_id:
        raise AppError(403, "FORBIDDEN", "Participation belongs to another user")

    # 2. already verified
    if participation["status"] in ("verified", "completed"):
        raise AppError(409, "ALREADY_VERIFIED", "Participation is already verified")

    # 3. venue location (the FK cascade guarantees the event row exists)
    event = _get_event(client, participation["event_id"])
    if event is None:
        raise _participation_not_found()
    if event.get("lat") is None or event.get("lng") is None:
        raise AppError(400, "EVENT_LOCATION_UNAVAILABLE", "Event location is unavailable")

    # 4. time window; current_time is looked up by module-global name so tests can patch it
    _check_time_window(event, current_time())

    # 5. GPS accuracy
    settings = get_settings()
    if accuracy is not None and accuracy > settings.max_location_accuracy_m:
        raise AppError(400, "LOW_ACCURACY", "Location accuracy is too low")

    # 6. distance; compared unrounded (R10), only the rounded value leaves this function
    radius = event.get("verification_radius")
    if radius is None:
        radius = settings.default_verification_radius_m
    distance = haversine_meters(latitude, longitude, event["lat"], event["lng"])
    if distance > radius:
        raise AppError(
            400,
            "OUT_OF_RANGE",
            "Outside the verification radius",
            detail={"distanceMeters": round(distance), "radiusMeters": radius},
        )

    # 7. atomic status change and badge grant; the RPC has no parameter for coordinates
    try:
        result = client.rpc(
            "verify_participation_and_grant_badge",
            {"p_participation_id": participation_id, "p_user_id": user_id, "p_method": "gps"},
        ).execute()
    except APIError as exc:
        mapped = _RPC_ERRORS.get(exc.message or "")
        if mapped is None:
            raise
        status, code, message = mapped
        raise AppError(status, code, message) from None

    data: dict[str, Any] = result.data
    verified_rows = (
        client.table("participations").select("*").eq("id", data["participation_id"]).execute().data
    )
    if not verified_rows:
        raise RuntimeError("verified participation row not found after RPC")
    badge_rows = (
        client.table("badges").select("*").eq("id", data["participation_badge_id"]).execute().data
    )
    if not badge_rows:
        raise RuntimeError("participation badge row not found after RPC")

    # The badge names the participation's event, loaded in step 3; reuse that row.
    badge_row = badge_rows[0]
    badge_event = (
        event if badge_row["event_id"] == event["id"] else _get_event(client, badge_row["event_id"])
    )
    badge = Badge.from_row(
        badge_row, event=EventBrief.from_row(badge_event) if badge_event is not None else None
    )

    verified_at = to_kst_iso(verified_rows[0].get("verified_at"))
    if verified_at is None:
        raise RuntimeError("verified_at is empty after RPC")

    # ids and status come from the RPC result (C1); verified_at from the re-select.
    return VerifyResponse(
        participation_id=data["participation_id"],
        event_id=data["event_id"],
        status=data["status"],
        distance_meters=round(distance),
        verified_at=verified_at,
        participation_badge=badge,
    )
