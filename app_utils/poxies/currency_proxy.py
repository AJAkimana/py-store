"""
Clients for the exchange rate APIs, tried in order:
1. Frankfurter v2 (https://frankfurter.dev): official rates from central banks, with daily
   history back to the 1990s for most currencies,
2. the free currency API (https://github.com/fawazahmed0/exchange-api): more codes (mostly
   crypto), but no rates before 2024-03-06.

Rates are kept exact as Decimals and never rounded: a rate like RWF -> USD (about 0.00069)
rounded to USD's 2 decimals would become 0. Only amounts are rounded, to their currency's
decimal places. Money records get their rates through apps.users.exchange_rates.get_rate,
which caches what is fetched here.
"""
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable, Optional

from .make_request import RequestClient, RequestConfig


FRANKFURTER = 'frankfurter'
CURRENCY_API = 'currency-api'

FRANKFURTER_URL = 'https://api.frankfurter.dev/v2/rates'
# The primary host, then the jsDelivr mirror the API documents as its fallback
CURRENCY_API_URLS = (
	'https://{period}.currency-api.pages.dev/v1/currencies/{base}.json',
	'https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{period}/v1/currencies/{base}.json',
)
# The currency API has no rates before this day
API_HISTORY_START = date(2024, 3, 6)
# Rates are looked up while a user waits, so fail fast: 2 attempts x 5s per host
REQUEST_CONFIG = RequestConfig(timeout=5, retries=1)
# The API's codes: ISO 4217 in lower case, plus some longer crypto codes
_CODE = re.compile(r'[a-z0-9]{2,10}')

# Used when the code isn't in the Currency table
_DECIMAL_PLACES = {
	'adp': 0,
	'bef': 0,
	'bhd': 3,
	'bif': 0,
	'byr': 0,
	'clf': 4,
	'clp': 0,
	'djf': 0,
	'eek': 0,
	'esp': 0,
	'gnf': 0,
	'grd': 0,
	'iqd': 3,
	'itl': 0,
	'isk': 0,
	'jod': 3,
	'jpy': 0,
	'kmf': 0,
	'krw': 0,
	'kwd': 3,
	'lyd': 3,
	'mgf': 0,
	'omr': 3,
	'pte': 1,
	'pyg': 0,
	'rwf': 0,
	'tnd': 3,
	'ugx': 0,
	'uyi': 0,
	'uyw': 4,
	'vnd': 0,
	'vuv': 0,
}


def normalize_code(code: Any) -> str:
	"""'USD ' -> 'usd'. Raises ValueError for anything that isn't a currency code, so user
	input never reaches the API's URL unchecked."""
	value = str(code or '').strip().lower()
	if not _CODE.fullmatch(value):
		raise ValueError(f'Invalid currency code: {code!r}')
	return value


def get_decimal_places(currency_code: str) -> int:
	"""
	Decimal places for a currency: the Currency table's minor_unit, else a built-in list,
	else 2.
	"""
	from apps.users.models import Currency  # pylint: disable=import-outside-toplevel  # app_utils loads before the apps

	code = str(currency_code or '').strip()
	minor_unit = Currency.objects.filter(code__iexact=code).values_list(
		'minor_unit', flat=True).first()
	if minor_unit is not None:
		return minor_unit
	return _DECIMAL_PLACES.get(code.lower(), 2)


def round_money(value: Decimal, places: int) -> Decimal:
	"""Round an amount to `places` decimals, halves away from zero (12.345 -> 12.35)."""
	return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class FetchedRates:
	"""Every rate one provider gave for a base currency on one day."""
	provider: str  # FRANKFURTER or CURRENCY_API
	on: date  # the day asked for; for 'latest', the newest day the provider reported
	rates: dict[str, Decimal]  # lower-case code -> how many of it one unit of the base buys
	# lower-case code -> the day that rate was published. Frankfurter answers a weekend or
	# holiday with the last rate within 14 days, so this can be before `on`.
	observed: dict[str, date] = field(default_factory=dict)

	def observed_on(self, code: str) -> date:
		return self.observed.get(code, self.on)


def _parse_period(period: Any) -> Any:
	"""'latest' or a date; raises ValueError for anything else."""
	if period == 'latest':
		return period
	return date.fromisoformat(str(period))


def _positive_decimal(value: Any) -> Optional[Decimal]:
	if isinstance(value, bool):
		return None
	try:
		# str() first: a float's shortest repr is the number the API sent
		number = Decimal(str(value))
	except InvalidOperation:
		return None
	return number if number.is_finite() and number > 0 else None


def _frankfurter_rows(params: dict[str, str]) -> list[tuple[date, str, Decimal]]:
	"""Frankfurter's [{date, base, quote, rate}] as (date, lower-case quote, rate) rows; []
	when it doesn't answer or knows nothing for these params."""
	client = RequestClient[list](config=REQUEST_CONFIG)
	response = client.request(url=FRANKFURTER_URL, params=params, expected_type=list, default=None)
	rows = []
	for row in response if isinstance(response, list) else ():
		if not isinstance(row, dict):
			continue
		try:
			on = date.fromisoformat(str(row.get('date')))
			code = normalize_code(row.get('quote'))
		except ValueError:
			continue
		rate = _positive_decimal(row.get('rate'))
		if rate is not None:
			rows.append((on, code, rate))
	return rows


