"""Participation and arrival-verification schemas (S09).

`VerifyRequest` carries the user's GPS fix. It is used only in memory by the verify
service and never stored (INV-6); no response model has a field for it.
"""

from typing import Any, Literal

from pydantic import Field

from app.core.time import to_kst_iso
from app.schemas.base import CamelModel
from app.schemas.reward import Badge


class Participation(CamelModel):
    id: int
    event_id: int
    status: Literal["joined", "verified", "completed"]
    verified_at: str | None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Participation":
        return cls(
            id=row["id"],
            event_id=row["event_id"],
            status=row["status"],
            verified_at=to_kst_iso(row.get("verified_at")),
        )


class VerifyRequest(CamelModel):
    # The bounds also reject NaN: JSON parsing accepts `NaN`, and a NaN distance
    # would slip past the radius check because `nan > radius` is False.
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy: float | None = Field(None, ge=0)


class VerifyResponse(CamelModel):
    participation_id: int
    event_id: int
    status: Literal["verified"]
    distance_meters: int
    verified_at: str
    participation_badge: Badge
