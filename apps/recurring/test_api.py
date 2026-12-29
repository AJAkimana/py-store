from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from apps.budgets.models import BudgetItem
from apps.budgets.test_api import GraphQLTestCase
from apps.budgets.tests import make_user
from apps.recurring.models import OccurrenceStatus, RecurringOccurrence, RecurringTransaction
from apps.recurring.posting import post_due_rules
from apps.stores.models import Store
from apps.users.currencies import get_or_create_currency
from apps.users.exchange_rates import Rate

GET_RATE = 'apps.users.exchange_rates.get_rate'
RULE_FIELDS = '''id description kind amount nextAmount monthlyBaseAmount currency { code }
	frequency interval anchorDay anchorMonth startDate endDate nextDue status requiresConfirmation
	upcoming(count: 3) { number dueDate payment principal interest balance }
	loan { principal annualRate installments method balance paidInstallments schedule { number payment } }'''

CREATE = f'''
mutation($input: RecurringTransactionInput!) {{
  createRecurringTransaction(input: $input) {{ rule {{ {RULE_FIELDS} }} }}
}}'''
UPDATE = f'''
mutation($id: ID!, $input: RecurringTransactionInput!) {{
  updateRecurringTransaction(id: $id, input: $input) {{ rule {{ {RULE_FIELDS} }} }}
}}'''
PAUSE = 'mutation($id: ID!) { pauseRecurringTransaction(id: $id) { rule { status nextDue } } }'
RESUME = 'mutation($id: ID!) { resumeRecurringTransaction(id: $id) { rule { status nextDue } } }'
DELETE = '''mutation($id: ID!, $all: Boolean) {
  deleteRecurringTransaction(id: $id, deleteTransactions: $all) { deletedTransactions } }'''
RULES = f'query($status: String) {{ recurringTransactions(status: $status) {{ {RULE_FIELDS} }} }}'
OCCURRENCES = '''query($statuses: [String!]) {
  recurringOccurrences(statuses: $statuses) { id dueDate status plannedAmount amount
    store { id amount recurringId } rule { description } } }'''
CONFIRM = '''mutation($id: ID!, $amount: Float, $date: Date, $description: String) {
  confirmRecurringOccurrence(id: $id, amount: $amount, actionDate: $date, description: $description) {
    occurrence { status amount store { amount actionDate description recurringId } } } }'''
SKIP = 'mutation($id: ID!) { skipRecurringOccurrence(id: $id) { occurrence { status } } }'
PREVIEW = '''query($start: Date!, $amount: Float, $loan: LoanInput, $frequency: String, $count: Int) {
  recurringSchedulePreview(startDate: $start, amount: $amount, loan: $loan, frequency: $frequency,
    count: $count) { number dueDate payment principal interest balance charge } }'''


def fake_rate(source, target, on=None):
	return Rate(source, target, Decimal('1300'), on or timezone.localdate())


