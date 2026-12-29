from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import TestCase

from apps.budgets.models import Budget, BudgetAllocation, BudgetItem, BudgetStatus
from apps.manage_system.jobs import run_job
from apps.recurring.models import (
	LoanMethod, LoanTerms, OccurrenceStatus, RecurringOccurrence, RecurringStatus,
	RecurringTransaction)
from apps.recurring.posting import (
	MISSED, PostingError, PostingSummary, loan_balance, loan_payments, post_due_rules, post_occurrence,
	skip_occurrence)
from apps.recurring.test_models import make_user
from apps.stores.models import Store
from apps.users.currencies import get_or_create_currency
from apps.users.exchange_rates import Rate, RateUnavailable
from apps.users.test_currencies import make_household

GET_RATE = 'apps.users.exchange_rates.get_rate'


def fake_rate(source, target, on=None):
	return Rate(source, target, Decimal('1300'), on)


class PostingTestCase(TestCase):
	def setUp(self):
		self.user = make_user()
		self.rwf = get_or_create_currency('RWF')
		self.usd = get_or_create_currency('USD')
		self.household = make_household(self.user, self.rwf)

	def rule(self, **fields):
		values = {'user': self.user, 'household': self.household, 'description': 'Netflix',
			'amount': Decimal('15.99'), 'currency': self.usd, 'start_date': date(2026, 11, 30)}
		values.update(fields)
		return RecurringTransaction.objects.create(**values)

	def post(self, today, rate=fake_rate):
		with mock.patch(GET_RATE, side_effect=rate) as get_rate:
			summary = post_due_rules(today)
		return summary, get_rate


class PostDueRulesTests(PostingTestCase):
	def test_posts_each_due_date_at_its_own_rate_and_moves_on(self):
		rule = self.rule()
		summary, get_rate = self.post(date(2027, 1, 5))

		self.assertEqual((summary.posted, summary.failed), (2, 0))
		days = [call.args[2] for call in get_rate.call_args_list]
		self.assertEqual(days, [date(2026, 11, 30), date(2026, 12, 30)])
		store = Store.objects.get(action_date=date(2026, 12, 30))
		self.assertEqual((store.orig_amount, store.orig_currency, store.amount),
			(Decimal('15.99'), self.usd, Decimal(20787)))
		self.assertEqual((store.household, store.description, store.occurrence.rule), (self.household, 'Netflix', rule))
		rule.refresh_from_db()
		self.assertEqual((rule.next_due, rule.status), (date(2027, 1, 30), RecurringStatus.ACTIVE))

	def test_running_again_posts_nothing_new(self):
		self.rule()
		self.post(date(2027, 1, 5))
		summary, _ = self.post(date(2027, 1, 5))
		self.assertEqual(summary.posted, 0)
		self.assertEqual(Store.objects.count(), 2)

	def test_base_currency_needs_no_rate(self):
		self.rule(amount=Decimal(5000), currency=self.rwf)
		_, get_rate = self.post(date(2026, 12, 1))
		get_rate.assert_not_called()
		self.assertEqual(Store.objects.get().amount, Decimal(5000))

	def test_rules_requiring_confirmation_wait(self):
		rule = self.rule(requires_confirmation=True)
		summary, _ = self.post(date(2027, 1, 5))
		self.assertEqual((summary.pending, summary.posted), (2, 0))
		self.assertFalse(Store.objects.exists())
		self.assertEqual(set(rule.occurrences.values_list('status', flat=True)), {OccurrenceStatus.PENDING})
		rule.refresh_from_db()
		self.assertEqual(rule.next_due, date(2027, 1, 30))

	def test_a_missing_rate_fails_and_retries_on_the_next_run(self):
		rule = self.rule()
		summary, _ = self.post(date(2026, 12, 1), rate=RateUnavailable('down'))
		self.assertEqual((summary.failed, summary.posted), (1, 0))
		rule.refresh_from_db()
		self.assertEqual(rule.next_due, date(2026, 11, 30))
		self.assertIn('2026-11-30', rule.last_error)
		self.assertEqual(rule.occurrences.get().status, OccurrenceStatus.FAILED)

		summary, _ = self.post(date(2026, 12, 1))
		rule.refresh_from_db()
		self.assertEqual((summary.posted, rule.last_error), (1, ''))
		self.assertEqual(rule.occurrences.get().status, OccurrenceStatus.POSTED)

	def test_a_transaction_recorded_by_hand_is_linked_not_duplicated(self):
		manual = Store.objects.create(user=self.user, household=self.household, description='Netflix',
			action_date=date(2026, 11, 30), amount=Decimal(21000))
		self.rule()
		summary, _ = self.post(date(2026, 12, 1))
		self.assertEqual(summary.posted, 1)
		self.assertEqual(Store.objects.count(), 1)
		self.assertEqual(RecurringOccurrence.objects.get().store, manual)

	def test_the_rule_ends_after_its_end_date(self):
		rule = self.rule(end_date=date(2026, 12, 30))
		summary, _ = self.post(date(2027, 3, 1))
		rule.refresh_from_db()
		self.assertEqual((summary.posted, summary.ended), (2, 1))
		self.assertEqual((rule.status, rule.next_due), (RecurringStatus.ENDED, None))

	def test_paused_and_future_rules_are_left_alone(self):
		self.rule(status=RecurringStatus.PAUSED)
		self.rule(description='Gym', start_date=date(2027, 6, 1))
		summary, _ = self.post(date(2027, 1, 5))
		self.assertEqual(summary.posted, 0)

	def test_income_keeps_no_budget_item(self):
		rule = self.rule(description='Rent received', is_inflow=True, amount=Decimal(100000),
			currency=self.rwf)
		self.post(date(2026, 12, 1))
		store = Store.objects.get()
		self.assertTrue(store.is_inflow)
		self.assertEqual(store.occurrence.rule, rule)

	def test_one_failing_rule_does_not_stop_the_others(self):
		self.rule()
		self.rule(description='Gym', amount=Decimal(5000), currency=self.rwf)
		with mock.patch('apps.recurring.posting.post_due_rule', side_effect=[RuntimeError('boom'), PostingSummary(posted=1)]):
			summary = post_due_rules(date(2026, 12, 1))
		self.assertEqual((summary.failed, summary.posted), (1, 1))
		self.assertIn('boom', summary.errors[0])


