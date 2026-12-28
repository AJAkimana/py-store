"""
When a recurring transaction is due, as plain date arithmetic (no database).

A schedule starts on the first anchor date on or after its start, then repeats every
`interval` months (monthly) or years (yearly). Dates are always computed from the anchor,
never from the previous date, so a day the month doesn't have becomes its last day without
drifting: Jan 31 -> Feb 28 -> Mar 31, and Feb 29 yearly falls on Feb 28 in other years.
"""
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from typing import Iterator, Optional

MONTHLY = 'monthly'
YEARLY = 'yearly'


@dataclass(frozen=True)
class Schedule:
	frequency: str  # MONTHLY or YEARLY
	interval: int  # every `interval` months or years, at least 1
	anchor_day: int  # 1-31, clamped to the month's last day
	anchor_month: Optional[int]  # 1-12, yearly only
	start: date
	end: Optional[date] = None  # no due date after this day
	count: Optional[int] = None  # no more than this many due dates (a loan's instalments)

	@property
	def months_per_period(self) -> int:
		return self.interval * (12 if self.frequency == YEARLY else 1)


def clamped_date(year: int, month: int, day: int) -> date:
	"""`day` of the month, or the month's last day when it has fewer days."""
	return date(year, month, min(day, monthrange(year, month)[1]))


def _month_number(day: date) -> int:
	return day.year * 12 + day.month - 1


def _first_month(schedule: Schedule) -> int:
	"""The month (as a month number) of the first due date."""
	month = schedule.anchor_month if schedule.frequency == YEARLY else schedule.start.month
	first = _month_number(date(schedule.start.year, month, 1))
	unit = 12 if schedule.frequency == YEARLY else 1
	if _due_in(schedule, first) < schedule.start:
		first += unit
	return first


def _due_in(schedule: Schedule, month_number: int) -> date:
	year, month_index = divmod(month_number, 12)
	return clamped_date(year, month_index + 1, schedule.anchor_day)


def occurrences(
		schedule: Schedule, until: Optional[date] = None, after: Optional[date] = None) -> Iterator[date]:
	"""
	The due dates in order, up to `until` (included), the schedule's end and its count. Only
	dates after `after` are given, but the count still starts from the first. Without
	`until`, an end or a count the dates never stop: take what you need.
	"""
	month = _first_month(schedule)
	given = 0
	while schedule.count is None or given < schedule.count:
		due = _due_in(schedule, month)
		if (schedule.end and due > schedule.end) or (until and due > until):
			return
		given += 1
		if after is None or due > after:
			yield due
		month += schedule.months_per_period


def next_due(schedule: Schedule, after: Optional[date] = None) -> Optional[date]:
	"""The first due date after `after` (the very first without it); None when it has ended."""
	return next(occurrences(schedule, after=after), None)


def last_due(schedule: Schedule) -> Optional[date]:
	"""The final due date of a schedule with an end or a count; None when it never ends."""
	if schedule.end is None and schedule.count is None:
		return None
	last = None
	for due in occurrences(schedule):
		last = due
	return last
