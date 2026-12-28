from decimal import Decimal

from django.test import SimpleTestCase

from apps.recurring.loans import (
	ANNUITY, EQUAL_PRINCIPAL, FIXED, INTEREST_ONLY, loan_schedule, period_rate)


def total(installments, part):
	return sum(getattr(installment, part) for installment in installments)


class LoanScheduleTests(SimpleTestCase):
	def test_annuity_has_equal_payments_split_into_interest_and_principal(self):
		# 1,000,000 RWF at 12% a year over 12 months
		plan = loan_schedule(Decimal(1000000), Decimal(12), 12, ANNUITY, places=0)
		self.assertEqual(plan[0].payment, Decimal(88849))
		self.assertEqual(plan[0].interest, Decimal(10000))
		self.assertEqual({p.payment for p in plan[:-1]}, {Decimal(88849)})
		self.assertEqual(total(plan, 'principal'), Decimal(1000000))
		self.assertEqual(plan[-1].balance, 0)
		self.assertLess(plan[-1].interest, plan[0].interest)

	def test_fixed_splits_the_principal_and_the_last_payment_settles_the_rest(self):
		plan = loan_schedule(Decimal(100), Decimal(10), 3, FIXED)
		self.assertEqual([p.payment for p in plan], [Decimal('33.33'), Decimal('33.33'), Decimal('33.34')])
		self.assertEqual(total(plan, 'interest'), 0)  # fixed ignores the rate

	def test_equal_principal_payments_shrink(self):
		plan = loan_schedule(Decimal(1200), Decimal(12), 12, EQUAL_PRINCIPAL)
		self.assertEqual((plan[0].principal, plan[0].interest), (Decimal(100), Decimal(12)))
		self.assertEqual(plan[-1].payment, Decimal(101))
		self.assertEqual(total(plan, 'principal'), Decimal(1200))

	def test_interest_only_pays_the_principal_last(self):
		# Yearly payments: the period rate is the whole yearly rate
		plan = loan_schedule(Decimal(1000), Decimal(12), 3, INTEREST_ONLY, months_per_period=12)
		self.assertEqual([p.payment for p in plan], [Decimal(120), Decimal(120), Decimal(1120)])
		self.assertEqual([p.balance for p in plan], [Decimal(1000), Decimal(1000), Decimal(0)])

	def test_annuity_without_interest_is_fixed(self):
		self.assertEqual(loan_schedule(Decimal(100), 0, 3, ANNUITY), loan_schedule(Decimal(100), 5, 3, FIXED))

	def test_recalculating_from_a_balance_continues_the_numbers(self):
		plan = loan_schedule(Decimal(500), Decimal(12), 5, ANNUITY, first_number=8)
		self.assertEqual([p.number for p in plan], [8, 9, 10, 11, 12])
		self.assertEqual(total(plan, 'principal'), Decimal(500))

	def test_period_rate(self):
		self.assertEqual(period_rate(Decimal(12), 1), Decimal('0.01'))
		self.assertEqual(period_rate(Decimal(12), 3), Decimal('0.03'))

	def test_invalid_terms_raise(self):
		for args in ((Decimal(0), 5, 3, FIXED), (Decimal(100), -1, 3, ANNUITY),
				(Decimal(100), 5, 0, ANNUITY), (Decimal(100), 5, 3, 'balloon')):
			with self.assertRaises(ValueError):
				loan_schedule(*args)
