"""
Exchange rates for money records, cached in ExchangeRate.

get_rate(source, target, on) answers "how many `target` does one `source` buy":
- the same currency is always 1,
- a past day uses that day's rate (on a weekend or holiday, the last one published before),
- anything else (today, a future day, a day no provider has a rate for) uses the latest rate,
  and a past day whose rate can't be fetched falls back to it too.
The returned Rate.date is the day the rate was published, so callers can show it.

get_rates(source, target, start, end) gives a rate for every day of a period with one request,
for back-filling many records at once.

Every fetch caches all the rates the provider returned for that base, so the first lookup of
the day for a currency costs one request and the rest are database reads. Frankfurter can still
revise the rates of the last few days, so those are fetched again once a day.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable, Optional

from django.utils import timezone

from app_utils.poxies.currency_proxy import FRANKFURTER, fetch_rate_series, fetch_rates, normalize_code
from apps.users.models import RATE_DECIMAL_PLACES, RATE_MAX_DIGITS, ExchangeRate

# The providers publish once or a few times a day, so a rate fetched within a day is current
LATEST_MAX_AGE = timedelta(days=1)
# Rates of the last days can still be revised: cached ones are refreshed after LATEST_MAX_AGE
UNSETTLED_DAYS = 3
# Frankfurter's own limit for using an earlier rate on a day without one
MAX_CARRY = timedelta(days=14)
_RATE_STEP = Decimal(1).scaleb(-RATE_DECIMAL_PLACES)
_RATE_LIMIT = Decimal(10) ** (RATE_MAX_DIGITS - RATE_DECIMAL_PLACES)


class RateUnavailable(Exception):
	"""No provider could be reached, or none knows one of the currencies."""


@dataclass(frozen=True)
class Rate:
	source: str  # ISO code, upper case
	target: str
	rate: Decimal  # how many `target` one `source` buys
	date: date  # the day the rate was published
	provider: str = ''


@dataclass(frozen=True)
class _Row:
	"""One rate to cache: `rate` for `day`, published on `observed`."""
	day: date
	target: str
	rate: Decimal
	observed: date
	provider: str

	def as_rate(self, src: str) -> Rate:
		return Rate(src.upper(), self.target.upper(), self.rate, self.observed, self.provider)


def get_rate(source: str, target: str, on: Optional[date] = None) -> Rate:
	"""The rate from `source` to `target` for the day `on` (latest when None). Raises
	ValueError for an invalid code and RateUnavailable when no rate can be found."""
	src, tgt = normalize_code(source), normalize_code(target)
	today = timezone.localdate()
	if src == tgt:
		return Rate(src.upper(), tgt.upper(), Decimal(1), on or today)

	if on is not None and on < today:
		rate = _cached_day(src, tgt, on, today) or _fetch(src, tgt, on)
		if rate:
			return rate

	rate = _cached(src, tgt, date__gte=today - LATEST_MAX_AGE) or _fetch(src, tgt, 'latest')
	if rate:
		return rate
	raise RateUnavailable(f'No exchange rate from {src.upper()} to {tgt.upper()} is available.')


def get_rates(source: str, target: str, start: date, end: date) -> dict[date, Rate]:
	"""
	The rate from `source` to `target` for every day from `start` to `end`, like get_rate
	gives them, but past days come from one series request instead of one request each.
	A day no rate can be found for is left out. Raises ValueError for an invalid code.
	"""
	src, tgt = normalize_code(source), normalize_code(target)
	days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
	if src == tgt:
		return {day: Rate(src.upper(), tgt.upper(), Decimal(1), day) for day in days}

	today = timezone.localdate()
	past = [day for day in days if day < today]
	found = _cached_days(src, tgt, past, today) if past else {}
	missing = [day for day in past if day not in found]
	if missing:
		found.update(_fetch_series(src, tgt, missing))

	for day in days:
		if day in found:
			continue
		try:
			found[day] = get_rate(src, tgt, day)
		except RateUnavailable:
			pass
	return found


def _as_rate(row: ExchangeRate) -> Rate:
	return Rate(row.base, row.target, row.rate, row.observed or row.date, row.provider)


def _cached(src: str, tgt: str, **filters) -> Optional[Rate]:
	row = ExchangeRate.objects.filter(
		base=src.upper(), target=tgt.upper(), **filters).order_by('-date').first()
	return _as_rate(row) if row else None


def _is_settled(day: date, today: date) -> bool:
	return day < today - timedelta(days=UNSETTLED_DAYS)


def _cached_day(src: str, tgt: str, day: date, today: date) -> Optional[Rate]:
	if _is_settled(day, today):
		return _cached(src, tgt, date=day)
	return _cached(src, tgt, date=day, updated_at__gte=timezone.now() - LATEST_MAX_AGE)


def _cached_days(src: str, tgt: str, days: list[date], today: date) -> dict[date, Rate]:
	rows = ExchangeRate.objects.filter(
		base=src.upper(), target=tgt.upper(), date__range=(days[0], days[-1]))
	fresh_since = timezone.now() - LATEST_MAX_AGE
	return {
		row.date: _as_rate(row)
		for row in rows
		if _is_settled(row.date, today) or (row.updated_at and row.updated_at >= fresh_since)
	}


def _storable(rate: Decimal) -> Optional[Decimal]:
	"""The rate the way the column keeps it, so a cache hit returns the same number; None
	when it doesn't fit the column."""
	if rate >= _RATE_LIMIT:
		return None
	stored = rate.quantize(_RATE_STEP)
	return stored if stored > 0 else None


def _store(src: str, rows: Iterable[_Row]) -> None:
	"""Cache `rows`, replacing what was cached for the same days (a revised rate)."""
	ExchangeRate.objects.bulk_create(
		[ExchangeRate(base=src.upper(), target=row.target.upper(), date=row.day, rate=row.rate,
				observed=row.observed, provider=row.provider, updated_at=timezone.now())
			for row in rows],
		update_conflicts=True,
		unique_fields=['base', 'target', 'date'],
		update_fields=['rate', 'observed', 'provider', 'updated_at'],
	)


def _fetch(src: str, tgt: str, period) -> Optional[Rate]:
	"""Fetch every rate for `src` on `period`, cache them, and return the one to `tgt`."""
	result = fetch_rates(src, period, need=tgt)
	if result is None:
		return None

	rows = {}
	for code, rate in result.rates.items():
		stored = _storable(rate)
		if len(code) == 3 and code.isalpha() and stored is not None:
			rows[code] = _Row(result.on, code, stored, result.observed_on(code), result.provider)
	_store(src, rows.values())
	if tgt not in rows:
		return None
	return rows[tgt].as_rate(src)


def _fetch_series(src: str, tgt: str, days: list[date]) -> dict[date, Rate]:
	"""Fetch the series covering `days` (sorted), cache a rate for each day, and return them.
	A day without a published rate gets the last one before it, at most MAX_CARRY old."""
	series = fetch_rate_series(src, tgt, days[0], days[-1])
	rows = []
	index = -1
	for day in days:
		while index + 1 < len(series) and series[index + 1][0] <= day:
			index += 1
		if index < 0 or day - series[index][0] > MAX_CARRY:
			continue
		observed, rate = series[index]
		stored = _storable(rate)
		if stored is not None:
			rows.append(_Row(day, tgt, stored, observed, FRANKFURTER))
	_store(src, rows)
	return {row.day: row.as_rate(src) for row in rows}