class RecurringApiTests(GraphQLTestCase):
	def setUp(self):
		super().setUp()
		self.today = timezone.localdate()
		self.rwf = get_or_create_currency('RWF')
		self.usd = get_or_create_currency('USD')
		self.household.base_currency = self.rwf
		self.household.save()

	def rule_input(self, **fields):
		values = {'description': 'Netflix', 'householdId': str(self.household.id), 'amount': 15.99,
			'currency': 'USD', 'startDate': self.today.isoformat(), 'kind': 'subscription'}
		values.update(fields)
		return values

	def create(self, **fields):
		with mock.patch(GET_RATE, side_effect=fake_rate):
			return self.ok(CREATE, input=self.rule_input(**fields))['createRecurringTransaction']['rule']

	def test_create_starts_today_with_upcoming_dates_and_a_monthly_cost(self):
		rule = self.create()
		self.assertEqual((rule['status'], rule['nextDue']), ('active', self.today.isoformat()))
		self.assertEqual((rule['currency']['code'], rule['amount'], rule['nextAmount']), ('USD', 15.99, 15.99))
		self.assertAlmostEqual(rule['monthlyBaseAmount'], 15.99 * 1300)
		self.assertEqual([p['number'] for p in rule['upcoming']], [1, 2, 3])
		self.assertEqual(rule['anchorDay'], self.today.day)

	def test_a_past_start_does_not_post_past_dates(self):
		start = self.today - timedelta(days=95)
		rule = self.create(startDate=start.isoformat(), anchorDay=start.day)
		self.assertGreaterEqual(rule['nextDue'], self.today.isoformat())
		post_due_rules(self.today)
		self.assertFalse(Store.objects.filter(action_date__lt=self.today).exists())

	def test_yearly_defaults_its_month_and_counts_a_twelfth_a_month(self):
		rule = self.create(frequency='yearly', amount=120, currency='RWF')
		self.assertEqual(rule['anchorMonth'], self.today.month)
		self.assertEqual(rule['monthlyBaseAmount'], 10)

	def test_a_loan_gets_its_amount_and_schedule_from_its_terms(self):
		loan = {'principal': 300000, 'annualRate': 12, 'installments': 3, 'method': 'annuity'}
		rule = self.create(currency='RWF', amount=None, kind=None, loan=loan)
		self.assertEqual(rule['kind'], 'loan')
		self.assertEqual(rule['loan']['balance'], 300000)
		self.assertEqual([p['number'] for p in rule['loan']['schedule']], [1, 2, 3])
		self.assertEqual(rule['amount'], rule['loan']['schedule'][0]['payment'])
		self.assertEqual(rule['upcoming'][0]['interest'], 3000)
		self.assertEqual(rule['upcoming'][-1]['balance'], 0)
		self.assertEqual(rule['endDate'], None)

	def test_invalid_input_is_refused(self):
		item = BudgetItem.objects.create(name='Streaming', user=self.user)
		cases = [
			({'endDate': (self.today - timedelta(days=1)).isoformat()}, "can't be before"),
			({'currency': 'XYZ'}, 'Unknown currency'),
			({'amount': 0}, 'more than 0'),
			({'kind': 'loan'}, 'loan details'),
			({'frequency': 'weekly'}, 'Invalid frequency'),
			({'isInflow': True, 'itemId': str(item.id)}, "income can't be linked"),
			({'loan': {'principal': 100, 'installments': 0}}, 'at least 1 instalment'),
		]
		for fields, message in cases:
			with self.subTest(fields=fields):
				self.assertIn(message, self.error(CREATE, input=self.rule_input(**fields)))
		self.assertFalse(RecurringTransaction.objects.exists())

	def test_other_users_cannot_see_or_change_a_rule(self):
		rule = self.create()
		other = make_user()
		self.assertEqual(self.ok(RULES, user=other)['recurringTransactions'], [])
		self.assertIn('not found', self.error(PAUSE, user=other, id=rule['id']))

	def test_update_applies_to_what_comes_next(self):
		rule = self.create(currency='RWF', amount=5000)
		updated = self.ok(UPDATE, id=rule['id'], input=self.rule_input(currency='RWF', amount=6000))
		updated = updated['updateRecurringTransaction']['rule']
		self.assertEqual((updated['amount'], updated['nextDue']), (6000, rule['nextDue']))

	def test_pause_and_resume_from_today(self):
		rule = self.create(currency='RWF', amount=5000)
		self.assertEqual(self.ok(PAUSE, id=rule['id'])['pauseRecurringTransaction']['rule']['status'], 'paused')
		self.assertEqual(post_due_rules(self.today).posted, 0)
		resumed = self.ok(RESUME, id=rule['id'])['resumeRecurringTransaction']['rule']
		self.assertEqual((resumed['status'], resumed['nextDue']), ('active', self.today.isoformat()))

	def test_delete_keeps_or_deletes_the_posted_transactions(self):
		first = self.create(currency='RWF', amount=5000)
		second = self.create(description='Gym', currency='RWF', amount=3000)
		post_due_rules(self.today)
		self.assertEqual(Store.objects.count(), 2)
		self.assertEqual(self.ok(DELETE, id=first['id'])['deleteRecurringTransaction']['deletedTransactions'], 0)
		self.assertEqual(self.ok(DELETE, id=second['id'], all=True)['deleteRecurringTransaction']['deletedTransactions'], 1)
		self.assertEqual(list(Store.objects.values_list('description', flat=True)), ['Netflix'])
		self.assertEqual(self.ok(RULES)['recurringTransactions'], [])

	def test_confirming_and_skipping_due_dates(self):
		self.create(currency='RWF', amount=20000, requiresConfirmation=True)
		self.create(description='Water', currency='RWF', amount=8000, requiresConfirmation=True)
		post_due_rules(self.today)
		waiting = {o['rule']['description']: o for o in self.ok(OCCURRENCES)['recurringOccurrences']}
		netflix, water = waiting['Netflix'], waiting['Water']
		self.assertEqual((netflix['status'], netflix['plannedAmount'], netflix['store']), ('pending', 20000, None))
		self.assertEqual(water['plannedAmount'], 8000)

		confirmed = self.ok(CONFIRM, id=netflix['id'], amount=23400)['confirmRecurringOccurrence']['occurrence']
		self.assertEqual((confirmed['status'], confirmed['store']['amount']), ('posted', 23400))
		self.assertIsNotNone(confirmed['store']['recurringId'])
		self.assertIn('already posted', self.error(CONFIRM, id=netflix['id']))

		self.assertEqual(self.ok(SKIP, id=water['id'])['skipRecurringOccurrence']['occurrence']['status'], 'skipped')
		self.assertEqual(self.ok(OCCURRENCES)['recurringOccurrences'], [])
		posted = self.ok(OCCURRENCES, statuses=['posted'])['recurringOccurrences']
		self.assertEqual(len(posted), 1)
		self.assertIn('not found', self.error(SKIP, user=make_user(), id=water['id']))

	def test_confirming_with_another_title_keeps_the_rules(self):
		rule = self.create(currency='RWF', amount=20000, requiresConfirmation=True)
		post_due_rules(self.today)
		[waiting] = self.ok(OCCURRENCES)['recurringOccurrences']
		self.assertIn("can't be empty", self.error(CONFIRM, id=waiting['id'], description='  '))
		confirmed = self.ok(CONFIRM, id=waiting['id'], description=' Netflix (family plan) ')
		store = confirmed['confirmRecurringOccurrence']['occurrence']['store']
		self.assertEqual(store['description'], 'Netflix (family plan)')
		self.assertEqual(RecurringTransaction.objects.get(id=rule['id']).description, 'Netflix')

	def test_retrying_a_failed_date(self):
		rule = self.create()
		occurrence = RecurringOccurrence.objects.create(
			rule_id=rule['id'], due_date=self.today, status=OccurrenceStatus.FAILED, error='No rate')
		with mock.patch(GET_RATE, side_effect=fake_rate):
			confirmed = self.ok(CONFIRM, id=str(occurrence.id))['confirmRecurringOccurrence']['occurrence']
		self.assertEqual(confirmed['store']['amount'], 20787)

	def test_schedule_preview(self):
		preview = self.ok(PREVIEW, start='2027-01-31', amount=10, count=3)['recurringSchedulePreview']
		self.assertEqual([p['dueDate'] for p in preview], ['2027-01-31', '2027-02-28', '2027-03-31'])
		loan = {'principal': 1200, 'annualRate': 12, 'installments': 12, 'method': 'equal_principal'}
		preview = self.ok(PREVIEW, start='2027-01-31', loan=loan)['recurringSchedulePreview']
		self.assertEqual(len(preview), 12)
		self.assertEqual((preview[0]['payment'], preview[-1]['balance']), (112, 0))
		self.assertIn('Enter an amount', self.error(PREVIEW, start='2027-01-31'))

	def test_daily_interest_loan_preview(self):
		loan = {
			'principal': 9600000, 'annualRate': 17, 'installments': 36, 'method': 'daily_annuity',
			'disbursedOn': '2026-05-13', 'feeRate': 1, 'feeTax': 18, 'levelPayment': 339520,
		}
		preview = self.ok(PREVIEW, start='2026-05-25', loan=loan)['recurringSchedulePreview']
		self.assertEqual(len(preview), 36)
		self.assertEqual((preview[1]['balance'], preview[1]['interest'], preview[1]['charge']), (9109096, 134481, 9159))
		self.assertEqual(preview[-1]['balance'], 0)
		late = dict(loan, disbursedOn='2026-06-01')
		self.assertIn('on or before the first payment', self.error(PREVIEW, start='2026-05-25', loan=late))


