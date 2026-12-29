"""
Recurring transactions: subscriptions, loans and other charges that come back every month
or year.

- RecurringTransaction is the rule: what to record, how much in which currency, and when.
- RecurringOccurrence is one due date of a rule, and the transaction (Store) it became.
- LoanTerms makes a rule a loan: its payments come from a repayment schedule.

A rule keeps its amount in the currency it is charged in and is never converted. Each
posted transaction is converted to its base currency at the rate of its due date, like any
other transaction, so rules stay out of apps.households.currency_change.
"""
from datetime import date
from decimal import Decimal
from itertools import islice
from typing import Optional

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q

from app_utils.constants import STORE_CHOICES
from apps.households.models import Household
from apps.properties.models import Property
from apps.recurring import loans
from apps.recurring.schedule import MONTHLY, YEARLY, Schedule, clamped_date, occurrences
from apps.users.models import Currency, User
from d2dstore.models import (
	MONEY_DECIMAL_PLACES, MONEY_MAX_DIGITS, RATE_DECIMAL_PLACES, RATE_MAX_DIGITS, BaseModel)


class Frequency(models.TextChoices):
	MONTHLY = MONTHLY, 'Monthly'
	YEARLY = YEARLY, 'Yearly'


class RecurringKind(models.TextChoices):
	SUBSCRIPTION = 'subscription', 'Subscription'
	LOAN = 'loan', 'Loan'
	OTHER = 'other', 'Other'


class RecurringStatus(models.TextChoices):
	ACTIVE = 'active', 'Active'
	PAUSED = 'paused', 'Paused'
	ENDED = 'ended', 'Ended'


class OccurrenceStatus(models.TextChoices):
	PENDING = 'pending', 'Waiting for confirmation'
	POSTED = 'posted', 'Posted'
	SKIPPED = 'skipped', 'Skipped'
	FAILED = 'failed', 'Failed'
	QUEUED = 'queued', 'Queued to be filled'


class LoanMethod(models.TextChoices):
	FIXED = loans.FIXED, 'Fixed payments, no interest'
	ANNUITY = loans.ANNUITY, 'Fixed payments with interest'
	EQUAL_PRINCIPAL = loans.EQUAL_PRINCIPAL, 'Equal principal plus interest'
	INTEREST_ONLY = loans.INTEREST_ONLY, 'Interest only, principal at the end'
	DAILY_ANNUITY = loans.DAILY_ANNUITY, 'Fixed payments, interest by the day (banks)'


def _money_field(**options):
	return models.DecimalField(
		max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES, **options)


