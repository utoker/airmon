from datetime import datetime, timezone
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, field_validator

from .purifier import MAX_BOOST_MINUTES


class Reading(BaseModel):
    id: UUID
    # Must carry an offset. Stored as UTC, so every captured_at has the same
    # +00:00 suffix, which is what makes comparing them as strings safe.
    captured_at: AwareDatetime
    pm1: float | None = None
    pm25: float | None = None
    pm4: float | None = None
    pm10: float | None = None
    co2_ppm: int | None = None
    co2_warming: bool = False
    temp_c: float | None = None
    rh_pct: float | None = None

    @field_validator("captured_at")
    @classmethod
    def _to_utc(cls, v: datetime) -> datetime:
        return v.astimezone(timezone.utc)


class ReadingBatch(BaseModel):
    readings: list[Reading] = Field(min_length=1)


class PurifierBoost(BaseModel):
    # 0 clears the boost.
    minutes: int = Field(ge=0, le=MAX_BOOST_MINUTES)