BACKFILL_PREVIEW = '''query($ruleId: ID!, $rows: [BackfillRowInput!]) {
  recurringBackfillPreview(ruleId: $ruleId, rows: $rows) {
    token count total baseTotal currency { code } rows { dueDate status include amount baseAmount } } }'''
FILL_PAST = '''mutation($ruleId: ID!, $token: String!, $rows: [BackfillRowInput!]) {
  fillRecurringPast(ruleId: $ruleId, token: $token, rows: $rows) {
    message queued skipped inBackground rule { pastDue { count } } } }'''
DECLINE_PAST = '''mutation($ruleId: ID!) {
  declineRecurringPast(ruleId: $ruleId) { message rule { pastDue { count } } } }'''
PAST_DUE = 'query($id: ID!) { recurringTransaction(id: $id) { pastDue { count first last } queuedCount } }'
LOAN_TOTALS = 'query($id: ID!) { recurringTransaction(id: $id) { loan { totalRepayment totalInterest principal } } }'


class BackfillApiTests(GraphQLTestCase):
	def setUp(self):
		super().setUp()
		self.today = timezone.localdate()
		self.household.base_currency = get_or_create_currency('RWF')
		self.household.save()
		start = (self.today.replace(day=1) - timedelta(days=60)).replace(day=1)
		rule_input = {'description': 'Rent', 'householdId': str(self.household.id), 'amount': 100000,
			'currency': 'RWF', 'startDate': start.isoformat(), 'anchorDay': 1}
		self.rule_id = self.ok(CREATE, input=rule_input)['createRecurringTransaction']['rule']['id']

	def past_count(self):
		return self.ok(PAST_DUE, id=self.rule_id)['recurringTransaction']['pastDue']

	def test_preview_then_fill_once_with_a_date_unticked(self):
		past = self.past_count()
		self.assertGreaterEqual(past['count'], 2)
		preview = self.ok(BACKFILL_PREVIEW, ruleId=self.rule_id)['recurringBackfillPreview']
		self.assertEqual(preview['count'], past['count'])
		self.assertEqual(preview['total'], 100000 * past['count'])
		rows = [{'dueDate': past['first'], 'include': False}]
		preview = self.ok(BACKFILL_PREVIEW, ruleId=self.rule_id, rows=rows)['recurringBackfillPreview']
		self.assertEqual(preview['count'], past['count'] - 1)

		filled = self.ok(FILL_PAST, ruleId=self.rule_id, token=preview['token'], rows=rows)['fillRecurringPast']
		self.assertEqual((filled['queued'], filled['skipped'], filled['inBackground']), (past['count'] - 1, 1, False))
		self.assertEqual(filled['rule']['pastDue']['count'], 0)
		self.assertEqual(Store.objects.count(), past['count'] - 1)
		self.assertIn('no past due dates', self.error(FILL_PAST, ruleId=self.rule_id, token=preview['token']))

	def test_decline(self):
		count = self.past_count()['count']
		declined = self.ok(DECLINE_PAST, ruleId=self.rule_id)['declineRecurringPast']
		self.assertEqual(declined['message'], f'{count} past due dates marked skipped')
		self.assertEqual(declined['rule']['pastDue']['count'], 0)
		self.assertIn('no past due dates', self.error(DECLINE_PAST, ruleId=self.rule_id))

	def test_other_users_cannot_preview(self):
		self.assertIn('not found', self.error(BACKFILL_PREVIEW, user=make_user(), ruleId=self.rule_id))

	def test_loan_totals(self):
		loan = {'principal': 300000, 'annualRate': 12, 'installments': 3, 'method': 'annuity'}
		rule_input = {'description': 'Loan', 'householdId': str(self.household.id), 'currency': 'RWF',
			'startDate': self.today.isoformat(), 'loan': loan}
		rule_id = self.ok(CREATE, input=rule_input)['createRecurringTransaction']['rule']['id']
		totals = self.ok(LOAN_TOTALS, id=rule_id)['recurringTransaction']['loan']
		self.assertEqual(totals['totalRepayment'] - totals['totalInterest'], 300000)
		self.assertGreater(totals['totalInterest'], 0)
