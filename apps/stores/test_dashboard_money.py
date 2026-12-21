"""The dashboard's money fields carry Decimal amounts, which may have decimals."""
from datetime import date

from django.test import override_settings

from apps.budgets.test_api import GraphQLTestCase
from apps.properties.models import Property
from apps.stores.models import Store

DASHBOARD_INFO = '''
{
  totalInflow totalOutflow storeCount
  storeAggregate { inflow outflow percent }
  propertiesDetail { count totalAmount }
  monthlyStore(isInflow: true, time: "2_years") { label value }
  properties { pageData { detailsIns detailsOuts } }
}'''


@override_settings(SYSTEM_CURRENCY='RWF')
class DashboardMoneyTests(GraphQLTestCase):
	def test_amounts_with_decimals(self):
		prop = Property.objects.create(
			name='Car', price=1000.25, owner=self.user, household=self.household)
		for description, amount, is_inflow in (('Salary', 1500.5, True), ('Fuel', 20.25, False)):
			Store.objects.create(user=self.user, household=self.household, amount=amount,
				is_inflow=is_inflow, description=description, action_date=date.today(), property=prop)

		data = self.ok(DASHBOARD_INFO)
		self.assertEqual((data['totalInflow'], data['totalOutflow']), (1500.5, 20.25))
		self.assertEqual(data['storeAggregate']['inflow'], 1500.5)
		self.assertEqual(data['propertiesDetail']['totalAmount'], 1000.25)
		self.assertEqual(sum(month['value'] for month in data['monthlyStore']), 1500.5)
		self.assertEqual(data['properties']['pageData'][0]['detailsIns'], 1500.5)
