"""Local civil-time rules, UTC work windows and elapsed service durations."""

from datetime import date, datetime, timedelta, timezone
from typing import Iterable
from zoneinfo import ZoneInfo

from app.modules.calendar.models import CalendarRule

UTC = timezone.utc
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
Window = tuple[datetime, datetime]


def merge(intervals: Iterable[Window]) -> list[Window]:
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    return merged


def subtract(work: list[Window], closures: list[Window]) -> Iterable[Window]:
    """Both inputs are sorted and merged. All intervals are half-open."""
    i = 0
    for start, end in work:
        while i < len(closures) and closures[i][0] < end:
            left, right = closures[i]
            if left > start:
                yield start, left
            start = max(start, right)
            if right >= end:
                break
            i += 1
        if start < end:
            yield start, end


def utc_parts(start: datetime, end: datetime, zone: ZoneInfo) -> Iterable[Window]:
    """Convert at most one local day. Keep both folds and omit nonexistent minutes."""
    offsets = {point.replace(tzinfo=zone, fold=fold).utcoffset()
               for point in (start, end) for fold in (0, 1)}
    if len(offsets) == 1:
        yield start.replace(tzinfo=zone).astimezone(UTC), end.replace(tzinfo=zone).astimezone(UTC)
        return
    # In a transition window a continuous wall-clock interval can be disjoint in UTC.
    minute = start
    while minute < end:
        for fold in (0, 1):
            instant = minute.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            local = instant.astimezone(zone)
            if local.replace(tzinfo=None) == minute and local.fold == fold:
                yield instant, instant + MINUTE
        minute += MINUTE


def local_interval(rule: CalendarRule, day: date) -> Window:
    start = datetime.combine(day, rule.local_start)
    end = datetime.combine(day, rule.local_end)
    return start, end if end > start else end + DAY


def windows(rules: list[CalendarRule], branch_id, zone: ZoneInfo,
            first: date = date.min, last: date = date.max) -> list[Window]:
    work, closed = [], []
    for rule in rules:
        if rule.branch_id is not None and rule.branch_id != branch_id:
            continue
        if rule.kind == "regular":
            day = max(first, rule.valid_from)
            day += timedelta(days=(rule.weekday - day.isoweekday()) % 7)
            while day <= min(last, rule.valid_until):
                work.append(local_interval(rule, day))
                day += 7 * DAY
        elif rule.kind in {"extra", "break"}:
            target = work if rule.kind == "extra" else closed
            target.append(local_interval(rule, rule.valid_from))
        else:
            closed.append((datetime.combine(rule.valid_from, datetime.min.time()),
                           datetime.combine(rule.valid_until + DAY, datetime.min.time())))

    parts = []
    for start, end in subtract(merge(work), merge(closed)):
        while start < end:
            midnight = datetime.combine(start.date() + DAY, datetime.min.time())
            stop = min(end, midnight)
            parts.extend(utc_parts(start, stop, zone))
            start = stop
    return merge(parts)


def slots(work: list[Window], zone: ZoneInfo, step: int, duration: int,
          earliest: datetime, latest: datetime) -> Iterable[Window]:
    """Scan real minutes; grid alignment is measured from local midnight."""
    length = duration * MINUTE
    for start, end in work:
        stop = min(end, latest)
        if stop - max(start, earliest) < length:
            continue
        if start < earliest:
            start += ((earliest - start) // MINUTE) * MINUTE
            if start < earliest:
                start += MINUTE
        while start <= stop - length:
            local = start.astimezone(zone)
            if (local.hour * 60 + local.minute) % step == 0:
                yield local, (start + length).astimezone(zone)
            start += MINUTE