def fetch_frankfurter(base_currency: str, period: Any = 'latest') -> Optional[FetchedRates]:
	"""Frankfurter's rates from one base currency, or None when it has none."""
	try:
		base = normalize_code(base_currency)
		period = _parse_period(period)
	except ValueError:
		return None

	params = {'base': base.upper()}
	if period != 'latest':
		params['date'] = period.isoformat()
	rows = _frankfurter_rows(params)
	if not rows:
		return None

	rates = {code: rate for _, code, rate in rows}
	observed = {code: on for on, code, _ in rows}
	on = max(observed.values()) if period == 'latest' else period
	return FetchedRates(FRANKFURTER, on, rates, observed)


def fetch_rate_series(
		base_currency: str, quote_currency: str, start: date, end: date) -> list[tuple[date, Decimal]]:
	"""
	Frankfurter's daily rates from `base_currency` to `quote_currency` between `start` and
	`end`, oldest first, as (published day, rate). Days with no new rate are left out, and the
	first row can be before `start`: it is the rate still in force on `start`. [] when
	unavailable; the currency API has no ranges.
	"""
	try:
		base, quote = normalize_code(base_currency), normalize_code(quote_currency)
	except ValueError:
		return []
	params = {'base': base.upper(), 'quotes': quote.upper(),
		'from': start.isoformat(), 'to': end.isoformat()}
	rows = [(on, rate) for on, code, rate in _frankfurter_rows(params) if code == quote]
	return sorted(rows)


def fetch_currencies(base_currency: str, period: Any = 'latest') -> dict[str, Any]:
	"""
	The currency API's response for one base currency, as-is:
	{'date': 'YYYY-MM-DD', base: {code: rate}}. `period` is 'latest' or a date. Returns {}
	when the code or period is invalid, the day is before the API's history, or no host
	answers, never made-up rates.
	"""
	try:
		base = normalize_code(base_currency)
		period = _parse_period(period)
	except ValueError:
		return {}
	if period != 'latest':
		if period < API_HISTORY_START:
			return {}
		period = period.isoformat()

	client = RequestClient[dict[str, Any]](config=REQUEST_CONFIG)
	for url in CURRENCY_API_URLS:
		response = client.request(
			url=url.format(period=period, base=base),
			expected_type=dict,
			default=None,
		)
		if isinstance(response, dict) and isinstance(response.get(base), dict):
			return response
	return {}


def fetch_currency_api(base_currency: str, period: Any = 'latest') -> Optional[FetchedRates]:
	"""The currency API's rates from one base currency, or None when it has none."""
	data = fetch_currencies(base_currency, period)
	if not data:
		return None
	try:
		on = date.fromisoformat(data.get('date'))
	except (TypeError, ValueError):
		return None

	rates = {}
	for code, rate in data[normalize_code(base_currency)].items():
		value = _positive_decimal(rate)
		if value is not None:
			rates[str(code).lower()] = value
	return FetchedRates(CURRENCY_API, on, rates)


def fetch_rates(
		base_currency: str, period: Any = 'latest', need: Optional[str] = None) -> Optional[FetchedRates]:
	"""
	Rates from one base currency for `period` ('latest' or a date), from the first provider
	that has them. With `need` (a code), a provider without a rate to it is skipped, but its
	answer is still returned when no provider has one. None when rates are unavailable.
	"""
	wanted = str(need or '').strip().lower()
	first = None
	for provider in (fetch_frankfurter, fetch_currency_api):
		result = provider(base_currency, period)
		if result is None:
			continue
		if not wanted or wanted in result.rates:
			return result
		first = first or result
	return first


def exchange_currencies(
		amount: Optional[float] = 1,
		base: str = 'usd',
		targets: Iterable[str] = ('usd',),
		period: Any = 'latest',
) -> list[dict[str, Any]]:
	"""
	Convert `amount` of `base` into each target currency the API knows. Returns [] when rates
	are unavailable.
	"""
	result = fetch_rates(base, period)
	if result is None:
		return []
	value = Decimal(str(amount if amount is not None else 1))
	base_code = str(base).strip()

	results = []
	for target in targets or ():
		target_code = str(target).strip()
		rate = result.rates.get(target_code.lower())
		if rate is None:
			continue
		results.append({
			'date': result.observed_on(target_code.lower()).isoformat(),
			'base': base_code.upper(),
			'target': target_code.upper(),
			'amount': float(round_money(value, get_decimal_places(base_code))),
			'converted_amount': float(round_money(value * rate, get_decimal_places(target_code))),
			'rate': float(rate),
		})

	return results
