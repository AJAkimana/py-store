"""
Client for the free currency API (https://github.com/fawazahmed0/exchange-api).

Rates are kept exact as Decimals and never rounded: a rate like RWF -> USD (about 0.00069)
rounded to USD's 2 decimals would become 0. Only amounts are rounded, to their currency's
decimal places. Money records get their rates through apps.users.exchange_rates.get_rate,
which caches what is fetched here.
"""
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Iterable, Optional

from .make_request import RequestClient, RequestConfig


# The primary host, then the jsDelivr mirror the API documents as its fallback
CURRENCY_API_URLS = (
	'https://{period}.currency-api.pages.dev/v1/currencies/{base}.json',
	'https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{period}/v1/currencies/{base}.json',
)
# The API has no rates before this day
API_HISTORY_START = date(2024, 3, 6)
# Rates are looked up while a user waits, so fail fast: at most 2 hosts x 2 attempts x 5s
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


def fetch_currencies(base_currency: str, period: Any = 'latest') -> dict[str, Any]:
	"""
	The API's response for one base currency, as-is: {'date': 'YYYY-MM-DD', base: {code: rate}}.
	`period` is 'latest' or a date. Returns {} when the code or period is invalid or no host
	answers, never made-up rates.
	"""
	try:
		base = normalize_code(base_currency)
		if period != 'latest':
			period = date.fromisoformat(str(period)).isoformat()
	except ValueError:
		return {}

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


def fetch_rates(base_currency: str, period: Any = 'latest') -> Optional[tuple[date, dict[str, Decimal]]]:
	"""
	Rates from one base currency as (the date the API reports, {code: rate}), where a rate is
	how many units of `code` one unit of the base buys. None when rates are unavailable.
	"""
	data = fetch_currencies(base_currency, period)
	if not data:
		return None
	try:
		on = date.fromisoformat(data.get('date'))
	except (TypeError, ValueError):
		return None

	rates = {}
	for code, rate in data[normalize_code(base_currency)].items():
		if isinstance(rate, bool):
			continue
		try:
			# str() first: a float's shortest repr is the number the API sent
			value = Decimal(str(rate))
		except InvalidOperation:
			continue
		if value.is_finite() and value > 0:
			rates[str(code).lower()] = value
	return on, rates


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
	on, rates = result
	value = Decimal(str(amount if amount is not None else 1))
	base_code = str(base).strip()

	results = []
	for target in targets or ():
		target_code = str(target).strip()
		rate = rates.get(target_code.lower())
		if rate is None:
			continue
		results.append({
			'date': on.isoformat(),
			'base': base_code.upper(),
			'target': target_code.upper(),
			'amount': float(round_money(value, get_decimal_places(base_code))),
			'converted_amount': float(round_money(value * rate, get_decimal_places(target_code))),
			'rate': float(rate),
		})

	return results
