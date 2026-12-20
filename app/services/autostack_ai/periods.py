"""Reporting periods in shop business dates, each with a like-for-like comparison period.

Comparisons are equivalent, never a part-period against a full one:
- today        vs the same weekday last week
- week         Monday to today vs the same days last week
- month        1st to today vs the same days of last month (capped at last month's length)
- last_month   the whole previous month vs the whole month before it
- last_30 / last_90 / custom   vs the period of equal length immediately before
"""
import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

KINDS = ("today", "week", "month", "last_month", "last_30", "last_90", "custom")
MAX_CUSTOM_DAYS = 366


class PeriodError(ValueError):
    pass


@dataclass(frozen=True)
class Period:
    kind: str
    start: date
    end: date            # inclusive
    label: str
    compare: Optional["Period"] = None

    @property
    def days(self):
        return (self.end - self.start).days + 1

    def as_dict(self):
        data = {"kind": self.kind, "start": self.start.isoformat(), "end": self.end.isoformat(),
                "label": self.label, "days": self.days}
        if self.compare:
            data["compare"] = self.compare.as_dict()
        return data


def _fmt(d):
    return f"{d.day} {d.strftime('%b %Y')}"


def _range_label(start, end):
    return _fmt(start) if start == end else f"{_fmt(start)} – {_fmt(end)}"


def _previous_equal(start, end, kind):
    length = (end - start).days + 1
    p_end = start - timedelta(days=1)
    p_start = p_end - timedelta(days=length - 1)
    return Period(kind, p_start, p_end, _range_label(p_start, p_end))


def resolve(kind, today, start=None, end=None):
    """The period for a kind, relative to the shop's business date `today`."""
    if kind not in KINDS:
        raise PeriodError("Unknown period")
    if kind == "today":
        prev = today - timedelta(days=7)
        return Period(kind, today, today, "Today", Period("compare", prev, prev, f"the same {prev.strftime('%A')} last week"))
    if kind == "week":
        start = today - timedelta(days=today.weekday())
        return Period(kind, start, today, "This week",
                      Period("compare", start - timedelta(days=7), today - timedelta(days=7), "the same days last week"))
    if kind == "month":
        start = today.replace(day=1)
        prev_end_of_month = start - timedelta(days=1)
        p_start = prev_end_of_month.replace(day=1)
        p_end = p_start.replace(day=min(today.day, prev_end_of_month.day))
        return Period(kind, start, today, "This month",
                      Period("compare", p_start, p_end, f"the same days of {p_start.strftime('%B')}"))
    if kind == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        start = end.replace(day=1)
        b_end = start - timedelta(days=1)
        b_start = b_end.replace(day=1)
        return Period(kind, start, end, start.strftime("%B %Y"),
                      Period("compare", b_start, b_end, b_start.strftime("%B %Y")))
    if kind in ("last_30", "last_90"):
        n = 30 if kind == "last_30" else 90
        start = today - timedelta(days=n - 1)
        return Period(kind, start, today, f"Last {n} days", _previous_equal(start, today, "compare"))
    # custom
    try:
        start = date.fromisoformat(str(start))
        end = date.fromisoformat(str(end))
    except (TypeError, ValueError):
        raise PeriodError("Enter a start and end date")
    if end < start:
        raise PeriodError("The end date is before the start date")
    if end > today:
        raise PeriodError("The end date is in the future")
    if (end - start).days + 1 > MAX_CUSTOM_DAYS:
        raise PeriodError(f"Choose at most {MAX_CUSTOM_DAYS} days")
    return Period(kind, start, end, _range_label(start, end), _previous_equal(start, end, "compare"))


def month_bounds(year, month):
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
