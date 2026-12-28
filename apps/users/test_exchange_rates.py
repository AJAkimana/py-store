from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from app_utils.poxies import currency_proxy
from app_utils.poxies.currency_proxy import (
	CURRENCY_API, FRANKFURTER, FetchedRates, exchange_currencies, fetch_currencies,
	fetch_currency_api, fetch_frankfurter, fetch_rate_series, fetch_rates)
from apps.users.exchange_rates import RateUnavailable, get_rate, get_rates
from apps.users.models import Currency, ExchangeRate

FETCH_RATES = 'apps.users.exchange_rates.fetch_rates'
FETCH_SERIES = 'apps.users.exchange_rates.fetch_rate_series'
FETCH_CURRENCIES = 'app_utils.poxies.currency_proxy.fetch_currencies'
FETCH_FRANKFURTER = 'app_utils.poxies.currency_proxy.fetch_frankfurter'
FETCH_CURRENCY_API = 'app_utils.poxies.currency_proxy.fetch_currency_api'


def rwf_response(on, usd=0.00069012345):
	return {'date': on.isoformat(), 'rwf': {'rwf': 1, 'usd': usd, 'eur': 0.00063, 'btc': 7.1e-09,
		'shib': 50.5, 'bad': 'x', 'neg': -1, 'flag': True}}


def frankfurter_rows(*rows):
	return [{'date': on, 'base': 'RWF', 'quote': quote, 'rate': rate} for on, quote, rate in rows]


def fetched(provider, rates, on=date(2026, 12, 1)):
	return FetchedRates(provider, on, {code: Decimal(rate) for code, rate in rates.items()})


class CurrencyApiTests(TestCase):
	def setUp(self):
		# exchange_currencies goes through fetch_rates, which tries Frankfurter first
		patcher = mock.patch(FETCH_FRANKFURTER, return_value=None)
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_rate_is_not_rounded_to_the_target_decimals(self):
		# Rounding 0.00069 to USD's 2 decimals used to give a rate of 0
		with mock.patch(FETCH_CURRENCIES, return_value=rwf_response(date(2026, 12, 1))):
			[usd] = exchange_currencies(10000, 'RWF', ['usd'])
		self.assertEqual(usd['rate'], 0.00069012345)
		self.assertEqual(usd['converted_amount'], 6.9)
		self.assertEqual((usd['base'], usd['target'], usd['date']), ('RWF', 'USD', '2026-12-01'))

	def test_amounts_use_the_currency_table_decimals(self):
		Currency.objects.create(code='USD', name='US Dollar', minor_unit=3)
		with mock.patch(FETCH_CURRENCIES, return_value=rwf_response(date(2026, 12, 1))):
			[usd] = exchange_currencies(10000.4, 'rwf', ['USD'])
		self.assertEqual(usd['converted_amount'], 6.902)  # 6.90151..., 3 places from the table
		self.assertEqual(usd['amount'], 10000)  # RWF: 0 places from the built-in list

	def test_unavailable_rates_give_no_result_instead_of_a_rate_of_1(self):
		with mock.patch(FETCH_CURRENCIES, return_value={}):
			self.assertEqual(exchange_currencies(5, 'rwf', ['usd']), [])

	def test_keeps_only_positive_numbers_as_decimals(self):
		with mock.patch(FETCH_CURRENCIES, return_value=rwf_response(date(2026, 12, 1))):
			result = fetch_currency_api('RWF')
		self.assertEqual((result.provider, result.on), (CURRENCY_API, date(2026, 12, 1)))
		self.assertEqual(result.rates['usd'], Decimal('0.00069012345'))
		self.assertEqual(set(result.rates), {'rwf', 'usd', 'eur', 'btc', 'shib'})

	def test_invalid_codes_periods_and_days_before_its_history_never_reach_the_api(self):
		with mock.patch.object(currency_proxy.RequestClient, 'request') as request:
			self.assertEqual(fetch_currencies('../usd'), {})
			self.assertEqual(fetch_currencies('usd', 'yesterday'), {})
			self.assertEqual(fetch_currencies('usd', date(2020, 1, 1)), {})
		request.assert_not_called()

	def test_falls_back_to_the_mirror(self):
		answer = rwf_response(date(2026, 12, 1))
		patched = mock.patch.object(
			currency_proxy.RequestClient, 'request', side_effect=[None, answer])
		with patched as request:
			self.assertEqual(fetch_currencies('rwf', date(2026, 12, 1)), answer)
		urls = [call.kwargs['url'] for call in request.call_args_list]
		self.assertIn('2026-12-01.currency-api.pages.dev', urls[0])
		self.assertIn('cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@2026-12-01', urls[1])


