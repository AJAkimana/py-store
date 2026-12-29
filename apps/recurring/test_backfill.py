from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from apps.budgets.models import Budget, BudgetAllocation, BudgetItem, BudgetStatus
from apps.recurring import backfill
from apps.recurring.backfill import BackfillError, RowChoice
from apps.recurring.models import (
	LoanMethod, LoanTerms, OccurrenceStatus, RecurringOccurrence, RecurringStatus)
from apps.recurring.posting import loan_balance, loan_totals
from apps.recurring.services import resume_rule
from apps.recurring.test_posting import PostingTestCase
from apps.stores.models import Store
from apps.users.exchange_rates import Rate

TODAY = date(2027, 1, 15)
GET_RATES = 'apps.recurring.backfill.get_rates'


def fake_rates(source, target, start, end):
	days = (end - start).days + 1
	return {start + timedelta(d): Rate(source, target, Decimal('1300'), start + timedelta(d)) for d in range(days)}


class BackfillTestCase(PostingTestCase):
	def past_rule(self, **fields):
		# Due on the 10th from Oct 2026: Oct, Nov, Dec and Jan 10th are before TODAY
		values = {'start_date': date(2026, 10, 10)}
		values.update(fields)
		return self.rule(**values)

	def preview(self, rule, choices=None):
		with mock.patch(GET_RATES, side_effect=fake_rates) as get_rates:
			result = backfill.preview(rule, choices, today=TODAY)
		return result, get_rates

	def fill(self, rule, choices=None, **options):
		result, _ = self.preview(rule, choices)
		return backfill.fill(rule, result.token, choices, today=TODAY, **options)


class OfferedDatesTests(BackfillTestCase):
	def test_past_dates_without_an_occurrence_are_offered(self):
		rule = self.past_rule()
		self.assertEqual(backfill.offered_dates(rule, TODAY),
			[date(2026, 10, 10), date(2026, 11, 10), date(2026, 12, 10), date(2027, 1, 10)])
		RecurringOccurrence.objects.create(rule=rule, due_date=date(2026, 11, 10), status=OccurrenceStatus.POSTED)
		self.assertNotIn(date(2026, 11, 10), backfill.offered_dates(rule, TODAY))

	def test_a_date_waiting_for_a_retry_is_not_the_past(self):
		rule = self.past_rule(next_due=date(2026, 12, 10))
		self.assertEqual(backfill.offered_dates(rule, TODAY), [date(2026, 10, 10), date(2026, 11, 10)])

	def test_a_rule_starting_today_offers_nothing(self):
		self.assertEqual(backfill.offered_dates(self.rule(start_date=TODAY), TODAY), [])


class PreviewTests(BackfillTestCase):
	def test_rows_use_one_series_request_and_add_up(self):
		rule = self.past_rule()
		result, get_rates = self.preview(rule)
		get_rates.assert_called_once_with('USD', 'RWF', date(2026, 10, 10), date(2027, 1, 10))
		self.assertEqual([row.status for row in result.rows], ['new'] * 4)
		self.assertEqual(result.rows[0].base_amount, Decimal(20787))
		self.assertEqual((result.total, result.base_total), (Decimal('63.96'), Decimal(20787 * 4)))
		self.assertTrue(result.token)

	def test_the_base_currency_needs_no_rates(self):
		_, get_rates = self.preview(self.past_rule(amount=Decimal(5000), currency=self.rwf))
		get_rates.assert_not_called()

	def test_choices_untick_and_change_amounts(self):
		rule = self.past_rule()
		result, _ = self.preview(rule, {
			date(2026, 10, 10): RowChoice(include=False),
			date(2026, 11, 10): RowChoice(amount=Decimal('20.5'), rate=Decimal('1250')),
		})
		first, second = result.rows[:2]
		self.assertEqual((first.status, first.include), ('skipped', False))
		self.assertEqual((second.amount, second.rate, second.base_amount), (Decimal('20.50'), Decimal(1250), Decimal(25625)))
		self.assertEqual(len(result.included), 3)

	def test_a_transaction_recorded_by_hand_is_marked_existing(self):
		Store.objects.create(user=self.user, household=self.household, description='Netflix',
			action_date=date(2026, 11, 10), amount=Decimal(21000))
		result, _ = self.preview(self.past_rule())
		self.assertEqual(result.rows[1].status, 'existing')

	def test_a_day_without_a_rate(self):
		rule = self.past_rule()
		with mock.patch(GET_RATES, return_value={}):
			result = backfill.preview(rule, today=TODAY)
		self.assertEqual({row.status for row in result.rows}, {'no_rate'})
		self.assertIsNone(result.rows[0].base_amount)

	def test_the_budget_it_would_link_to(self):
		budget = Budget.objects.create(name='December', user=self.user, created_by=self.user,
			start_date=date(2026, 12, 1), end_date=date(2026, 12, 31), status=BudgetStatus.ACTIVE)
		item = BudgetItem.objects.create(name='Netflix', user=self.user, budget=budget)
		BudgetAllocation.objects.create(budget=budget, item=item, amount=Decimal(25000))
		result, _ = self.preview(self.past_rule())
		self.assertEqual((result.rows[2].budget_name, result.rows[1].budget_name), ('December', ''))