class ConfirmAndSkipTests(PostingTestCase):
	def test_confirming_with_an_edited_amount_and_day(self):
		rule = self.rule(amount=Decimal(20000), currency=self.rwf, requires_confirmation=True)
		self.post(date(2026, 12, 1))
		occurrence = rule.occurrences.get()
		post_occurrence(occurrence, amount=Decimal(23400), on=date(2026, 12, 2))
		store = Store.objects.get()
		self.assertEqual((store.amount, store.action_date), (Decimal(23400), date(2026, 12, 2)))
		self.assertEqual(occurrence.status, OccurrenceStatus.POSTED)
		with self.assertRaises(PostingError):
			post_occurrence(occurrence)

	def test_skipping(self):
		rule = self.rule(requires_confirmation=True)
		self.post(date(2026, 12, 1))
		occurrence = skip_occurrence(rule.occurrences.get())
		self.assertEqual(occurrence.status, OccurrenceStatus.SKIPPED)
		self.assertFalse(Store.objects.exists())


class LoanPostingTests(PostingTestCase):
	def loan(self, method=LoanMethod.ANNUITY, installments=3, **fields):
		rule = self.rule(description='Car loan', kind='loan', amount=Decimal(1), currency=self.rwf,
			start_date=date(2027, 1, 31), **fields)
		LoanTerms.objects.create(rule=rule, principal=Decimal(300000), annual_rate=Decimal(12),
			installments=installments, method=method)
		return rule

	def test_payments_follow_the_schedule_and_the_loan_ends_when_repaid(self):
		rule = self.loan()
		summary, _ = self.post(date(2027, 12, 31))
		rule.refresh_from_db()
		self.assertEqual((summary.posted, summary.ended, rule.status), (3, 1, RecurringStatus.ENDED))
		payments = list(rule.occurrences.order_by('due_date'))
		self.assertEqual(payments[0].interest, Decimal(3000))  # 1% of 300,000
		self.assertEqual(sum(p.principal for p in payments), Decimal(300000))
		self.assertEqual(loan_balance(rule), 0)
		self.assertEqual([p.store.amount for p in payments], [p.amount for p in payments])

	def test_an_extra_payment_lowers_the_payments_after_it(self):
		rule = self.loan(requires_confirmation=True)
		self.post(date(2027, 1, 31))
		post_occurrence(rule.occurrences.get(), amount=Decimal(200000))
		rule.requires_confirmation = False
		rule.save()
		self.post(date(2027, 3, 31))
		second, third = rule.occurrences.order_by('due_date')[1:]
		# 103,000 owed after the first payment (200,000 less 3,000 interest)
		self.assertEqual(second.interest, Decimal(1030))
		self.assertEqual(second.principal + third.principal, Decimal(103000))
		self.assertLess(second.amount, Decimal(100000))
		self.assertEqual(loan_balance(rule), 0)

	def test_payments_list_what_was_paid_then_the_projection(self):
		rule = self.loan(requires_confirmation=True)
		self.post(date(2027, 1, 31))
		post_occurrence(rule.occurrences.get(), amount=Decimal(200000))
		rule.refresh_from_db()
		payments = loan_payments(rule)
		self.assertEqual([p.number for p in payments], [1, 2, 3])
		self.assertEqual([p.status for p in payments], [OccurrenceStatus.POSTED, None, None])
		self.assertEqual((payments[0].payment, payments[0].balance), (Decimal(200000), Decimal(103000)))
		self.assertEqual(payments[1].interest, Decimal(1030))
		self.assertEqual(sum(p.principal for p in payments), Decimal(300000))
		self.assertEqual(payments[-1].balance, 0)

	def test_payments_mark_skipped_and_missed_dates(self):
		rule = self.loan(requires_confirmation=True)
		self.post(date(2027, 1, 31))
		skip_occurrence(rule.occurrences.get())
		rule.refresh_from_db()
		rule.next_due = date(2027, 3, 31)  # as if February was never recorded
		rule.save()
		first, second, third = loan_payments(rule)
		self.assertEqual((first.status, first.payment, first.balance), (OccurrenceStatus.SKIPPED, 0, Decimal(300000)))
		self.assertEqual((second.status, second.balance), (MISSED, Decimal(300000)))
		self.assertGreater(second.payment, 0)
		self.assertEqual((third.status, third.balance), (None, 0))

	def test_repaying_early_ends_the_loan(self):
		rule = self.loan(requires_confirmation=True)
		self.post(date(2027, 1, 31))
		post_occurrence(rule.occurrences.get(), amount=Decimal(303000))
		self.post(date(2027, 2, 1))  # moves on from the queued date
		rule.refresh_from_db()
		self.assertEqual(loan_balance(rule), 0)
		self.post(date(2027, 3, 1))
		rule.refresh_from_db()
		self.assertEqual(rule.status, RecurringStatus.ENDED)


