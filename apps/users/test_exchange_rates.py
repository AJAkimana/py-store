from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from app_utils.poxies import currency_proxy
from app_utils.poxies.currency_proxy import exchange_currencies, fetch_currencies, fetch_rates
from apps.users.exchange_rates import RateUnavailable, get_rate
from apps.users.models import Currency, ExchangeRate

FETCH_RATES = 'apps.users.exchange_rates.fetch_rates'
FETCH_CURRENCIES = 'app_utils.poxies.currency_proxy.fetch_currencies'


def rwf_response(on, usd=0.00069012345):
	return {'date': on.isoformat(), 'rwf': {'rwf': 1, 'usd': usd, 'eur': 0.00063, 'btc': 7.1e-09,
		'shib': 50.5, 'bad': 'x', 'neg': -1, 'flag': True}}


class CurrencyProxyTests(TestCase):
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

	def test_fetch_rates_keeps_only_positive_numbers_as_decimals(self):
		with mock.patch(FETCH_CURRENCIES, return_value=rwf_response(date(2026, 12, 1))):
			on, rates = fetch_rates('RWF')
		self.assertEqual(on, date(2026, 12, 1))
		self.assertEqual(rates['usd'], Decimal('0.00069012345'))
		self.assertEqual(set(rates), {'rwf', 'usd', 'eur', 'btc', 'shib'})

	def test_invalid_codes_and_periods_never_reach_the_api(self):
		with mock.patch.object(currency_proxy.RequestClient, 'request') as request:
			self.assertEqual(fetch_currencies('../usd'), {})
			self.assertEqual(fetch_currencies('usd', 'yesterday'), {})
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


class GetRateTests(TestCase):
	def setUp(self):
		self.today = timezone.localdate()

	def fetched(self, on, rates=None):
		return (on, rates or {'usd': Decimal('0.00069012345'), 'eur': Decimal('0.00063'),
			'btc': Decimal('7.1E-9'), 'shib': Decimal('50.5')})

	def test_same_currency_is_1_without_fetching(self):
		with mock.patch(FETCH_RATES) as fetch:
			rate = get_rate('rwf', 'RWF', date(2020, 1, 1))
		self.assertEqual((rate.rate, rate.date, rate.source), (Decimal(1), date(2020, 1, 1), 'RWF'))
		fetch.assert_not_called()

	def test_latest_is_fetched_once_then_cached_with_every_rate(self):
		with mock.patch(FETCH_RATES, return_value=self.fetched(self.today)) as fetch:
			first = get_rate('RWF', 'USD')
			second = get_rate('rwf', 'eur')
		fetch.assert_called_once_with('rwf', 'latest')
		self.assertEqual((first.rate, first.date), (Decimal('0.000690123450'), self.today))
		self.assertEqual(second.rate, Decimal('0.00063'))
		# 3-letter codes only; btc is kept to 12 places
		targets = set(ExchangeRate.objects.values_list('target', flat=True))
		self.assertEqual(targets, {'USD', 'EUR', 'BTC'})

	def test_yesterdays_latest_is_still_fresh(self):
		ExchangeRate.objects.create(base='RWF', target='USD', date=self.today - timedelta(days=1),
			rate=Decimal('0.0007'))
		with mock.patch(FETCH_RATES) as fetch:
			self.assertEqual(get_rate('rwf', 'usd').rate, Decimal('0.0007'))
		fetch.assert_not_called()

	def test_past_day_uses_that_days_rate(self):
		day = self.today - timedelta(days=30)
		with mock.patch(FETCH_RATES, return_value=self.fetched(day)) as fetch:
			rate = get_rate('rwf', 'usd', day)
			get_rate('rwf', 'usd', day)
		fetch.assert_called_once_with('rwf', day)
		self.assertEqual(rate.date, day)

	def test_day_before_the_api_history_uses_the_latest_rate(self):
		with mock.patch(FETCH_RATES, return_value=self.fetched(self.today)) as fetch:
			rate = get_rate('rwf', 'usd', date(2023, 1, 1))
		fetch.assert_called_once_with('rwf', 'latest')
		self.assertEqual(rate.date, self.today)

	def test_past_day_that_cant_be_fetched_falls_back_to_latest(self):
		day = self.today - timedelta(days=30)
		with mock.patch(FETCH_RATES, side_effect=[None, self.fetched(self.today)]):
			self.assertEqual(get_rate('rwf', 'usd', day).date, self.today)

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
