"""System items' default amounts are kept in one currency and shown in each viewer's."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import override_settings

from apps.budgets.models import BudgetItem
from apps.budgets.test_api import GraphQLTestCase
from apps.budgets.tests import make_user
from apps.household_members.models import HouseholdMember
from apps.households.models import Household
from apps.users.currencies import get_or_create_currency
from apps.users.exchange_rates import Rate, RateUnavailable

RATES = {('RWF', 'USD'): '0.0005', ('USD', 'RWF'): '1450'}


def fake_rate(source, target, on=None):
	return Rate(source, target, Decimal(RATES[(source, target)]), on or date(2026, 12, 21))


ITEMS = '{ budgetItems(includeDisabled: true) { name isSystem defaultAmount } }'

CREATE_SYSTEM_ITEM = '''
mutation($amount: Float) {
  createBudgetItem(name: "Water", isSystem: true, defaultAmount: $amount) {
    item { defaultAmount }
  }
}'''


@override_settings(SYSTEM_CURRENCY='RWF')
class DefaultAmountCurrencyTests(GraphQLTestCase):
	def setUp(self):
		super().setUp()  # self.user in an RWF household
		self.usd = get_or_create_currency('USD')
		self.usd_user = make_user(is_superuser=True)
		usd_home = Household.objects.create(name='Abroad', base_currency=self.usd)
		HouseholdMember.objects.create(user=self.usd_user, household=usd_home, access_level=1)
		BudgetItem.objects.create(name='Rent', default_amount=50000)
		BudgetItem.objects.create(name='Gym', user=self.usd_user, default_amount=15)

	def amounts(self, user):
		return {i['name']: i['defaultAmount'] for i in self.ok(ITEMS, user=user)['budgetItems']}

	def test_system_amounts_are_shown_in_the_viewers_currency(self):
		self.assertEqual(self.amounts(self.user)['Rent'], 50000)
		with mock.patch('apps.budgets.services.get_rate', side_effect=fake_rate) as get_rate:
			amounts = self.amounts(self.usd_user)
		self.assertEqual(amounts, {'Rent': 25, 'Gym': 15})  # own items aren't converted
		get_rate.assert_called_once_with('RWF', 'USD')

	def test_no_rate_means_nothing_to_pre_fill(self):
		with mock.patch('apps.budgets.services.get_rate', side_effect=RateUnavailable):
			self.assertIsNone(self.amounts(self.usd_user)['Rent'])

	def test_admin_types_a_system_amount_in_their_own_currency(self):
		with mock.patch('apps.users.exchange_rates.get_rate', side_effect=fake_rate):
			created = self.ok(CREATE_SYSTEM_ITEM, user=self.usd_user, amount=30)
		self.assertEqual(created['createBudgetItem']['item']['defaultAmount'], 30)  # as typed
		water = BudgetItem.objects.get(name='Water')
		self.assertEqual((water.default_amount, water.orig_amount), (43500, 30))
		self.assertEqual((water.orig_currency, water.entry_base.code), (self.usd, 'RWF'))
		self.assertEqual(self.amounts(self.user)['Water'], 43500)
