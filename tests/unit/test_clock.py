from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.clock import FixedTrialClock, SystemBangkokClock


def test_fixed_trial_clock_returns_required_instant() -> None:
    assert FixedTrialClock().now().isoformat() == "2026-09-18T10:00:00+07:00"


def test_fixed_clock_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        FixedTrialClock(datetime(2026, 9, 18, 10, 0))  # noqa: DTZ001 - verifies naive values are rejected


def test_system_clock_returns_bangkok_time() -> None:
    assert SystemBangkokClock().now().tzinfo == ZoneInfo("Asia/Bangkok")