class FillTests(BackfillTestCase):
	def test_a_small_fill_is_recorded_at_once_and_unticked_dates_are_skipped(self):
		rule = self.past_rule()
		result = self.fill(rule, {date(2026, 10, 10): RowChoice(include=False)})
		self.assertEqual((result.queued, result.skipped, result.in_background), (3, 1, False))
		self.assertEqual(Store.objects.count(), 3)
		self.assertEqual(Store.objects.get(action_date=date(2026, 11, 10)).amount, Decimal(20787))
		statuses = dict(rule.occurrences.values_list('due_date', 'status'))
		self.assertEqual(statuses[date(2026, 10, 10)], OccurrenceStatus.SKIPPED)
		self.assertEqual(backfill.offered_dates(rule, TODAY), [])

	def test_it_is_final(self):
		rule = self.past_rule()
		self.fill(rule)
		with self.assertRaises(BackfillError):
			self.fill(rule)

	def test_a_large_fill_runs_in_the_background_with_alerts_held_back(self):
		rule = self.past_rule(start_date=date(2026, 1, 10))
		with mock.patch('apps.recurring.backfill._start_background') as start:
			result = self.fill(rule)
		start.assert_called_once()
		self.assertEqual((result.queued, result.in_background), (13, True))
		self.assertFalse(Store.objects.exists())
		with mock.patch('apps.recurring.backfill.check_budget_alerts') as alerts, \
				mock.patch('apps.recurring.posting.check_budget_alerts') as each:
			summary = backfill.fill_queued()
		self.assertEqual(summary.posted, 13)
		each.assert_not_called()
		alerts.assert_called_once()
		self.assertEqual(Store.objects.count(), 13)

	def test_a_changed_rule_or_bad_token_is_refused(self):
		rule = self.past_rule()
		result, _ = self.preview(rule)
		rule.amount = Decimal(20)
		rule.save()
		with self.assertRaisesMessage(BackfillError, 'changed since the preview'):
			backfill.fill(rule, result.token, today=TODAY)
		with self.assertRaisesMessage(BackfillError, 'Invalid preview'):
			backfill.fill(rule, 'nope', today=TODAY)

	def test_a_date_without_a_rate_needs_one_or_unticking(self):
		rule = self.past_rule(start_date=date(2027, 1, 10))
		with mock.patch(GET_RATES, return_value={}):
			result = backfill.preview(rule, today=TODAY)
		with self.assertRaisesMessage(BackfillError, 'Enter the exchange rate of 2027-01-10'):
			backfill.fill(rule, result.token, today=TODAY)
		choice = {date(2027, 1, 10): RowChoice(rate=Decimal(1290))}
		backfill.fill(rule, result.token, choice, today=TODAY)
		self.assertEqual(Store.objects.get().amount, Decimal(20627))  # 15.99 x 1290

	def test_a_transaction_recorded_by_hand_is_linked(self):
		manual = Store.objects.create(user=self.user, household=self.household, description='Netflix',
			action_date=date(2027, 1, 10), amount=Decimal(21000))
		rule = self.past_rule(start_date=date(2027, 1, 10))
		self.fill(rule)
		self.assertEqual(rule.occurrences.get().store, manual)
		self.assertEqual(Store.objects.count(), 1)

	def test_failed_dates_are_retried(self):
		rule = self.past_rule(start_date=date(2027, 1, 10))
		with mock.patch('apps.recurring.posting.Store.set_money', side_effect=backfill.PostingError('down')):
			self.fill(rule)
		self.assertEqual(rule.occurrences.get().status, OccurrenceStatus.FAILED)
		self.assertEqual(backfill.retry_failed(), 1)
		backfill.fill_queued()
		self.assertEqual(rule.occurrences.get().status, OccurrenceStatus.POSTED)