class RecurringTransaction(BaseModel):
	user = models.ForeignKey(User, related_name='recurring_transactions', on_delete=models.PROTECT)
	household = models.ForeignKey(
		Household, related_name='recurring_transactions', on_delete=models.PROTECT,
		null=True, blank=True)
	created_by = models.ForeignKey(
		User, related_name='created_recurring_transactions', on_delete=models.SET_NULL,
		null=True, blank=True)

	# What each posted transaction gets
	description = models.CharField(max_length=200)
	notes = models.TextField(blank=True, default='')
	kind = models.CharField(max_length=20, choices=RecurringKind.choices, default=RecurringKind.OTHER)
	is_inflow = models.BooleanField(default=False)
	record_type = models.CharField(max_length=20, choices=STORE_CHOICES, default='use')
	item = models.ForeignKey(
		'budgets.BudgetItem', related_name='recurring_transactions', on_delete=models.PROTECT,
		null=True, blank=True)
	property = models.ForeignKey(
		Property, related_name='recurring_transactions', on_delete=models.PROTECT,
		null=True, blank=True)

	# In `currency`, as charged; for a loan, the first payment (the schedule gives the rest)
	amount = _money_field()
	currency = models.ForeignKey(Currency, related_name='+', on_delete=models.PROTECT)

	# When: see apps.recurring.schedule
	frequency = models.CharField(max_length=10, choices=Frequency.choices, default=Frequency.MONTHLY)
	interval = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
	anchor_day = models.PositiveSmallIntegerField(
		validators=[MinValueValidator(1), MaxValueValidator(31)],
		help_text='Day of the month it is due; defaults to the start date\'s day.')
	anchor_month = models.PositiveSmallIntegerField(
		null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(12)],
		help_text='Month it is due, yearly only; defaults to the start date\'s month.')
	start_date = models.DateField()
	end_date = models.DateField(null=True, blank=True)

	# State, kept by the posting job
	next_due = models.DateField(null=True, blank=True)
	status = models.CharField(
		max_length=10, choices=RecurringStatus.choices, default=RecurringStatus.ACTIVE)
	requires_confirmation = models.BooleanField(
		default=False, help_text='Due dates wait for confirmation instead of being posted.')
	last_error = models.TextField(blank=True, default='')

	class Meta:
		db_table = 'recurring_transactions'
		ordering = ['next_due', 'description']
		constraints = [
			models.CheckConstraint(condition=Q(amount__gt=0), name='recurring_amount_positive'),
			models.CheckConstraint(condition=Q(interval__gte=1), name='recurring_interval_positive'),
			models.CheckConstraint(
				condition=Q(anchor_day__gte=1, anchor_day__lte=31), name='recurring_anchor_day_range'),
			models.CheckConstraint(
				condition=Q(frequency=MONTHLY, anchor_month__isnull=True)
				| Q(frequency=YEARLY, anchor_month__gte=1, anchor_month__lte=12),
				name='recurring_anchor_month_yearly_only'),
			models.CheckConstraint(
				condition=Q(end_date__isnull=True) | Q(end_date__gte=F('start_date')),
				name='recurring_end_after_start'),
		]
		indexes = [models.Index(fields=['status', 'next_due'], name='recurring_due_idx')]

	def __str__(self):
		return f'{self.description} ({self.frequency})'

	def save(self, *args, **kwargs):
		self.fill_anchors()
		super().save(*args, **kwargs)

	def fill_anchors(self) -> None:
		"""Default the anchors to the start date; monthly rules have no anchor month."""
		if self.start_date and not self.anchor_day:
			self.anchor_day = self.start_date.day
		if self.frequency == Frequency.YEARLY:
			if self.start_date and not self.anchor_month:
				self.anchor_month = self.start_date.month
		else:
			self.anchor_month = None

	def clean(self):
		self.fill_anchors()
		errors = {}
		if self.amount is not None and self.amount <= 0:
			errors['amount'] = 'The amount must be more than 0.'
		if self.start_date and self.end_date and self.end_date < self.start_date:
			errors['end_date'] = 'The end date can\'t be before the start date.'
		if errors:
			raise ValidationError(errors)

	# Plain methods: the `property` field hides the builtin decorator in this class
	def loan_terms(self) -> Optional['LoanTerms']:
		try:
			return self.loan
		except LoanTerms.DoesNotExist:
			return None

	def schedule(self) -> Schedule:
		terms = self.loan_terms()
		return Schedule(
			frequency=self.frequency,
			interval=self.interval,
			anchor_day=self.anchor_day or self.start_date.day,
			anchor_month=self.anchor_month,
			start=self.start_date,
			end=self.end_date,
			count=terms.installments if terms else None,
		)

	def money_places(self) -> int:
		return self.currency.minor_unit


class RecurringOccurrence(BaseModel):
	"""One due date of a rule. (rule, due_date) is unique, so a date is never posted twice."""
	rule = models.ForeignKey(RecurringTransaction, related_name='occurrences', on_delete=models.CASCADE)
	due_date = models.DateField()
	status = models.CharField(
		max_length=10, choices=OccurrenceStatus.choices, default=OccurrenceStatus.PENDING)
	# In the rule's currency. `amount` overrides the planned one (a bill that varied, an extra
	# loan payment); principal and interest split a loan payment.
	amount = _money_field(null=True, blank=True)
	principal = _money_field(null=True, blank=True)
	interest = _money_field(null=True, blank=True)
	store = models.OneToOneField(
		'stores.Store', related_name='occurrence', on_delete=models.SET_NULL, null=True, blank=True)
	error = models.TextField(blank=True, default='')
	# A past due date filled in afterwards (see apps.recurring.backfill), with the exchange rate
	# that was previewed for it: units of the base currency per 1 of the rule's currency
	is_backfill = models.BooleanField(default=False)
	rate = models.DecimalField(
		max_digits=RATE_MAX_DIGITS, decimal_places=RATE_DECIMAL_PLACES, null=True, blank=True)

	class Meta:
		db_table = 'recurring_occurrences'
		ordering = ['due_date']
		constraints = [
			models.UniqueConstraint(fields=['rule', 'due_date'], name='recurring_occurrence_unique_day'),
			models.CheckConstraint(
				condition=Q(amount__isnull=True) | Q(amount__gt=0),
				name='recurring_occurrence_amount_positive'),
		]

	def __str__(self):
		return f'{self.rule.description} on {self.due_date}: {self.status}'


