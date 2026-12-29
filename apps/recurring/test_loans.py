from datetime import date
from decimal import Decimal

from django.test import SimpleTestCase

from apps.recurring.loans import (
	ANNUITY, DAILY_ANNUITY, EQUAL_PRINCIPAL, FIXED, INTEREST_ONLY, loan_schedule, period_rate)

# A bank's schedule: 9,600,000 RWF at 17% over 3 years, received 13 May 2026, paid every 25th,
# with a 1.18% yearly charge on the balance (a 1% fee with 18% tax). Every payment and balance.
BANK_DATES = [date(2026 + (4 + k) // 12, (4 + k) % 12 + 1, 25) for k in range(36)]
BANK_PAYMENTS = [
	348960, 348679, 348477, 348269, 348061, 347850, 347633, 347416, 347193, 346970, 346743, 346504,
	346271, 346031, 345791, 345545, 345298, 345048, 344791, 344533, 344270, 344004, 343735, 343458,
	343181, 342899, 342613, 342323, 342029, 341732, 341429, 341123, 340811, 340496, 340176, 341592,
]
BANK_BALANCES = [
	9314135, 9109096, 8896854, 8685790, 8471679, 8250530, 8030134, 7802816, 7575956, 7345820, 7102098, 6865121,
	6621525, 6377609, 6127201, 5876148, 5621470, 5360497, 5098374, 4830092, 4560311, 4286634, 4005013, 3723319,
	3435823, 3145911, 2850348, 2551982, 2249308, 1941217, 1629725, 1312977, 992414, 667223, 336404, 0,
]


def bank_plan(level=None):
	return loan_schedule(
		Decimal(9600000), Decimal(17), 36, DAILY_ANNUITY, places=0, dates=BANK_DATES,
		start=date(2026, 5, 13), charge_rate=Decimal('1.18'), level=level)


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


class DailyAnnuityTests(SimpleTestCase):
	def test_matches_the_bank_schedule_with_its_payment(self):
		plan = bank_plan(level=Decimal(339520))
		self.assertEqual([p.payment for p in plan], BANK_PAYMENTS)
		self.assertEqual([p.balance for p in plan], BANK_BALANCES)
		self.assertEqual(
			(total(plan, 'payment'), total(plan, 'interest'), total(plan, 'charge')), (12411934, 2624461, 187473))

	def test_interest_counts_the_days(self):
		plan = bank_plan(level=Decimal(339520))
		# 12 days from 13 May, then a 31-day June and a 30-day July
		self.assertEqual([p.interest for p in plan[:3]], [Decimal(53655), Decimal(134481), Decimal(127278)])
		self.assertEqual(plan[1].principal + plan[1].interest, Decimal(339520))
		self.assertEqual(plan[1].charge, Decimal(9159))

	def test_computed_payment_repays_the_loan_exactly(self):
		plan = bank_plan()
		level = plan[0].principal + plan[0].interest
		self.assertEqual(level, Decimal(339557))
		self.assertEqual({p.principal + p.interest for p in plan[:-1]}, {level})
		self.assertEqual(total(plan, 'principal'), Decimal(9600000))
		self.assertLess(abs(plan[-1].principal + plan[-1].interest - level), 1000)

	def test_needs_dates_and_a_start(self):
		with self.assertRaises(ValueError):
			loan_schedule(Decimal(1000), Decimal(10), 3, DAILY_ANNUITY)
		with self.assertRaises(ValueError):
			loan_schedule(Decimal(1000), Decimal(10), 3, DAILY_ANNUITY, dates=BANK_DATES[:2], start=date(2026, 5, 1))

	def test_a_fee_and_a_lender_payment_work_with_other_methods(self):
		plan = loan_schedule(
			Decimal(1200000), Decimal(12), 12, ANNUITY, places=0, charge_rate=Decimal(1), level=Decimal(100000))
		self.assertEqual(plan[0].charge, Decimal(1000))
		self.assertEqual(plan[0].payment, Decimal(101000))
		self.assertEqual(plan[-1].balance, 0)
		# equal_principal has no level payment to replace
		plan = loan_schedule(Decimal(1200), Decimal(0), 12, EQUAL_PRINCIPAL, level=Decimal(500))
		self.assertEqual(plan[0].payment, Decimal(100))
