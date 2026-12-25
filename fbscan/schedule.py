from __future__ import annotations

from datetime import datetime, time


def _hhmm(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def in_active_hours(enabled: bool, start: str, end: str, now_local: datetime) -> bool:
    if not enabled:
        return True
    start_t = _hhmm(start)
    end_t = _hhmm(end)
    current = now_local.timetz().replace(tzinfo=None)
    if start_t <= end_t:
        return start_t <= current <= end_t
    return current >= start_t or current <= end_t


def report_due(now_local: datetime, report_time: str, last_sent_date: str | None) -> bool:
    today = now_local.date().isoformat()
    if last_sent_date == today:
        return False
    threshold = _hhmm(report_time)
    current = now_local.timetz().replace(tzinfo=None)
    return current >= threshold
