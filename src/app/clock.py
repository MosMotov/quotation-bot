from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from zoneinfo import ZoneInfo

BANGKOK = ZoneInfo("Asia/Bangkok")
TRIAL_NOW = datetime(2026, 9, 18, 10, 0, 0, tzinfo=BANGKOK)


class Clock(Protocol):
    def now(self) -> datetime: ...


@dataclass(frozen=True, slots=True)
class FixedTrialClock:
    instant: datetime = TRIAL_NOW

    def __post_init__(self) -> None:
        if self.instant.tzinfo is None or self.instant.utcoffset() is None:
            raise ValueError("FixedTrialClock requires a timezone-aware datetime")

    def now(self) -> datetime:
        return self.instant


class SystemBangkokClock:
    def now(self) -> datetime:
        return datetime.now(BANGKOK)


def utc_now():
    return datetime.now(timezone.utc)