class LoanTerms(BaseModel):
	"""Makes a rule a loan. Amounts are in the rule's currency."""
	rule = models.OneToOneField(RecurringTransaction, related_name='loan', on_delete=models.CASCADE)
	principal = _money_field()
	annual_rate = models.DecimalField(
		max_digits=9, decimal_places=6, default=0, help_text='Yearly interest, in percent.')
	installments = models.PositiveIntegerField(validators=[MinValueValidator(1)])
	method = models.CharField(max_length=20, choices=LoanMethod.choices, default=LoanMethod.FIXED)
	disbursed_on = models.DateField(
		null=True, blank=True,
		help_text='The day the money was received: the first interest runs from it. '
		'One period before the first payment when empty.')
	fee_rate = models.DecimalField(
		max_digits=9, decimal_places=6, default=0,
		help_text='Yearly percent of the balance charged on top of each payment, eg: insurance.')
	fee_tax = models.DecimalField(
		max_digits=9, decimal_places=6, default=0, help_text='Tax on the fee, in percent.')
	level_payment = _money_field(
		null=True, blank=True,
		help_text="The lender's equal payment (without the fee), used instead of the computed one.")

	class Meta:
		db_table = 'recurring_loan_terms'
		constraints = [
			models.CheckConstraint(condition=Q(principal__gt=0), name='loan_principal_positive'),
			models.CheckConstraint(condition=Q(annual_rate__gte=0), name='loan_rate_not_negative'),
			models.CheckConstraint(condition=Q(installments__gte=1), name='loan_installments_positive'),
			models.CheckConstraint(condition=Q(fee_rate__gte=0, fee_tax__gte=0), name='loan_fee_not_negative'),
			models.CheckConstraint(
				condition=Q(level_payment__isnull=True) | Q(level_payment__gt=0), name='loan_level_payment_positive'),
		]

	def __str__(self):
		return f'{self.rule.description}: {self.principal} over {self.installments}'

	def interest_start(self, first_due: date, months_per_period: int) -> date:
		"""The day the first payment's interest runs from."""
		if self.disbursed_on:
			return self.disbursed_on
		month = first_due.year * 12 + first_due.month - 1 - months_per_period
		return clamped_date(month // 12, month % 12 + 1, first_due.day)

	def plan(
			self,
			number: int = 1,
			balance: Optional[Decimal] = None,
			schedule: Optional[Schedule] = None,
			places: Optional[int] = None,
	) -> list[loans.Installment]:
		"""The payments from payment `number` on, when `balance` is still owed before it (the
		principal by default). `schedule` and `places` default to the rule's, so unsaved terms
		can preview a schedule."""
		schedule = schedule or self.rule.schedule()
		places = self.rule.money_places() if places is None else places
		dates = list(islice(occurrences(schedule), self.installments))
		count = self.installments - number + 1
		if number > 1:
			start = dates[number - 2] if number - 2 < len(dates) else None
		else:
			start = self.interest_start(dates[0], schedule.months_per_period) if dates else None
		return loans.loan_schedule(
			self.principal if balance is None else balance, self.annual_rate, count, self.method,
			months_per_period=schedule.months_per_period, places=places, first_number=number,
			dates=dates[number - 1:], start=start, fee_rate=self.fee_rate, fee_tax=self.fee_tax,
			level=self.level_payment,
		)

	def repayment_schedule(self) -> list[loans.Installment]:
		"""Every planned payment, from the first."""
		return self.plan()

	def payments_by_date(self) -> dict[date, loans.Installment]:
		"""The planned payments keyed by due date."""
		return dict(zip(occurrences(self.rule.schedule()), self.repayment_schedule()))
