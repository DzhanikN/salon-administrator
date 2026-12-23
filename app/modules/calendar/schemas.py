from datetime import date, datetime, time
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Period(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    valid_from: date
    valid_until: date
    branch_id: UUID | None = None
    local_start: time | None = None
    local_end: time | None = None

    @field_validator("local_start", "local_end", mode="before")
    @classmethod
    def local_clock(cls, value):
        if value is not None and not isinstance(value, (str, time)):
            raise ValueError("Expected a local clock time")
        return value

    @model_validator(mode="after")
    def check_period(self):
        if self.valid_until < self.valid_from or not (1 < self.valid_from.year <= self.valid_until.year < 9999):
            raise ValueError("Invalid period")
        for value in (self.local_start, self.local_end):
            if value and (value.tzinfo or value.second or value.microsecond):
                raise ValueError("Expected local time in whole minutes")
        if self.local_start is not None and self.local_start == self.local_end:
            raise ValueError("Empty shift")
        return self


class Shift(Period):
    branch_id: UUID
    weekday: int = Field(strict=True, ge=1, le=7)
    local_start: time
    local_end: time


class ExceptionInput(Period):
    kind: Literal["extra", "day_off", "break", "vacation", "sick_leave"]

    @model_validator(mode="after")
    def check_kind(self):
        if self.kind in ("extra", "break"):
            if not self.branch_id or self.local_start is None or self.local_end is None:
                raise ValueError("Branch and times required")
            if self.valid_from != self.valid_until:
                raise ValueError("Provide the start date of the interval")
        elif self.local_start is not None or self.local_end is not None:
            raise ValueError("Full-day exception")
        if self.kind in ("vacation", "sick_leave") and self.branch_id:
            raise ValueError("Absence covers all branches")
        return self


class ExceptionView(ExceptionInput):
    id: UUID


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shifts: list[Shift] = Field(max_length=500)


class Schedule(ScheduleInput):
    exceptions: list[ExceptionView]


class Slot(BaseModel):
    starts_at: datetime
    ends_at: datetime
    timezone: str
