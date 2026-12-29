"""
Loan repayment schedules, as plain arithmetic (no database).

Methods:
- fixed: the principal in equal payments, no interest,
- annuity: equal payments, each split into interest on the balance and principal,
- equal_principal: the same principal every time plus interest, so payments shrink,
- interest_only: interest every time, the principal with the last payment,
- daily_annuity: equal payments with interest counted by the day, as banks do (see below).

daily_annuity, for each payment k on its due date:
	interest_k = balance × annual rate × days since the previous payment / 365
	principal_k = level payment − interest_k
	balance_k = balance − principal_k
The first payment counts its days from the day the money was received. The level payment is
the lender's figure when given, else the one that leaves nothing owed after the last payment:
	level = P × Π(1 + i_k) / Σ_k Π_{j>k}(1 + i_j),   with i_k = annual rate × days_k / 365
so a 31-day month costs more interest than a 30-day one and repays less principal.

Any method can add a fee on the balance (eg: loan insurance) and a tax on that fee, paid on
top of each payment:
	fee_k = balance × yearly fee rate × months per period / 12   (rounded up)
	charge_k = fee_k + fee_k × tax rate
eg: a 1% fee with 18% tax charges 1.18% a year of the balance.

Every amount is rounded to the currency's decimals and the last payment settles what is
left, so the principal parts always add up to the loan exactly. After an extra or a changed
payment, call loan_schedule again with the balance and the instalments left.
"""
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Optional, Sequence

FIXED = 'fixed'
ANNUITY = 'annuity'
EQUAL_PRINCIPAL = 'equal_principal'
INTEREST_ONLY = 'interest_only'
DAILY_ANNUITY = 'daily_annuity'
METHODS = (FIXED, ANNUITY, EQUAL_PRINCIPAL, INTEREST_ONLY, DAILY_ANNUITY)
# Methods whose level payment the lender's own figure can replace
LEVEL_METHODS = (ANNUITY, DAILY_ANNUITY)
DAYS_IN_YEAR = 365


@dataclass(frozen=True)
class Installment:
	number: int  # 1 for the first payment
	payment: Decimal  # principal + interest + charge
	principal: Decimal
	interest: Decimal
	balance: Decimal  # what is still owed after this payment
	charge: Decimal = Decimal(0)  # fee on the balance plus its tax, on top (eg: insurance)


def period_rate(annual_rate: Decimal, months_per_period: int) -> Decimal:
	"""The interest rate of one period, from a yearly percentage (12 -> 0.01 a month)."""
	return Decimal(annual_rate) / 100 * months_per_period / 12


def _annuity_payment(principal: Decimal, rate: Decimal, count: int) -> Decimal:
	if rate == 0:
		return principal / count
	return principal * rate / (1 - (1 + rate) ** -count)


def daily_rates(annual_rate: Decimal, dates: Sequence[date], start: date) -> list[Decimal]:
	"""The interest rate of each period from `start` through `dates`, by its number of days."""
	rates, previous = [], start
	for due in dates:
		rates.append(Decimal(annual_rate) / 100 * (due - previous).days / DAYS_IN_YEAR)
		previous = due
	return rates


def _daily_level(principal: Decimal, rates: list[Decimal]) -> Decimal:
	"""The equal payment that leaves nothing owed after the last period."""
	weights, growth = Decimal(0), Decimal(1)
	for rate in reversed(rates):
		weights += growth  # what a payment is worth at the end, through the later periods
		growth *= 1 + rate
	return principal * growth / weights


def _principal_part(method: str, balance: Decimal, interest: Decimal, level: Decimal) -> Decimal:
	"""The principal paid in a payment that isn't the last; `level` is the annuity payment or
	the equal principal part."""
	if method == INTEREST_ONLY:
		return Decimal(0)
	part = level - interest if method in (FIXED, ANNUITY, DAILY_ANNUITY) else level
	return min(max(part, Decimal(0)), balance)


def loan_schedule(
		principal: Decimal,
		annual_rate: Decimal,
		count: int,
		method: str,
		months_per_period: int = 1,
		places: int = 2,
		first_number: int = 1,
		*,
		dates: Sequence[date] = (),
		start: Optional[date] = None,
		fee_rate: Decimal = Decimal(0),
		fee_tax: Decimal = Decimal(0),
		level: Optional[Decimal] = None,
) -> list[Installment]:
	"""The `count` payments that repay `principal` at `annual_rate` percent a year, one every
	`months_per_period` months, numbered from `first_number`.

	daily_annuity needs the payments' `dates` and the `start` day interest runs from. `level`
	replaces the computed equal payment of annuity methods (the lender's figure). `fee_rate`
	adds a yearly percent of the balance on top of each payment, plus `fee_tax` percent of that
	fee. Raises ValueError
	for a method, count, principal or rate that can't make a schedule."""
	principal, annual_rate = Decimal(principal), Decimal(annual_rate)
	if method not in METHODS:
		raise ValueError(f'Unknown loan method: {method!r}')
	if count < 1 or principal <= 0 or annual_rate < 0:
		raise ValueError('A loan needs at least 1 instalment, a positive principal and a rate of 0 or more.')
	if method == DAILY_ANNUITY and (start is None or len(dates) < count):
		raise ValueError('Interest by the day needs the payment dates and the day the money was received.')

	step = Decimal(1).scaleb(-places)

	def rounded(value: Decimal) -> Decimal:
		return value.quantize(step, rounding=ROUND_HALF_UP)

	rate = Decimal(0) if method == FIXED else period_rate(annual_rate, months_per_period)
	rates = daily_rates(annual_rate, dates[:count], start) if method == DAILY_ANNUITY else [rate] * count
	fee_part = Decimal(fee_rate) / 100 * months_per_period / 12
	tax_part = Decimal(fee_tax) / 100
	if level is not None and method in LEVEL_METHODS:
		level = rounded(Decimal(level))
	elif method == EQUAL_PRINCIPAL:
		level = rounded(principal / count)
	elif method == DAILY_ANNUITY:
		level = rounded(_daily_level(principal, rates))
	else:
		level = rounded(_annuity_payment(principal, rate, count))

	balance = principal
	installments = []
	for offset, period in enumerate(rates):
		interest = rounded(balance * period)
		fee = (balance * fee_part).quantize(step, rounding=ROUND_CEILING)
		charge = fee + rounded(fee * tax_part)
		is_last = offset == count - 1
		paid = balance if is_last else _principal_part(method, balance, interest, level)
		balance -= paid
		installments.append(
			Installment(first_number + offset, paid + interest + charge, paid, interest, balance, charge))
	return installments
