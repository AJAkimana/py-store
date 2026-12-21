from datetime import date
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from unittest import mock

from django.core import signing
from django.test import TestCase, override_settings

from apps.budgets.models import Budget, BudgetAllocation, BudgetItem
from apps.households import currency_change
from apps.households.currency_change import CurrencyChangeError
from apps.households.models import BaseCurrencyChange, Household
from apps.properties.models import Property
from apps.stores.models import Store
from apps.users.currencies import get_or_create_currency
from apps.users.exchange_rates import Rate
from apps.users.models import User, UserSettings
from d2dstore.schema import schema

_seq = count()
TODAY = date(2026, 12, 21)
# Today's rates, to whichever currency is asked
RATES = {
	('RWF', 'USD'): '0.0005', ('EUR', 'USD'): '1.1', ('USD', 'RWF'): '2100', ('EUR', 'RWF'): '1700'}


def fake_rate(source, target, _on=None):
	return Rate(source, target, Decimal(RATES[(source, target)]), TODAY)


def make_user():
	n = next(_seq)
	return User.objects.create(
		first_name='Test', last_name=f'User{n}', middle_name='', user_name=f'chg{n}',
		phone=f'0770000{n:03d}', email=f'chg{n}@example.com')


@override_settings(SYSTEM_CURRENCY='RWF')
@mock.patch('apps.households.currency_change.get_rate', side_effect=fake_rate)
class CurrencyChangeTests(TestCase):
	def setUp(self):
		self.rwf, self.usd, self.eur = (get_or_create_currency(c) for c in ('RWF', 'USD', 'EUR'))
		self.owner, self.member = make_user(), make_user()
		self.home = Household.objects.create(name='Home', created_by=self.owner)
		self.home.members.add(self.owner, through_defaults={'access_level': 1})
		self.home.members.add(self.member, through_defaults={'access_level': 3})

	def store(self, amount, currency=None, rate=None, user=None, household=None, **extra):
		record = Store(user=user or self.owner, household=household or self.home,
			description=f'tx {next(_seq)}', action_date=date(2026, 12, 1), **extra)
		record.set_money(amount, currency, rate)
		record.save()
		return record

	def amounts(self, *records):
		return [type(r).all_objects.get(pk=r.pk) for r in records]

	def test_round_trip_restores_every_amount(self, _):
		rwf = self.store(29000)
		usd = self.store(20, self.usd, rate=1450)  # RWF 29,000
		eur = self.store(10, self.eur, rate=1600)  # RWF 16,000
		gone = self.store(2000)
		gone.delete()

		preview = currency_change.preview(self.owner, self.home, 'usd')
		self.assertEqual(set(preview.rates), {'RWF', 'EUR'})
		self.assertEqual(preview.counts['transactions'], {'exact': 1, 'saved_rate': 0, 'current_rate': 3})
		currency_change.change(self.owner, self.home, preview.token)

		rwf, usd, eur, gone = self.amounts(rwf, usd, eur, gone)
		self.assertEqual([r.amount for r in (rwf, usd, eur, gone)],
			[Decimal('14.5'), Decimal('20'), Decimal('11'), Decimal('1')])
		self.assertEqual((usd.rate, usd.rate_date), (1, None))
		self.assertEqual((eur.rate, eur.rate_date, eur.entry_rate), (Decimal('1.1'), TODAY, 1600))
		self.assertEqual((rwf.orig_amount, rwf.entry_base), (29000, self.rwf))  # never touched

		back = currency_change.preview(self.owner, Household.objects.get(pk=self.home.pk), 'RWF')
		self.assertEqual(back.counts['transactions'], {'exact': 2, 'saved_rate': 2, 'current_rate': 0})
		self.assertEqual(back.rates, {})  # nothing needs today's rate
		currency_change.change(self.owner, self.home, back.token)
		self.assertEqual([r.amount for r in self.amounts(rwf, usd, eur, gone)],
			[29000, 29000, 16000, 2000])

	def test_converts_the_households_money_and_its_members_own(self, _):
		prop = Property.objects.create(name='Car', price=1000000, owner=self.owner, household=self.home)
		own_item = BudgetItem.objects.create(name='Gym', user=self.member, default_amount=15000)
		system_item = BudgetItem.objects.create(name='Rent', default_amount=100000)
		budget = Budget.objects.create(name='Dec', household=self.home, created_by=self.owner,
			start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
		allocation = BudgetAllocation.objects.create(budget=budget, item=system_item, amount=50000)
		elsewhere = Household.objects.create(name='Elsewhere', created_by=make_user())
		other = self.store(5000, user=elsewhere.created_by, household=elsewhere)

		preview = currency_change.preview(self.owner, self.home, 'USD')
		currency_change.change(self.owner, self.home, preview.token)

		prop, own_item, system_item, allocation, other = self.amounts(
			prop, own_item, system_item, allocation, other)
		self.assertEqual(prop.price, 500)
		self.assertEqual(own_item.default_amount, Decimal('7.5'))
		self.assertEqual(allocation.amount, 25)
		self.assertEqual((system_item.default_amount, system_item.orig_currency), (100000, self.rwf))
		self.assertEqual(other.amount, 5000)
		self.assertEqual(Household.objects.get(pk=self.home.pk).base_currency, self.usd)
		codes = set(UserSettings.objects.filter(user__in=[self.owner, self.member])
			.values_list('base_currency__code', flat=True))
		self.assertEqual(codes, {'USD'})

	def test_totals_and_the_audit_record(self, _):
		self.store(30000, is_inflow=True)
		self.store(10000)
		preview = currency_change.preview(self.owner, self.home, 'USD')
		before = (preview.totals_before['income'], preview.totals_before['expenses'])
		self.assertEqual(before, (30000, 10000))
		self.assertEqual((preview.totals_after['income'], preview.totals_after['expenses']), (15, 5))
		record = currency_change.change(self.owner, self.home, preview.token)
		self.assertEqual((record.from_currency, record.to_currency), (self.rwf, self.usd))
		self.assertEqual(record.rates, {'RWF': ['0.0005', '2026-12-21']})
		self.assertEqual(record.totals_after['income'], '15.0000')
		self.assertEqual(record.counts['transactions']['current_rate'], 2)

	def test_member_in_another_household_with_another_currency_blocks(self, _):
		other = Household.objects.create(name='Parents', created_by=make_user(), base_currency=self.rwf)
		other.members.add(self.member, through_defaults={'access_level': 3})
		preview = currency_change.preview(self.owner, self.home, 'USD')
		self.assertEqual([h for _, h in preview.blockers], ['Parents'])
		self.assertIsNone(preview.token)
		# A household already in the new currency doesn't block
		other.base_currency = self.usd
		other.save()
		self.assertTrue(currency_change.preview(self.owner, self.home, 'USD').token)

	def test_who_can_change(self, _):
		with self.assertRaisesMessage(CurrencyChangeError, 'creator'):
			currency_change.preview(self.member, self.home, 'USD')
		self.home.created_by = None
		self.home.save()
		self.assertTrue(currency_change.preview(self.owner, self.home, 'USD').token)  # admin member
		with self.assertRaisesMessage(CurrencyChangeError, 'already the base currency'):
			currency_change.preview(self.owner, self.home, 'RWF')

	def test_the_token_is_checked(self, _):
		token = currency_change.preview(self.owner, self.home, 'USD').token
		with self.assertRaisesMessage(CurrencyChangeError, 'Invalid preview'):
			currency_change.change(self.owner, self.home, token + 'x')
		other = Household.objects.create(name='Mine', created_by=self.owner)
		with self.assertRaisesMessage(CurrencyChangeError, 'Invalid preview'):
			currency_change.change(self.owner, other, token)
		with mock.patch.object(signing, 'loads', side_effect=signing.SignatureExpired):
			with self.assertRaisesMessage(CurrencyChangeError, 'expired'):
				currency_change.change(self.owner, self.home, token)

	def test_new_currency_after_the_preview_needs_a_new_preview(self, _):
		self.store(100)
		token = currency_change.preview(self.owner, self.home, 'USD').token
		self.store(10, self.eur, rate=1600)  # EUR wasn't priced in the preview
		with self.assertRaisesMessage(CurrencyChangeError, 'Preview the change again'):
			currency_change.change(self.owner, self.home, token)
		self.assertFalse(BaseCurrencyChange.objects.exists())
		self.assertEqual(Household.objects.get(pk=self.home.pk).base_currency, self.rwf)


PREVIEW = '''
query($currency: String!) {
  baseCurrencyChangePreview(currency: $currency) {
    fromCurrency { code } toCurrency { code } token
    rates { currency rate date }
    counts { kind exact savedRate currentRate total }
    totalsBefore { income expenses assets planned } totalsAfter { expenses }
    blockers { member household }
  }
}'''

CHANGE = '''
mutation($token: String!) {
  changeBaseCurrency(token: $token) {
    message household { baseCurrency { code } }
    change { fromCurrency { code } toCurrency { code } rates { currency rate date } changedBy }
  }
}'''

HISTORY = '''
{ baseCurrencyChanges { toCurrency { code } counts { kind total } totalsAfter { expenses } } }'''


@override_settings(SYSTEM_CURRENCY='RWF')
@mock.patch('apps.households.currency_change.get_rate', side_effect=fake_rate)
class CurrencyChangeApiTests(TestCase):
	def setUp(self):
		self.user = make_user()

	def run_gql(self, query, **variables):
		result = schema.execute(query, variable_values=variables,
			context_value=SimpleNamespace(user=self.user, META={}, COOKIES={}))
		self.assertIsNone(result.errors, result.errors)
		return result.data

	def test_preview_then_change(self, _):
		get_or_create_currency('USD')
		home = Household.objects.create(name='Home', created_by=self.user)
		home.members.add(self.user, through_defaults={'access_level': 1})
		store = Store(user=self.user, household=home, description='Rent', action_date=date(2026, 12, 1))
		store.set_money(10000)
		store.save()

		preview = self.run_gql(PREVIEW, currency='usd')['baseCurrencyChangePreview']
		self.assertEqual((preview['fromCurrency']['code'], preview['toCurrency']['code']), ('RWF', 'USD'))
		self.assertEqual(preview['rates'], [{'currency': 'RWF', 'rate': 0.0005, 'date': '2026-12-21'}])
		self.assertEqual(preview['counts'][0],
			{'kind': 'transactions', 'exact': 0, 'savedRate': 0, 'currentRate': 1, 'total': 1})
		expenses = (preview['totalsBefore']['expenses'], preview['totalsAfter']['expenses'])
		self.assertEqual(expenses, (10000, 5))
		self.assertEqual(preview['blockers'], [])

		data = self.run_gql(CHANGE, token=preview['token'])['changeBaseCurrency']
		self.assertEqual(data['household']['baseCurrency']['code'], 'USD')
		self.assertEqual(data['message'], 'Every amount is now in USD')
		self.assertEqual(data['change']['changedBy'], f'{self.user.first_name} {self.user.last_name}')

		history = self.run_gql(HISTORY)['baseCurrencyChanges']
		self.assertEqual(history[0]['toCurrency']['code'], 'USD')
		self.assertEqual(history[0]['totalsAfter']['expenses'], 5)