class FrankfurterTests(TestCase):
	def request(self, response):
		return mock.patch.object(currency_proxy.RequestClient, 'request', return_value=response)

	def test_latest_keeps_each_rates_own_day(self):
		rows = frankfurter_rows(('2026-12-28', 'USD', 0.0006765), ('2026-12-27', 'BTC', 7.1e-09),
			('2026-12-28', 'BAD', 'x'), ('not a day', 'EUR', 1), ('2026-12-28', 'NEG', -2))
		with self.request(rows) as request:
			result = fetch_frankfurter('rwf')
		self.assertEqual(request.call_args.kwargs['params'], {'base': 'RWF'})
		self.assertEqual((result.provider, result.on), (FRANKFURTER, date(2026, 12, 28)))
		self.assertEqual(result.rates, {'usd': Decimal('0.0006765'), 'btc': Decimal('7.1E-9')})
		self.assertEqual(result.observed_on('btc'), date(2026, 12, 27))

	def test_a_day_is_the_day_asked_for_with_the_published_day_per_rate(self):
		# Saturday: the BIF rate is Friday's
		rows = frankfurter_rows(('2026-12-26', 'USD', 0.00068), ('2026-12-25', 'BIF', 2.0))
		with self.request(rows) as request:
			result = fetch_frankfurter('RWF', date(2026, 12, 26))
		self.assertEqual(request.call_args.kwargs['params'], {'base': 'RWF', 'date': '2026-12-26'})
		self.assertEqual(result.on, date(2026, 12, 26))
		self.assertEqual(result.observed_on('bif'), date(2026, 12, 25))

	def test_no_answer_or_no_rows_is_none(self):
		for response in (None, [], {'status': 422, 'message': 'invalid currency: ABC'}):
			with self.request(response):
				self.assertIsNone(fetch_frankfurter('rwf'))
		with self.request([]) as request:
			self.assertIsNone(fetch_frankfurter('../rwf'))
		request.assert_not_called()

	def test_series_keeps_the_quote_oldest_first(self):
		rows = frankfurter_rows(('2018-01-02', 'USD', 0.00118), ('2017-12-29', 'USD', 0.00117),
			('2018-01-02', 'EUR', 0.001))
		with self.request(rows) as request:
			series = fetch_rate_series('rwf', 'usd', date(2018, 1, 1), date(2018, 1, 2))
		self.assertEqual(request.call_args.kwargs['params'],
			{'base': 'RWF', 'quotes': 'USD', 'from': '2018-01-01', 'to': '2018-01-02'})
		self.assertEqual(series, [(date(2017, 12, 29), Decimal('0.00117')),
			(date(2018, 1, 2), Decimal('0.00118'))])


class FetchRatesTests(TestCase):
	def test_frankfurter_first(self):
		frankfurter = fetched(FRANKFURTER, {'usd': '0.0007'})
		with mock.patch(FETCH_FRANKFURTER, return_value=frankfurter), \
				mock.patch(FETCH_CURRENCY_API) as currency_api:
			self.assertEqual(fetch_rates('rwf', need='usd'), frankfurter)
		currency_api.assert_not_called()

	def test_currency_api_when_frankfurter_is_down(self):
		currency_api = fetched(CURRENCY_API, {'usd': '0.0007'})
		with mock.patch(FETCH_FRANKFURTER, return_value=None), \
				mock.patch(FETCH_CURRENCY_API, return_value=currency_api):
			self.assertEqual(fetch_rates('rwf', date(2026, 12, 1)), currency_api)

	def test_currency_api_for_a_code_frankfurter_lacks(self):
		frankfurter = fetched(FRANKFURTER, {'usd': '0.0007'})
		currency_api = fetched(CURRENCY_API, {'usd': '0.0007', 'shib': '50'})
		with mock.patch(FETCH_FRANKFURTER, return_value=frankfurter), \
				mock.patch(FETCH_CURRENCY_API, return_value=currency_api):
			self.assertEqual(fetch_rates('rwf', need='SHIB'), currency_api)
			self.assertEqual(fetch_rates('rwf', need='xyz'), frankfurter)

	def test_none_when_no_provider_answers(self):
		with mock.patch(FETCH_FRANKFURTER, return_value=None), \
				mock.patch(FETCH_CURRENCY_API, return_value=None):
			self.assertIsNone(fetch_rates('rwf'))


