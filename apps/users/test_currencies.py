from datetime import date
from decimal import Decimal
from itertools import count

from django.test import TestCase, override_settings

from apps.budgets.models import Budget, BudgetAllocation, BudgetItem
from apps.households.models import Household
from apps.properties.models import PropDetail, Property
from apps.stores.models import Store
from apps.users.currencies import (
	base_currency_for, get_or_create_currency, sync_member_settings, user_base_currency,
)
from apps.users.models import User, UserSettings

_seq = count()


def make_user():
	n = next(_seq)
	return User.objects.create(
		first_name='Test', last_name=f'User{n}', middle_name='', user_name=f'cur{n}',
		phone=f'0790000{n:03d}', email=f'cur{n}@example.com')


def make_household(user, currency=None):
	household = Household.objects.create(name=f'Home {next(_seq)}', created_by=user,
		base_currency=currency)
	household.members.add(user, through_defaults={'access_level': 1})
	return household


@override_settings(SYSTEM_CURRENCY='RWF')
class BaseCurrencyTests(TestCase):
	def setUp(self):
		self.rwf = get_or_create_currency('RWF')
		self.usd = get_or_create_currency('usd')
		self.user = make_user()

	def test_known_currencies_are_created_with_their_details(self):
		rwf = (self.rwf.name, self.rwf.symbol, self.rwf.minor_unit)
		self.assertEqual(rwf, ('Rwandan Franc', 'FRw', 0))
		self.assertEqual(get_or_create_currency('NGN').symbol, '₦')
		self.assertEqual(get_or_create_currency('XYZ').minor_unit, 2)

	def test_new_household_starts_in_its_creators_currency(self):
		self.assertEqual(make_household(self.user).base_currency, self.rwf)
		UserSettings.objects.create(user=self.user, base_currency=self.usd)
		self.assertEqual(make_household(self.user).base_currency, self.usd)

	def test_members_settings_get_a_copy(self):
		other = make_user()
		household = make_household(self.user, self.usd)
		household.members.add(other, through_defaults={'access_level': 3})
		sync_member_settings(household)
		codes = set(UserSettings.objects.values_list('base_currency__code', flat=True))
		self.assertEqual(codes, {'USD'})

	def test_user_currency_falls_back_to_home_household_then_system(self):
		self.assertEqual(user_base_currency(self.user.id), self.rwf)
		make_household(self.user, self.usd)
		self.assertEqual(user_base_currency(self.user.id), self.usd)

	def test_household_wins_over_user(self):
		UserSettings.objects.create(user=self.user, base_currency=self.rwf)
		household = make_household(self.user, self.usd)
		self.assertEqual(base_currency_for(user_id=self.user.id, household_id=household.id), self.usd)
		self.assertEqual(base_currency_for(user_id=self.user.id), self.rwf)
		self.assertEqual(base_currency_for(), self.rwf)


@override_settings(SYSTEM_CURRENCY='RWF')
class MoneyMixinTests(TestCase):
	def setUp(self):
		self.rwf = get_or_create_currency('RWF')
		self.usd = get_or_create_currency('USD')
		self.user = make_user()
		self.household = make_household(self.user, self.usd)

	def make_store(self, amount):
		return Store.objects.create(user=self.user, household=self.household, amount=amount,
			description=f'tx {next(_seq)}', action_date=date(2026, 12, 1))

	def assert_at_rate_1(self, record, amount, currency):
		record.refresh_from_db()
		self.assertEqual(record.orig_amount, Decimal(amount))
		self.assertEqual((record.orig_currency, record.entry_base), (currency, currency))
		self.assertEqual((record.rate, record.entry_rate, record.rate_date), (1, 1, None))

	def test_record_without_currency_is_in_the_household_currency(self):
		self.assert_at_rate_1(self.make_store(1500.5), '1500.5', self.usd)

	def test_original_amount_follows_the_amount_at_rate_1(self):
		store = self.make_store(10)
		store.amount = 25
		store.save()
		self.assert_at_rate_1(store, '25', self.usd)
		store.amount = 30
		store.save(update_fields=['amount'])
		self.assert_at_rate_1(store, '30', self.usd)

	def test_converted_record_keeps_its_original_amount(self):
		store = self.make_store(29000)
		store.orig_amount, store.orig_currency, store.rate = Decimal('20'), self.rwf, Decimal('1450')
		store.save()
		store.amount = 30000
		store.save()
		store.refresh_from_db()
		self.assertEqual((store.orig_amount, store.orig_currency), (Decimal('20'), self.rwf))

	def test_property_and_its_details(self):
		prop = Property.objects.create(name='Car', price=5000, owner=self.user, household=self.household)
		self.assert_at_rate_1(prop, '5000', self.usd)
		detail = PropDetail.objects.create(title='Fuel', amount=40, property=prop)
		self.assert_at_rate_1(detail, '40', self.usd)

	def test_budget_money(self):
		system_item = BudgetItem.objects.create(name='Rent', default_amount=100)
		self.assert_at_rate_1(system_item, '100', self.rwf)
		own_item = BudgetItem.objects.create(name='Gym', user=self.user, default_amount=15)
		self.assert_at_rate_1(own_item, '15', self.usd)  # the user's copy: their home household's
		budget = Budget.objects.create(name='Dec', household=self.household, created_by=self.user,
			start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
		allocation = BudgetAllocation.objects.create(budget=budget, item=system_item, amount=80)
		self.assert_at_rate_1(allocation, '80', self.usd)
