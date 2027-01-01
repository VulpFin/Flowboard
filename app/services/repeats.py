# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 TG11
"""When a repeating task comes back.

A rule is stored on the task as a small subset of an iCalendar RRULE:

    FREQ=DAILY;INTERVAL=3
    FREQ=WEEKLY;INTERVAL=1;BYDAY=MO,TH
    FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=31     (the last day in shorter months)

Dates are worked out from the task's *anchor*, the day the rule put it on, and
not from its due date.  Moving one occurrence therefore does not move the rest.
This module only knows dates; services/tasks.py creates the occurrences.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Iterable, Optional, Tuple

DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WORKDAYS = (0, 1, 2, 3, 4)
MAX_INTERVAL = 365
UNITS = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month"}


@dataclass(frozen=True)
class Rule:
    freq: str
    interval: int = 1
    days: Tuple[int, ...] = ()       # WEEKLY: 0 = Monday
    month_day: Optional[int] = None  # MONTHLY: 1-31

    def __str__(self) -> str:
        out = f"FREQ={self.freq};INTERVAL={self.interval}"
        if self.days:
            out += ";BYDAY=" + ",".join(DAYS[d] for d in self.days)
        if self.month_day:
            out += f";BYMONTHDAY={self.month_day}"
        return out

    @property
    def text(self) -> str:
        """"every 2 weeks on Mon, Thu" """
        if self.freq == "WEEKLY" and self.interval == 1 and self.days == WORKDAYS:
            return "every weekday"
        unit = UNITS[self.freq]
        out = f"every {unit}" if self.interval == 1 else f"every {self.interval} {unit}s"
        if self.days:
            out += " on " + ", ".join(DAY_NAMES[d] for d in self.days)
        if self.month_day:
            out += f" on day {self.month_day}"
        return out

    def filled(self, day: date) -> "Rule":
        """Take a weekday or day of the month that was left out from `day`."""
        if self.freq == "WEEKLY" and not self.days:
            return replace(self, days=(day.weekday(),))
        if self.freq == "MONTHLY" and not self.month_day:
            return replace(self, month_day=day.day)
        return self

    def next_after(self, anchor: date, after: date) -> date:
        """The first date of this rule later than `after`, never before `anchor`."""
        rule = self.filled(anchor)
        n = rule.interval
        if rule.freq == "DAILY":
            return anchor + timedelta(days=n * max(0, (after - anchor).days // n + 1))
        if rule.freq == "WEEKLY":
            monday = anchor - timedelta(days=anchor.weekday())
            step = max(0, (after - monday).days // 7 // n)
            while True:
                for d in rule.days:
                    day = monday + timedelta(days=7 * n * step + d)
                    if day > after and day >= anchor:
                        return day
                step += 1
        first = anchor.year * 12 + anchor.month - 1
        step = max(0, (after.year * 12 + after.month - 1 - first) // n)
        while True:
            year, month = divmod(first + n * step, 12)
            day = date(year, month + 1, min(rule.month_day, calendar.monthrange(year, month + 1)[1]))
            if day > after and day >= anchor:
                return day
            step += 1


def _number(value: Any, lo: int, hi: int) -> int:
    n = int(str(value).strip())
    if not lo <= n <= hi:
        raise ValueError(f"{n} is not between {lo} and {hi}")
    return n


def parse(value: Any) -> Optional[Rule]:
    """A rule from its stored form; None for "does not repeat".

    Raises ValueError for anything that could not be followed exactly, such as
    an end date, so that a rule is refused instead of quietly changed.
    """
    text = str(value or "").strip().upper()
    if text.startswith("RRULE:"):
        text = text[6:]
    if text in ("", "NONE"):
        return None
    try:
        parts = dict(p.split("=", 1) for p in text.split(";") if p)
        if parts.get("WKST") == "MO":  # weeks start on Monday here
            del parts["WKST"]
        freq = parts.pop("FREQ")
        interval = _number(parts.pop("INTERVAL", 1), 1, MAX_INTERVAL)
        days = tuple(sorted({DAYS.index(d.strip()) for d in parts.pop("BYDAY", "").split(",") if d.strip()}))
        month_day = parts.pop("BYMONTHDAY", None)
        if month_day is not None:
            month_day = 31 if month_day == "-1" else _number(month_day, 1, 31)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"Can't read the repeat rule {str(value)[:80]!r}") from exc
    if freq == "DAILY" and days and interval == 1:
        freq = "WEEKLY"
    if freq == "YEARLY" and interval * 12 <= MAX_INTERVAL:
        freq, interval = "MONTHLY", interval * 12
    if parts or freq not in UNITS or (days and freq != "WEEKLY") or (month_day and freq != "MONTHLY"):
        raise ValueError(f"Flowboard can't repeat a task by {str(value)[:80]!r}")
    return Rule(freq, interval, days, month_day)


def from_form(freq: Optional[str], every: Any = 1, days: Iterable[str] = (), month_day: Any = None) -> Optional[str]:
    """The repeat fields of the add and edit forms as a stored rule.  Each part
    counts only for the kind of repeat it belongs to."""
    freq = (freq or "").strip().upper()
    if freq == "WEEKDAYS":
        return str(Rule("WEEKLY", 1, WORKDAYS))
    if freq not in UNITS:
        return None
    out = f"FREQ={freq};INTERVAL={str(every or 1).strip()}"
    chosen = ",".join(days or ())
    if freq == "WEEKLY" and chosen:
        out += f";BYDAY={chosen}"
    if freq == "MONTHLY" and str(month_day or "").strip():
        out += f";BYMONTHDAY={str(month_day).strip()}"
    return str(parse(out))


def describe(value: Any) -> str:
    """Template filter: a stored rule in words, or the text itself if unreadable."""
    try:
        rule = parse(value)
    except ValueError:
        return str(value)
    return rule.text if rule else "does not repeat"