class GetRateTests(TestCase):
	def setUp(self):
		self.today = timezone.localdate()

	def fetched(self, on, rates=None, observed=None):
		rates = rates or {'usd': Decimal('0.00069012345'), 'eur': Decimal('0.00063'),
			'btc': Decimal('7.1E-9'), 'shib': Decimal('50.5')}
		return FetchedRates(FRANKFURTER, on, rates, observed or {})

	def cache(self, day, rate='0.0007', fetched_at=None):
		return ExchangeRate.objects.create(base='RWF', target='USD', date=day, observed=day,
			rate=Decimal(rate), updated_at=fetched_at or timezone.now())

	def test_same_currency_is_1_without_fetching(self):
		with mock.patch(FETCH_RATES) as fetch:
			rate = get_rate('rwf', 'RWF', date(2020, 1, 1))
		self.assertEqual((rate.rate, rate.date, rate.source), (Decimal(1), date(2020, 1, 1), 'RWF'))
		fetch.assert_not_called()

	def test_latest_is_fetched_once_then_cached_with_every_rate(self):
		with mock.patch(FETCH_RATES, return_value=self.fetched(self.today)) as fetch:
			first = get_rate('RWF', 'USD')
			second = get_rate('rwf', 'eur')
		fetch.assert_called_once_with('rwf', 'latest', need='usd')
		self.assertEqual((first.rate, first.date, first.provider),
			(Decimal('0.000690123450'), self.today, FRANKFURTER))
		self.assertEqual(second.rate, Decimal('0.00063'))
		# 3-letter codes only; btc is kept to 12 places
		targets = set(ExchangeRate.objects.values_list('target', flat=True))
		self.assertEqual(targets, {'USD', 'EUR', 'BTC'})

	def test_yesterdays_latest_is_still_fresh(self):
		self.cache(self.today - timedelta(days=1))
		with mock.patch(FETCH_RATES) as fetch:
			self.assertEqual(get_rate('rwf', 'usd').rate, Decimal('0.0007'))
		fetch.assert_not_called()

	def test_past_day_uses_that_days_rate(self):
		day = self.today - timedelta(days=30)
		with mock.patch(FETCH_RATES, return_value=self.fetched(day)) as fetch:
			rate = get_rate('rwf', 'usd', day)
			get_rate('rwf', 'usd', day)
		fetch.assert_called_once_with('rwf', day, need='usd')
		self.assertEqual(rate.date, day)

	def test_weekend_gives_the_published_day_and_is_cached_for_the_day_asked(self):
		saturday, friday = date(2025, 6, 14), date(2025, 6, 13)
		answer = self.fetched(saturday, {'usd': Decimal('0.0007')}, {'usd': friday})
		with mock.patch(FETCH_RATES, return_value=answer) as fetch:
			first = get_rate('rwf', 'usd', saturday)
			second = get_rate('rwf', 'usd', saturday)
		fetch.assert_called_once()
		self.assertEqual((first.date, second.date), (friday, friday))
		row = ExchangeRate.objects.get()
		self.assertEqual((row.date, row.observed), (saturday, friday))

	def test_old_day_is_settled_and_never_fetched_again(self):
		day = self.today - timedelta(days=30)
		self.cache(day, fetched_at=timezone.now() - timedelta(days=20))
		with mock.patch(FETCH_RATES) as fetch:
			self.assertEqual(get_rate('rwf', 'usd', day).rate, Decimal('0.0007'))
		fetch.assert_not_called()

	def test_recent_day_is_fetched_again_after_a_day_and_the_revision_replaces_it(self):
		day = self.today - timedelta(days=2)
		self.cache(day, fetched_at=timezone.now() - timedelta(days=2))
		revised = self.fetched(day, {'usd': Decimal('0.00071')})
		with mock.patch(FETCH_RATES, return_value=revised) as fetch:
			self.assertEqual(get_rate('rwf', 'usd', day).rate, Decimal('0.00071'))
			get_rate('rwf', 'usd', day)
		fetch.assert_called_once()
		self.assertEqual(ExchangeRate.objects.get().rate, Decimal('0.00071'))

	def test_day_no_provider_has_uses_the_latest_rate(self):
		with mock.patch(FETCH_RATES, side_effect=[None, self.fetched(self.today)]) as fetch:
			rate = get_rate('rwf', 'usd', date(1990, 1, 1))
		self.assertEqual([call.args[1] for call in fetch.call_args_list], [date(1990, 1, 1), 'latest'])
		self.assertEqual(rate.date, self.today)

	def test_no_rate_raises(self):
		with mock.patch(FETCH_RATES, return_value=None):
			with self.assertRaises(RateUnavailable):
				get_rate('rwf', 'usd')
		with mock.patch(FETCH_RATES, return_value=self.fetched(self.today)):
			with self.assertRaises(RateUnavailable):
				get_rate('rwf', 'xyz')

	def test_invalid_code_raises_value_error(self):
		with self.assertRaises(ValueError):
			get_rate('rwf', '')


