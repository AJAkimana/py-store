"""
Loan repayment schedules, as plain arithmetic (no database).

Methods:
- fixed: the principal in equal payments, no interest,
- annuity: equal payments, each split into interest on the balance and principal,
- equal_principal: the same principal every time plus interest, so payments shrink,
- interest_only: interest every time, the principal with the last payment.

Every amount is rounded to the currency's decimals and the last payment settles what is
left, so the principal parts always add up to the loan exactly. After an extra or a changed
payment, call loan_schedule again with the balance and the instalments left.
"""
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

FIXED = 'fixed'
ANNUITY = 'annuity'
EQUAL_PRINCIPAL = 'equal_principal'
INTEREST_ONLY = 'interest_only'
METHODS = (FIXED, ANNUITY, EQUAL_PRINCIPAL, INTEREST_ONLY)


@dataclass(frozen=True)
class Installment:
	number: int  # 1 for the first payment
	payment: Decimal  # principal + interest
	principal: Decimal
	interest: Decimal
	balance: Decimal  # what is still owed after this payment


def period_rate(annual_rate: Decimal, months_per_period: int) -> Decimal:
	"""The interest rate of one period, from a yearly percentage (12 -> 0.01 a month)."""
	return Decimal(annual_rate) / 100 * months_per_period / 12


def _annuity_payment(principal: Decimal, rate: Decimal, count: int) -> Decimal:
	if rate == 0:
		return principal / count
	return principal * rate / (1 - (1 + rate) ** -count)


def _principal_part(method: str, balance: Decimal, interest: Decimal, level: Decimal) -> Decimal:
	"""The principal paid in a payment that isn't the last; `level` is the annuity payment or
	the equal principal part."""
	if method == INTEREST_ONLY:
		return Decimal(0)
	part = level - interest if method in (FIXED, ANNUITY) else level
	return min(max(part, Decimal(0)), balance)


def loan_schedule(
		principal: Decimal,
		annual_rate: Decimal,
		count: int,
		method: str,
		months_per_period: int = 1,
		places: int = 2,
		first_number: int = 1,
) -> list[Installment]:
	"""The `count` payments that repay `principal` at `annual_rate` percent a year, one every
	`months_per_period` months, numbered from `first_number`. Raises ValueError for a method,
	count, principal or rate that can't make a schedule."""
	principal, annual_rate = Decimal(principal), Decimal(annual_rate)
	if method not in METHODS:
		raise ValueError(f'Unknown loan method: {method!r}')
	if count < 1 or principal <= 0 or annual_rate < 0:
		raise ValueError('A loan needs at least 1 instalment, a positive principal and a rate of 0 or more.')

	step = Decimal(1).scaleb(-places)

	def rounded(value: Decimal) -> Decimal:
		return value.quantize(step, rounding=ROUND_HALF_UP)

	rate = Decimal(0) if method == FIXED else period_rate(annual_rate, months_per_period)
	if method == EQUAL_PRINCIPAL:
		level = rounded(principal / count)
	else:
		level = rounded(_annuity_payment(principal, rate, count))

	balance = principal
	installments = []
	for offset in range(count):
		interest = rounded(balance * rate)
		is_last = offset == count - 1
		paid = balance if is_last else _principal_part(method, balance, interest, level)
		balance -= paid
		installments.append(Installment(first_number + offset, paid + interest, paid, interest, balance))
	return installments
