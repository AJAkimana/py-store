"""
Exchange rates for money records, cached in ExchangeRate.

get_rate(source, target, on) answers "how many `target` does one `source` buy":
- the same currency is always 1,
- a past day the API covers uses that day's rate,
- anything else (today, a future day, a day before the API's history) uses the latest rate,
  and a past day whose rate can't be fetched falls back to it too.
The returned Rate.date says which day's rate was used, so callers can show it.

Every fetch caches all the rates the API returned for that base, so the first lookup of
the day for a currency costs one request and the rest are database reads.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from django.utils import timezone

from app_utils.poxies.currency_proxy import API_HISTORY_START, fetch_rates, normalize_code
from apps.users.models import RATE_DECIMAL_PLACES, RATE_MAX_DIGITS, ExchangeRate

# The API publishes once a day, so yesterday's "latest" is still the latest
LATEST_MAX_AGE = timedelta(days=1)
_RATE_STEP = Decimal(1).scaleb(-RATE_DECIMAL_PLACES)
_RATE_LIMIT = Decimal(10) ** (RATE_MAX_DIGITS - RATE_DECIMAL_PLACES)


class RateUnavailable(Exception):
	"""The API couldn't be reached, or doesn't know one of the currencies."""


@dataclass(frozen=True)
class Rate:
	source: str  # ISO code, upper case
	target: str
	rate: Decimal  # how many `target` one `source` buys
	date: date  # the day the rate is for


def get_rate(source: str, target: str, on: Optional[date] = None) -> Rate:
	"""The rate from `source` to `target` for the day `on` (latest when None). Raises
	ValueError for an invalid code and RateUnavailable when no rate can be found."""
	src, tgt = normalize_code(source), normalize_code(target)
	today = timezone.localdate()
	if src == tgt:
		return Rate(src.upper(), tgt.upper(), Decimal(1), on or today)

	if on is not None and API_HISTORY_START <= on < today:
		rate = _cached(src, tgt, date=on) or _fetch(src, tgt, on)
		if rate:
			return rate

	rate = _cached(src, tgt, date__gte=today - LATEST_MAX_AGE) or _fetch(src, tgt, 'latest')
	if rate:
		return rate
	raise RateUnavailable(f'No exchange rate from {src.upper()} to {tgt.upper()} is available.')


def _cached(src: str, tgt: str, **date_filter) -> Optional[Rate]:
	row = ExchangeRate.objects.filter(
		base=src.upper(), target=tgt.upper(), **date_filter).order_by('-date').first()
	return Rate(row.base, row.target, row.rate, row.date) if row else None


def _fetch(src: str, tgt: str, period) -> Optional[Rate]:
	"""Fetch every rate for `src` on `period`, cache them, and return the one to `tgt`."""
	result = fetch_rates(src, period)
	if result is None:
		return None
	on, rates = result

	# Stored the way the column keeps them, so a cache hit returns the same number
	stored = {
		code: rate.quantize(_RATE_STEP)
		for code, rate in rates.items()
		if len(code) == 3 and code.isalpha() and rate < _RATE_LIMIT and rate.quantize(_RATE_STEP) > 0
	}
	ExchangeRate.objects.bulk_create(
		[ExchangeRate(base=src.upper(), target=code.upper(), date=on, rate=rate)
			for code, rate in stored.items()],
		ignore_conflicts=True,
	)
	if tgt not in stored:
		return None
	return Rate(src.upper(), tgt.upper(), stored[tgt], on)
