from datetime import date
from unittest import mock

from django.core import mail
from django.test import TestCase

from apps.budgets.alerts import check_budget_alerts
from apps.budgets.test_api import CREATE_STORE, GraphQLTestCase
from apps.budgets.models import BudgetAlert, BudgetAlertLevel, BudgetStatus
from apps.budgets.tests import item_by_name, make_budget, make_store, make_user
from apps.users.models import UserSettings

START, END = date(2026, 11, 1), date(2026, 11, 30)
ON = date(2026, 11, 15)


def send_now(send, *args, description=''):
	"""send_after_commit, but synchronous so tests can read mail.outbox."""
	send(*args)


@mock.patch('apps.budgets.alerts.send_after_commit', side_effect=send_now)
class BudgetAlertTests(TestCase):
	def setUp(self):
		self.user = make_user()
		self.budget = make_budget(
			self.user, START, END, status=BudgetStatus.ACTIVE, food=1000, rent=5000)
		self.food = item_by_name(self.user, 'food')
		self.rent = item_by_name(self.user, 'rent')

	def spend(self, amount, item=None):
		make_store(self.user, amount, ON, item=item or self.food, budget=self.budget)
		check_budget_alerts(self.budget.id)

	def levels(self, item=None):
		return set(BudgetAlert.objects.filter(budget=self.budget, item=item).values_list('level', flat=True))

	def test_no_alert_below_threshold(self, _):
		self.spend(700)  # 70% of food, below the default 80%
		self.assertEqual(len(mail.outbox), 0)

	def test_item_reaching_threshold_alerts_once(self, _):
		self.spend(850)
		self.assertEqual(len(mail.outbox), 1)
		self.assertIn('Food has used 85% of its budget', mail.outbox[0].subject)
		self.assertEqual(mail.outbox[0].to, [self.user.email])
		self.assertEqual(self.levels(self.food), {BudgetAlertLevel.THRESHOLD})
		self.spend(50)  # still between 80% and 100%: nothing new
		self.assertEqual(len(mail.outbox), 1)

	def test_going_over_sends_a_second_alert(self, _):
		self.spend(850)
		self.spend(300)
		self.assertEqual(len(mail.outbox), 2)
		self.assertIn('Food is over budget', mail.outbox[1].subject)
		self.assertEqual(self.levels(self.food), {BudgetAlertLevel.THRESHOLD, BudgetAlertLevel.EXCEEDED})

	def test_whole_budget_alert(self, _):
		self.spend(4900, item=self.rent)  # rent 98%, total 4900/6000 = 82%
		self.assertEqual(len(mail.outbox), 1)
		self.assertIn(f'{self.budget.name} has used 82% of its budget', mail.outbox[0].subject)
		self.assertIn('Rent', mail.outbox[0].alternatives[0][0])
		self.assertEqual(self.levels(), {BudgetAlertLevel.THRESHOLD})

	def test_custom_threshold(self, _):
		UserSettings.objects.create(user=self.user, budget_alert_threshold=50)
		self.spend(600)
		self.assertEqual(len(mail.outbox), 1)

	def test_budget_alerts_turned_off(self, _):
		UserSettings.objects.create(user=self.user, budget_alerts_enabled=False)
		self.spend(2000)
		self.assertEqual(len(mail.outbox), 0)
		self.assertFalse(BudgetAlert.objects.exists())

	def test_email_notifications_turned_off(self, _):
		UserSettings.objects.create(user=self.user, email_notifications=False)
		self.spend(2000)
		self.assertEqual(len(mail.outbox), 0)

	def test_alerts_fire_after_turning_back_on(self, _):
		settings = UserSettings.objects.create(user=self.user, budget_alerts_enabled=False)
		self.spend(900)
		settings.budget_alerts_enabled = True
		settings.save()
		self.spend(10)
		self.assertEqual(len(mail.outbox), 1)

	def test_dropping_below_rearms_the_alert(self, _):
		self.spend(900)
		self.budget.allocations.filter(item=self.food).update(amount=2000)  # now 45%
		check_budget_alerts(self.budget)
		self.assertEqual(self.levels(self.food), set())
		self.spend(800)  # 85% of 2000
		self.assertEqual(len(mail.outbox), 2)

	def test_inactive_budget_sends_nothing(self, _):
		self.budget.status = BudgetStatus.CLOSED
		self.budget.save()
		self.spend(2000)
		self.assertEqual(len(mail.outbox), 0)

	def test_user_content_is_escaped(self, _):
		self.food.name = '<b>Food</b>'
		self.food.save()
		self.spend(900)
		html = mail.outbox[0].alternatives[0][0]
		self.assertNotIn('<b>Food</b>', html)
		self.assertIn('&lt;b&gt;Food&lt;/b&gt;', html)


UPDATE_STORE = '''
mutation($id: String!, $amount: Float!, $date: Date!, $desc: String!, $household: String!,
         $itemId: String, $budgetId: String) {
  updateStore(id: $id, amount: $amount, actionDate: $date, description: $desc, householdId: $household,
              recordType: "use", isInflow: false, itemId: $itemId, budgetId: $budgetId) {
    store { id }
  }
}'''


@mock.patch('apps.budgets.alerts.send_after_commit', side_effect=send_now)
class BudgetAlertApiTests(GraphQLTestCase):
	def test_saving_expenses_through_the_api_sends_alerts(self, _):
		budget = make_budget(self.user, START, END, status=BudgetStatus.ACTIVE, food=1000)
		food = item_by_name(self.user, 'food')
		ids = dict(household=str(self.household.id), itemId=str(food.id), budgetId=str(budget.id))
		store_id = self.ok(CREATE_STORE, amount=500, date='2026-11-10', desc='Market', **ids)[
			'createStore']['store']['id']
		self.assertEqual(len(mail.outbox), 0)
		self.ok(UPDATE_STORE, id=store_id, amount=900, date='2026-11-10', desc='Market', **ids)
		self.assertEqual(len(mail.outbox), 1)
		self.assertIn(f'{budget.name} has used 90% of its budget', mail.outbox[0].subject)
		# Unlinking the expense re-arms the alert
		self.ok(UPDATE_STORE, id=store_id, amount=900, date='2026-11-10', desc='Market',
			household=str(self.household.id))
		self.assertFalse(BudgetAlert.objects.filter(budget=budget).exists())