class DeclineTests(BackfillTestCase):
	def test_declined_dates_are_skipped_and_only_new_dates_are_offered_again(self):
		rule = self.past_rule()
		self.assertEqual(backfill.decline(rule, TODAY), 4)
		self.assertEqual(rule.occurrences.filter(status=OccurrenceStatus.SKIPPED).count(), 4)
		self.assertEqual(backfill.offered_dates(rule, TODAY), [])
		rule.start_date = date(2026, 8, 10)
		rule.save()
		self.assertEqual(backfill.offered_dates(rule, TODAY), [date(2026, 8, 10), date(2026, 9, 10)])


class LoanBackfillTests(BackfillTestCase):
	def loan(self):
		rule = self.past_rule(description='Car loan', kind='loan', amount=Decimal(1), currency=self.rwf,
			start_date=date(2026, 10, 10))
		LoanTerms.objects.create(rule=rule, principal=Decimal(600000), annual_rate=Decimal(12),
			installments=6, method=LoanMethod.ANNUITY)
		rule.refresh_from_db()
		return rule

	def test_past_payments_follow_the_schedule_in_order(self):
		rule = self.loan()
		result, _ = self.preview(rule)
		self.assertEqual(len(result.rows), 4)
		self.assertEqual(result.rows[0].interest, Decimal(6000))
		self.assertLess(result.rows[3].balance, result.rows[0].balance)
		self.fill(rule)
		self.assertEqual(loan_balance(rule), result.rows[3].balance)

	def test_an_unticked_payment_keeps_the_balance(self):
		rule = self.loan()
		result, _ = self.preview(rule, {date(2026, 10, 10): RowChoice(include=False)})
		self.assertEqual(result.rows[1].interest, Decimal(6000))  # Nothing repaid in October

	def test_totals_are_the_paid_and_the_projected_rest(self):
		rule = self.loan()
		self.fill(rule)
		rule.next_due = date(2027, 2, 10)
		rule.save()
		repayment, interest = loan_totals(rule)
		self.assertEqual(repayment - interest, Decimal(600000))
		self.assertGreater(interest, 0)


class ResumeTests(BackfillTestCase):
	def test_dates_missed_while_paused_are_skipped_not_offered(self):
		rule = self.rule(start_date=date(2026, 10, 10), next_due=date(2026, 12, 10), status=RecurringStatus.PAUSED)
		with mock.patch('apps.recurring.services.timezone.localdate', return_value=TODAY):
			resume_rule(rule)
		skipped = set(rule.occurrences.filter(status=OccurrenceStatus.SKIPPED).values_list('due_date', flat=True))
		self.assertEqual(skipped, {date(2026, 12, 10), date(2027, 1, 10)})
		self.assertEqual(backfill.offered_dates(rule, TODAY), [date(2026, 10, 10), date(2026, 11, 10)])


class CommandTests(BackfillTestCase):
	def run_command(self, rule, *args):
		out = StringIO()
		with mock.patch(GET_RATES, side_effect=fake_rates), \
				mock.patch('apps.recurring.backfill.timezone.localdate', return_value=TODAY):
			call_command('fill_recurring_past', str(rule.id), *args, stdout=out)
		return out.getvalue()

	def test_dry_run_then_fill(self):
		rule = self.past_rule()
		output = self.run_command(rule, '--dry-run', '--skip', '2026-10-10')
		self.assertIn('Total: 47.97 USD = 62,361 RWF over 3 dates', output)
		self.assertFalse(rule.occurrences.exists())
		output = self.run_command(rule, '--skip', '2026-10-10')
		self.assertIn('Recorded 3, skipped 1, failed 0', output)
		self.assertEqual(Store.objects.count(), 3)