class GetRatesTests(TestCase):
	def test_one_series_request_with_weekends_carried_forward(self):
		# Fri 2025-06-13 .. Mon 2025-06-16; the series has no weekend rows
		series = [(date(2025, 6, 13), Decimal('0.0007')), (date(2025, 6, 16), Decimal('0.00071'))]
		with mock.patch(FETCH_SERIES, return_value=series) as fetch, mock.patch(FETCH_RATES) as one:
			rates = get_rates('RWF', 'usd', date(2025, 6, 13), date(2025, 6, 16))
			again = get_rates('rwf', 'USD', date(2025, 6, 13), date(2025, 6, 16))
		fetch.assert_called_once_with('rwf', 'usd', date(2025, 6, 13), date(2025, 6, 16))
		one.assert_not_called()
		sunday = rates[date(2025, 6, 15)]
		self.assertEqual((sunday.rate, sunday.date), (Decimal('0.0007'), date(2025, 6, 13)))
		self.assertEqual(rates[date(2025, 6, 16)].rate, Decimal('0.00071'))
		self.assertEqual(again, rates)
		self.assertEqual(ExchangeRate.objects.count(), 4)

	def test_only_missing_days_are_fetched(self):
		ExchangeRate.objects.create(base='RWF', target='USD', date=date(2025, 6, 13),
			observed=date(2025, 6, 13), rate=Decimal('0.0007'))
		series = [(date(2025, 6, 13), Decimal('0.0007')), (date(2025, 6, 14), Decimal('0.0008'))]
		with mock.patch(FETCH_SERIES, return_value=series) as fetch:
			rates = get_rates('rwf', 'usd', date(2025, 6, 13), date(2025, 6, 14))
		fetch.assert_called_once_with('rwf', 'usd', date(2025, 6, 14), date(2025, 6, 14))
		self.assertEqual(len(rates), 2)

	def test_days_the_series_lacks_fall_back_to_get_rate_or_are_left_out(self):
		# The only published rate is more than 14 days before the 20th
		series = [(date(2025, 6, 1), Decimal('0.0007'))]
		with mock.patch(FETCH_SERIES, return_value=series), \
				mock.patch(FETCH_RATES, return_value=None) as one:
			rates = get_rates('rwf', 'usd', date(2025, 6, 15), date(2025, 6, 16))
		self.assertEqual(set(rates), {date(2025, 6, 15)})
		self.assertEqual(one.call_count, 2)  # the 16th, then the latest rate

	def test_same_currency_is_1_every_day(self):
		with mock.patch(FETCH_SERIES) as fetch:
			rates = get_rates('rwf', 'rwf', date(2025, 1, 1), date(2025, 1, 3))
		fetch.assert_not_called()
		self.assertEqual({rate.rate for rate in rates.values()}, {Decimal(1)})
		self.assertEqual(len(rates), 3)
