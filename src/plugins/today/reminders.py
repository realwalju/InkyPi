"""Recurring household reminders such as bin night, written one per line.

Each line is ``<when>: <text>``. ``<when>`` is a day pattern, an optional time
window, and an optional "every N weeks from YYYY-MM-DD"::

    Wed 18:00-23:59: Bins out tonight
    Wed 18:00-23:59 every 2 weeks from 2026-12-02: Recycling goes out too
    weekdays 07:00-08:30: Pack lunches
    Sun 20:00-09:00: Plants need water      (ends at 09:00 the next morning)
    1st: Rent is due
    last: Change the HVAC filter

Day patterns: daily, weekdays, weekends, a day name (Mon, Tuesday), a list
(Mon,Thu), a range (Mon-Fri), a day of the month (1st, 15th, day 15), or
"last" for the last day of the month. Without a time window the reminder shows
all day. A window whose end is before its start runs past midnight. Lines
starting with # are ignored.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

DAY_NAMES = {
    "mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "weds": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5, "sun": 6, "sunday": 6,
}
MAX_RULES = 30
MAX_TEXT = 120

_LINE = re.compile(r"^(?P<when>.+?)\s*:\s+(?P<text>\S.*)$")
_WINDOW = re.compile(r"\b(?P<start>\d{1,2}:\d{2})\s*-\s*(?P<end>\d{1,2}:\d{2})\b")
_EVERY = re.compile(r"\bevery\s+(?P<n>\d+)\s+weeks?\s+from\s+(?P<anchor>\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
_MONTH_DAY = re.compile(r"^(?:day\s+)?(?P<day>\d{1,2})(?:st|nd|rd|th)?$", re.IGNORECASE)


@dataclass
class Rule:
    text: str
    weekdays: frozenset = frozenset()
    month_days: frozenset = frozenset()
    last_day: bool = False
    start: time = None
    end: time = None
    every_weeks: int = 1
    anchor: date = None

    def _day_matches(self, day):
        if self.weekdays and day.weekday() not in self.weekdays:
            return False
        if self.month_days or self.last_day:
            last = calendar.monthrange(day.year, day.month)[1]
            if not (day.day in self.month_days or (self.last_day and day.day == last)):
                return False
        if self.every_weeks > 1 and self.anchor:
            anchor_monday = self.anchor - timedelta(days=self.anchor.weekday())
            day_monday = day - timedelta(days=day.weekday())
            if ((day_monday - anchor_monday).days // 7) % self.every_weeks:
                return False
        return True

    def is_active(self, now):
        """True if the reminder should show at datetime ``now``."""
        today = now.date()
        clock = now.time().replace(tzinfo=None)
        if self.start is None:
            return self._day_matches(today)
        if self.start < self.end:
            return self._day_matches(today) and self.start <= clock < self.end
        # Window runs past midnight: started today, or started yesterday and still going.
        return (self._day_matches(today) and clock >= self.start) or \
            (self._day_matches(today - timedelta(days=1)) and clock < self.end)


def _parse_time(value):
    hours, minutes = (int(part) for part in value.split(":"))
    if hours == 24 and minutes == 0:
        return time(23, 59, 59)
    return time(hours, minutes)


def _parse_days(spec):
    """Return (weekdays, month_days, last_day) for a day pattern, or raise ValueError."""
    spec = spec.strip().lower()
    if spec in ("", "daily", "every day", "everyday"):
        return frozenset(), frozenset(), False
    if spec == "weekdays":
        return frozenset(range(5)), frozenset(), False
    if spec == "weekends":
        return frozenset((5, 6)), frozenset(), False
    if spec in ("last", "last day"):
        return frozenset(), frozenset(), True

    weekdays, month_days, last_day = set(), set(), False
    for part in re.split(r"\s*,\s*|\s+and\s+", spec):
        if not part:
            continue
        if "-" in part and all(p.strip() in DAY_NAMES for p in part.split("-", 1)):
            first, last = (DAY_NAMES[p.strip()] for p in part.split("-", 1))
            day = first
            while True:
                weekdays.add(day)
                if day == last:
                    break
                day = (day + 1) % 7
        elif part in DAY_NAMES:
            weekdays.add(DAY_NAMES[part])
        elif part in ("last", "last day"):
            last_day = True
        else:
            match = _MONTH_DAY.match(part)
            if not match or not 1 <= int(match.group("day")) <= 31:
                raise ValueError(f"Unknown day '{part}'")
            month_days.add(int(match.group("day")))
    return frozenset(weekdays), frozenset(month_days), last_day


def parse_rules(text):
    """Parse reminder lines. Returns (rules, errors) where errors are human-readable."""
    rules, errors = [], []
    for number, raw in enumerate(str(text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _LINE.match(line)
        if not match:
            errors.append(f"Line {number}: use 'when: text', e.g. 'Wed 18:00-23:59: Bins out'")
            continue
        when, message = match.group("when"), match.group("text").strip()[:MAX_TEXT]
        try:
            every_weeks, anchor = 1, None
            every = _EVERY.search(when)
            if every:
                every_weeks = max(1, int(every.group("n")))
                anchor = date.fromisoformat(every.group("anchor"))
                when = when[:every.start()] + when[every.end():]
            start = end = None
            window = _WINDOW.search(when)
            if window:
                start, end = _parse_time(window.group("start")), _parse_time(window.group("end"))
                if start == end:
                    raise ValueError("start and end times are the same")
                when = when[:window.start()] + when[window.end():]
            weekdays, month_days, last_day = _parse_days(when)
        except ValueError as e:
            errors.append(f"Line {number}: {e}")
            continue
        rules.append(Rule(message, weekdays, month_days, last_day, start, end, every_weeks, anchor))
        if len(rules) >= MAX_RULES:
            break
    return rules, errors


def active_reminders(text, now):
    """Texts of the reminders that apply at ``now``, in the order written."""
    rules, _ = parse_rules(text)
    return [rule.text for rule in rules if rule.is_active(now)]
