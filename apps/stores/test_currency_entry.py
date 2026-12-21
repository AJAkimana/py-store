"""Typing amounts in another currency than the household's (RWF here)."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import override_settings

from apps.budgets.test_api import GraphQLTestCase
from apps.properties.models import PropDetail, Property
from apps.stores.models import Store
from apps.users.currencies import get_or_create_currency
from apps.users.exchange_rates import Rate, RateUnavailable

GET_RATE = 'apps.users.exchange_rates.get_rate'

CREATE_STORE = '''
mutation($amount: Float!, $currency: String, $rate: Float, $householdId: String!,
		$description: String!, $date: Date!) {
  createStore(amount: $amount, currency: $currency, rate: $rate, householdId: $householdId,
		description: $description, actionDate: $date, recordType: "use", isInflow: false) {
    store { id amount origAmount origCurrency { code } entryBase { code } rate entryRate rateDate }
  }
}'''

UPDATE_STORE = '''
mutation($id: String!, $amount: Float!, $currency: String, $householdId: String!) {
  updateStore(id: $id, amount: $amount, currency: $currency, householdId: $householdId,
		description: "Fuel", actionDate: "2026-12-01", recordType: "use", isInflow: false) {
    store { amount origAmount origCurrency { code } rate }
  }
}'''

CREATE_PROPERTY = '''
mutation($price: Float!, $currency: String, $rate: Float) {
  createProperty(name: "Car", description: "Family car", price: $price, currency: $currency,
		rate: $rate) {
    property { id price origAmount origCurrency { code } rate }
  }
}'''

ADD_DETAIL = '''
mutation($propertyId: UUID!, $amount: Float!, $currency: String, $rate: Float) {
  addPropDetail(propertyId: $propertyId, title: "Tyres", isInflow: false, amount: $amount,
		currency: $currency, rate: $rate) {
    newDetail { id amount origAmount origCurrency { code } rate }
  }
}'''

UPDATE_DETAIL = '''
mutation($id: UUID!, $propertyId: UUID!, $amount: Float!) {
  updatePropDetail(propDetailId: $id, propertyId: $propertyId, title: "Tyres", isInflow: false,
		amount: $amount) {
    newDetail { amount origAmount origCurrency { code } rate }
  }
}'''

EXCHANGE_RATE = '''
query($source: String!, $target: String, $on: Date) {
  exchangeRate(source: $source, target: $target, on: $on) { source target rate date }
}'''


@override_settings(SYSTEM_CURRENCY='RWF')
class CurrencyEntryTests(GraphQLTestCase):
	def setUp(self):
		super().setUp()
		get_or_create_currency('USD')
		get_or_create_currency('EUR')

	def create_store(self, amount, description='Fuel', **variables):
		return self.ok(CREATE_STORE, amount=amount, householdId=str(self.household.id),
			description=description, date='2026-12-01', **variables)['createStore']['store']

	def test_without_a_currency_the_amount_is_in_the_base_currency(self):
		store = self.create_store(1500.5)
		self.assertEqual((store['amount'], store['origAmount'], store['rate']), (1500.5, 1500.5, 1))
		self.assertEqual((store['origCurrency']['code'], store['entryBase']['code']), ('RWF', 'RWF'))
		self.assertIsNone(store['rateDate'])

	def test_the_rate_the_user_confirmed_is_used(self):
		with mock.patch(GET_RATE) as get_rate:
			store = self.create_store(20, currency='usd', rate=1450.5)
		get_rate.assert_not_called()
		self.assertEqual(store['amount'], 29010)  # RWF has no decimals
		self.assertEqual((store['origAmount'], store['origCurrency']['code']), (20, 'USD'))
		rates = (store['rate'], store['entryRate'], store['entryBase']['code'])
		self.assertEqual(rates, (1450.5, 1450.5, 'RWF'))
		self.assertEqual(store['rateDate'], '2026-12-01')

	def test_the_rate_of_the_action_date_is_looked_up(self):
		found = Rate('USD', 'RWF', Decimal('1449.876'), date(2026, 12, 1))
		with mock.patch(GET_RATE, return_value=found) as get_rate:
			store = self.create_store(10, currency='USD')
		get_rate.assert_called_once_with('USD', 'RWF', date(2026, 12, 1))
		self.assertEqual((store['amount'], store['rate']), (14499, 1449.876))

	def test_no_rate_asks_the_user_for_one(self):
		with mock.patch(GET_RATE, side_effect=RateUnavailable('down')):
			message = self.error(CREATE_STORE, amount=10, currency='USD',
				householdId=str(self.household.id), description='Fuel', date='2026-12-01')
		self.assertIn('Enter the rate yourself', message)
		self.assertFalse(Store.objects.exists())

	def test_invalid_currency_and_rate(self):
		variables = {'amount': 10, 'householdId': str(self.household.id), 'description': 'Fuel',
			'date': '2026-12-01'}
		self.assertIn('Unknown currency', self.error(CREATE_STORE, currency='XYZ', **variables))
		self.assertIn('more than 0', self.error(CREATE_STORE, currency='USD', rate=-1, **variables))

	def test_editing_without_a_currency_moves_the_record_to_the_base_currency(self):
		store = self.create_store(20, currency='USD', rate=1450)
		updated = self.ok(UPDATE_STORE, id=store['id'], amount=30000,
			householdId=str(self.household.id))['updateStore']['store']
		self.assertEqual((updated['amount'], updated['origAmount'], updated['rate']), (30000, 30000, 1))
		self.assertEqual(updated['origCurrency']['code'], 'RWF')

	def test_assets_and_their_details(self):
		prop = self.ok(
			CREATE_PROPERTY, price=5000, currency='EUR', rate=1600)['createProperty']['property']
		price = (prop['price'], prop['origAmount'], prop['origCurrency']['code'])
		self.assertEqual(price, (8000000, 5000, 'EUR'))
		self.assertEqual(Property.objects.get().entry_rate, 1600)

		detail = self.ok(ADD_DETAIL, propertyId=prop['id'], amount=12.5, currency='USD',
			rate=1450)['addPropDetail']['newDetail']
		self.assertEqual((detail['amount'], detail['origAmount'], detail['rate']), (18125, 12.5, 1450))

		updated = self.ok(UPDATE_DETAIL, id=detail['id'], propertyId=prop['id'],
			amount=20000)['updatePropDetail']['newDetail']
		self.assertEqual((updated['amount'], updated['origCurrency']['code']), (20000, 'RWF'))
		self.assertEqual(PropDetail.objects.count(), 1)

	def test_exchange_rate_defaults_to_the_users_base_currency(self):
		found = Rate('USD', 'RWF', Decimal('1450.25'), date(2026, 12, 20))
		with mock.patch('apps.users.schema.queries.get_rate', return_value=found) as get_rate:
			rate = self.ok(EXCHANGE_RATE, source='usd')['exchangeRate']
		get_rate.assert_called_once_with('USD', 'RWF', None)
		self.assertEqual(rate, {'source': 'USD', 'target': 'RWF', 'rate': 1450.25, 'date': '2026-12-20'})
		self.assertIn('Unknown currency', self.error(EXCHANGE_RATE, source='abc'))
