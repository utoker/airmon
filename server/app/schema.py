from datetime import datetime, timezone
from typing import Annotated, Literal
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


# --- Responses -------------------------------------------------------------------
#
# These pin the wire format the dashboard, Home Assistant and the purifier
# ESP32s already parse. Timestamps stay the ISO-8601 strings the server has
# always sent (stored values pass through as-is), and co2_warming stays 0/1
# because Home Assistant checks it with `is number`.

Timestamp = Annotated[str, Field(description="ISO-8601, UTC, +00:00 suffix")]


class Health(BaseModel):
    status: Literal["ok"]


class IngestResult(BaseModel):
    inserted: int
    duplicates: int = Field(description="readings whose id was already stored")
    total: int


class RawPoint(BaseModel):
    captured_at: Timestamp
    pm1: float | None
    pm25: float | None
    pm4: float | None
    pm10: float | None
    co2_ppm: int | None
    co2_warming: Literal[0, 1] = Field(description="1 if taken during the CO2 sensor's warm-up")
    temp_c: float | None
    rh_pct: float | None
    n: Literal[1] = 1


class AggregatePoint(BaseModel):
    """One minute or hour bucket. The base fields are averages, so chart code
    can treat raw and aggregate points alike; min and max sit alongside."""

    captured_at: Timestamp = Field(description="bucket start")
    pm1: float | None
    pm1_min: float | None
    pm1_max: float | None
    pm25: float | None
    pm25_min: float | None
    pm25_max: float | None
    pm4: float | None
    pm4_min: float | None
    pm4_max: float | None
    pm10: float | None
    pm10_min: float | None
    pm10_max: float | None
    co2_ppm: float | None = Field(description="average over readings outside the warm-up")
    # Whole ppm. Stored buckets read back as REAL (500.0) and on-the-fly ones
    # as INTEGER (500); int makes both 500.
    co2_min: int | None
    co2_max: int | None
    co2_warming: Literal[0] = 0
    co2_warming_n: int = Field(description="warm-up readings left out of the CO2 stats")
    temp_c: float | None
    temp_min: float | None
    temp_max: float | None
    rh_pct: float | None
    rh_min: float | None
    rh_max: float | None
    n: int = Field(description="readings in the bucket")


class RawReadings(BaseModel):
    resolution: Literal["5s"]
    bucket_seconds: int
    count: int
    readings: list[RawPoint]


class AggregateReadings(BaseModel):
    resolution: Literal["1m", "1h"]
    bucket_seconds: int
    count: int
    readings: list[AggregatePoint]


ReadingsResponse = Annotated[RawReadings | AggregateReadings, Field(discriminator="resolution")]


class PurifierTarget(BaseModel):
    purifier: str
    duty_pct: int
    pm25_avg: float | None = Field(description="mean PM2.5 over the window, None if no readings")
    n: int = Field(description="PM2.5 readings in the window")
    window_minutes: int
    reason: Literal["curve", "stale", "fixed", "boost"]
    boost_until: Timestamp | None
    computed_at: Timestamp


class BoostResult(BaseModel):
    purifier: str
    boost_until: Timestamp | None
