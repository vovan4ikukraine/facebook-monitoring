from __future__ import annotations

import random
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

LONDON = ZoneInfo("Europe/London")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def london_now() -> datetime:
    return utcnow().astimezone(LONDON)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def rand_seconds(low: float, high: float) -> float:
    return random.uniform(low, high)


def money(value: float) -> str:
    rounded = round(float(value))
    if abs(float(value) - rounded) < 0.05:
        return f"£{int(rounded)}"
    return f"£{float(value):.2f}"


def miles_text(distance: float | None) -> str:
    if distance is None:
        return "distance n/a"
    if abs(distance - round(distance)) < 0.05:
        return f"{int(round(distance))} miles"
    return f"{distance:.1f} miles"