class BudgetAutoLinkTests(PostingTestCase):
	def budget(self, name='December', start=date(2026, 12, 1), end=date(2026, 12, 31),
			status=BudgetStatus.ACTIVE, item_name='netflix'):
		budget = Budget.objects.create(name=name, user=self.user, created_by=self.user,
			start_date=start, end_date=end, status=status)
		item = BudgetItem.objects.create(name=item_name, user=self.user, budget=budget)
		BudgetAllocation.objects.create(budget=budget, item=item, amount=Decimal(25000))
		return budget, item

	def post_december(self, **fields):
		self.rule(start_date=date(2026, 12, 10), **fields)
		self.post(date(2026, 12, 10))
		return Store.objects.get()

	def test_an_item_named_like_the_rule_links_the_budget_with_a_note(self):
		budget, item = self.budget()
		store = self.post_december(notes='Family plan')
		self.assertEqual((store.budget, store.item), (budget, item))
		self.assertEqual(store.notes, '[Auto-linked] December / netflix\nFamily plan')

	def test_no_link_outside_active_budgets(self):
		self.budget(status=BudgetStatus.DRAFT)
		self.budget(name='November', start=date(2026, 11, 1), end=date(2026, 11, 30))
		store = self.post_december()
		self.assertEqual((store.budget, store.item, store.notes), (None, None, ''))

	def test_no_link_for_another_name_or_income(self):
		self.budget(item_name='Spotify')
		self.assertIsNone(self.post_december().budget)
		Store.objects.all().delete()
		self.budget(name='Other', item_name='Salary')
		store = self.post_december(description='Salary', is_inflow=True)
		self.assertIsNone(store.budget)

	def test_overlapping_budgets_use_the_one_that_started_last(self):
		self.budget(name='Year', start=date(2026, 1, 1))
		december, _ = self.budget()
		self.assertEqual(self.post_december().budget, december)

	def test_an_edited_title_is_matched_instead_of_the_rules(self):
		budget, item = self.budget(item_name='Netflix 4K')
		rule = self.rule(start_date=date(2026, 12, 10), requires_confirmation=True)
		self.post(date(2026, 12, 10))
		post_occurrence(rule.occurrences.get(), title='Netflix 4K')
		store = Store.objects.get()
		self.assertEqual((store.description, store.budget, store.item), ('Netflix 4K', budget, item))

	def test_the_rules_own_item_is_used_whatever_its_name(self):
		budget, item = self.budget(item_name='Streaming')
		store = self.post_december(item=item)
		self.assertEqual((store.budget, store.item), (budget, item))


class JobTests(PostingTestCase):
	def test_the_job_reports_what_it_did(self):
		self.rule(amount=Decimal(5000), currency=self.rwf, start_date=date(2026, 12, 1))
		with mock.patch('apps.recurring.posting.timezone.localdate', return_value=date(2026, 12, 2)):
			run = run_job('recurring_transactions')
		self.assertEqual(run.status, 'succeeded')
		self.assertIn('Posted 1, waiting for confirmation 0, failed 0, ended 0', run.output)
