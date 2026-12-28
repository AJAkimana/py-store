from datetime import date
from decimal import Decimal
from itertools import count

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.recurring.models import (
	Frequency, LoanMethod, LoanTerms, RecurringOccurrence, RecurringTransaction)
from apps.users.currencies import get_or_create_currency
from apps.users.models import User

_seq = count(1)


def make_user():
	n = next(_seq)
	return User.objects.create(
		first_name='Test', last_name=f'User{n}', middle_name='', user_name=f'rec{n}',
		phone=f'0791000{n:03d}', email=f'rec{n}@example.com')


class RecurringTransactionTests(TestCase):
	def setUp(self):
		self.user = make_user()
		self.usd = get_or_create_currency('USD')

	def rule(self, **fields):
		values = {'user': self.user, 'description': 'Netflix', 'amount': Decimal('15.99'),
			'currency': self.usd, 'start_date': date(2026, 1, 31)}
		values.update(fields)
		return RecurringTransaction.objects.create(**values)

	def test_anchors_default_to_the_start_date(self):
		monthly = self.rule()
		self.assertEqual((monthly.anchor_day, monthly.anchor_month), (31, None))
		yearly = self.rule(description='Domain', frequency=Frequency.YEARLY)
		self.assertEqual((yearly.anchor_day, yearly.anchor_month), (31, 1))

	def test_monthly_rules_drop_an_anchor_month(self):
		self.assertIsNone(self.rule(anchor_month=6).anchor_month)

	def test_schedule_uses_the_rule(self):
		schedule = self.rule(end_date=date(2026, 12, 31)).schedule()
		self.assertEqual((schedule.anchor_day, schedule.end, schedule.count), (31, date(2026, 12, 31), None))

	def test_end_before_start_is_refused(self):
		rule = RecurringTransaction(user=self.user, description='x', amount=1, currency=self.usd,
			start_date=date(2026, 2, 1), end_date=date(2026, 1, 1))
		with self.assertRaises(ValidationError):
			rule.clean()
		with self.assertRaises(IntegrityError), transaction.atomic():
			rule.save()

	def test_amount_must_be_positive(self):
		with self.assertRaises(IntegrityError), transaction.atomic():
			self.rule(amount=0)

	def test_a_due_date_is_recorded_once(self):
		rule = self.rule()
		RecurringOccurrence.objects.create(rule=rule, due_date=date(2026, 1, 31))
		with self.assertRaises(IntegrityError), transaction.atomic():
			RecurringOccurrence.objects.create(rule=rule, due_date=date(2026, 1, 31))


class LoanTermsTests(TestCase):
	def test_payments_follow_the_rules_dates_and_stop_after_the_instalments(self):
		rwf = get_or_create_currency('RWF')
		rule = RecurringTransaction.objects.create(
			user=make_user(), description='Car loan', kind='loan', amount=Decimal(88849),
			currency=rwf, start_date=date(2027, 1, 31))
		LoanTerms.objects.create(rule=rule, principal=Decimal(1000000), annual_rate=Decimal(12),
			installments=12, method=LoanMethod.ANNUITY)
		rule.refresh_from_db()

		self.assertEqual(rule.schedule().count, 12)
		payments = rule.loan.payments_by_date()
		self.assertEqual(len(payments), 12)
		self.assertEqual(payments[date(2027, 2, 28)].number, 2)
		self.assertEqual(payments[date(2027, 1, 31)].payment, Decimal(88849))  # RWF: 0 decimals
		self.assertEqual(max(payments), date(2027, 12, 31))

	def test_a_rule_without_terms_is_not_a_loan(self):
		rule = RecurringTransaction.objects.create(
			user=make_user(), description='Gym', amount=Decimal(30),
			currency=get_or_create_currency('USD'), start_date=date(2027, 1, 1))
		self.assertIsNone(rule.loan_terms())
