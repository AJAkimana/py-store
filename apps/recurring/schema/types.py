"""
GraphQL types for recurring transactions.

Plain ObjectTypes, like the budgets' types: registering the models with graphene-django would
add reverse fields such as `recurringTransactions` to UserType and HouseholdType. Money is
returned as Float, which is what the UI expects.
"""
# pylint: disable=no-self-argument  # resolvers get the model instance, not self
from decimal import Decimal
from typing import Optional

import graphene

from app_utils.model_types.property import PropertyType
from app_utils.model_types.store import HouseholdType, StoreType
from app_utils.model_types.user import CurrencyType
from apps.budgets.schema.types import BudgetItemType, viewer_base_currency
from apps.recurring.models import OccurrenceStatus, RecurringTransaction
from apps.recurring.backfill import offered_dates
from apps.recurring.posting import (
	PostingError, loan_balance, loan_payments, loan_totals, planned_payment, scheduled_payments,
	upcoming_payments)
from apps.users import exchange_rates


MAX_UPCOMING = 120


def _money(value) -> Optional[float]:
	return float(value) if value is not None else None


def _next_amount(rule: RecurringTransaction) -> Optional[Decimal]:
	if rule.next_due is None:
		return None
	try:
		return planned_payment(rule, rule.next_due).amount
	except PostingError:
		return None


def _in_base(amount: Decimal, rule: RecurringTransaction, info) -> Optional[float]:
	"""`amount` of the rule's currency in the viewer's base currency at the latest rate."""
	base = viewer_base_currency(info)
	if rule.currency_id == base.id:
		return float(amount)
	try:
		# Through the module so tests can replace it
		rate = exchange_rates.get_rate(rule.currency.code, base.code).rate
	except (exchange_rates.RateUnavailable, ValueError):
		return None
	return float(amount * rate)


class ScheduledPaymentType(graphene.ObjectType):
	"""A planned due date. Loans split each payment into principal and interest."""
	number = graphene.Int(required=True)
	due_date = graphene.Date(required=True)
	payment = graphene.Float(required=True, description="In the rule's currency")
	principal = graphene.Float()
	interest = graphene.Float()
	balance = graphene.Float(description='Still owed after this payment')
	charge = graphene.Float(description='Loans: the extra charge on the balance, included in payment')
	status = graphene.String(
		description='posted | skipped | pending | failed | queued | missed (past, nothing recorded); empty when still to come')


class LoanTermsType(graphene.ObjectType):
	principal = graphene.Float(required=True)
	annual_rate = graphene.Float(required=True, description='Yearly interest, in percent')
	installments = graphene.Int(required=True)
	method = graphene.String(
		required=True, description='fixed | annuity | equal_principal | interest_only | daily_annuity')
	disbursed_on = graphene.Date(description='The day the money was received')
	charge_rate = graphene.Float(required=True, description='Yearly percent of the balance charged on top')
	level_payment = graphene.Float(description="The lender's equal payment, without the extra charge")
	balance = graphene.Float(required=True, description='Still owed, after the posted payments')
	paid_installments = graphene.Int(required=True)
	total_repayment = graphene.Float(
		required=True, description='Everything repaid over the loan: posted payments plus the projected rest')
	total_interest = graphene.Float(required=True, description='The interest part of total_repayment')
	schedule = graphene.List(
		graphene.NonNull(ScheduledPaymentType), required=True,
		description='The planned payments from the first, as the loan was set up')
	payments = graphene.List(
		graphene.NonNull(ScheduledPaymentType), required=True,
		description='Every payment: past ones as recorded, with their status, then the rest projected')

	def resolve_balance(terms, info):
		return float(loan_balance(terms.rule))

	def resolve_total_repayment(terms, info):
		return float(loan_totals(terms.rule)[0])

	def resolve_total_interest(terms, info):
		return float(loan_totals(terms.rule)[1])

	def resolve_paid_installments(terms, info):
		return terms.rule.occurrences.filter(status=OccurrenceStatus.POSTED).count()

	def resolve_payments(terms, info):
		try:
			return loan_payments(terms.rule)
		except PostingError:
			return []

	def resolve_schedule(terms, info):
		plan = terms.repayment_schedule()
		return scheduled_payments(terms.rule.schedule(), len(plan), plan=plan)


class PastDueType(graphene.ObjectType):
	"""Past due dates not recorded yet, offered to fill once"""
	count = graphene.Int(required=True)
	first = graphene.Date()
	last = graphene.Date()


class BackfillRowType(graphene.ObjectType):
	due_date = graphene.Date(required=True)
	status = graphene.String(required=True, description=(
		'new | existing (a transaction recorded by hand: it will be linked) | taken (linked to '
		'another recurring transaction) | no_rate | repaid (a loan repaid by then) | skipped'))
	include = graphene.Boolean(required=True)
	amount = graphene.Float(description="In the rule's currency")
	principal = graphene.Float()
	interest = graphene.Float()
	balance = graphene.Float(description='Loans: still owed after this payment')
	rate = graphene.Float(description="Units of the base currency per 1 of the rule's currency")
	rate_date = graphene.Date(description='The day the rate was published')
	base_amount = graphene.Float()
	budget_name = graphene.String(required=True, description='The budget it will be linked to')
	item_name = graphene.String(required=True)


class BackfillPreviewType(graphene.ObjectType):
	token = graphene.String(required=True, description='Send it back to fill exactly this')
	currency = graphene.Field(CurrencyType, required=True)
	base = graphene.Field(CurrencyType, required=True)
	rows = graphene.List(graphene.NonNull(BackfillRowType), required=True)
	count = graphene.Int(required=True, description='Dates that will be recorded')
	total = graphene.Float(required=True, description="Their total, in the rule's currency")
	base_total = graphene.Float(required=True, description='Their total in the base currency')

	def resolve_count(preview, info):
		return len(preview.included)


class BackfillRowInput(graphene.InputObjectType):
	due_date = graphene.Date(required=True)
	include = graphene.Boolean(default_value=True)
	amount = graphene.Float(description="Another amount, in the rule's currency")
	rate = graphene.Float(description='Another exchange rate, or one for a day without')


class RecurringOccurrenceType(graphene.ObjectType):
	id = graphene.ID(required=True)
	due_date = graphene.Date(required=True)
	status = graphene.String(required=True, description='pending | posted | skipped | failed | queued')
	amount = graphene.Float(description="What was posted, or the edited amount, in the rule's currency")
	planned_amount = graphene.Float(description="What it will post when confirmed as it is")
	principal = graphene.Float()
	interest = graphene.Float()
	error = graphene.String(description='Why it failed')
	store = graphene.Field(StoreType, description='The transaction it became')
	rule = graphene.Field(lambda: RecurringTransactionType, required=True)

	def resolve_planned_amount(occurrence, info):
		if occurrence.amount is not None:
			return float(occurrence.amount)
		try:
			return float(planned_payment(occurrence.rule, occurrence.due_date).amount)
		except PostingError:
			return None


class RecurringTransactionType(graphene.ObjectType):
	id = graphene.ID(required=True)
	description = graphene.String(required=True)
	notes = graphene.String(required=True)
	kind = graphene.String(required=True, description='subscription | loan | other')
	is_inflow = graphene.Boolean(required=True)
	record_type = graphene.String(required=True)
	item = graphene.Field(BudgetItemType)
	property = graphene.Field(PropertyType)
	household = graphene.Field(HouseholdType)

	amount = graphene.Float(required=True, description="In `currency`; a loan's first payment")
	currency = graphene.Field(CurrencyType, required=True)
	next_amount = graphene.Float(description="What the next due date will post, in `currency`")
	monthly_base_amount = graphene.Float(description=(
		"What it costs a month on average, in the viewer's base currency at the latest rate. Empty "
		'when no exchange rate is available.'))

	frequency = graphene.String(required=True, description='monthly | yearly')
	interval = graphene.Int(required=True, description='Every `interval` months or years')
	anchor_day = graphene.Int(required=True)
	anchor_month = graphene.Int()
	start_date = graphene.Date(required=True)
	end_date = graphene.Date()
	next_due = graphene.Date()
	status = graphene.String(required=True, description='active | paused | ended')
	requires_confirmation = graphene.Boolean(required=True)
	last_error = graphene.String(required=True)

	loan = graphene.Field(LoanTermsType)
	posted_count = graphene.Int(required=True)
	pending_count = graphene.Int(required=True, description='Due dates waiting for confirmation or a retry')
	occurrences = graphene.List(
		graphene.NonNull(RecurringOccurrenceType), required=True,
		statuses=graphene.List(graphene.NonNull(graphene.String)),
		description='Due dates handled so far, latest first')
	upcoming = graphene.List(
		graphene.NonNull(ScheduledPaymentType), required=True,
		count=graphene.Int(default_value=6), description='The next due dates and what they will post')
	created_at = graphene.DateTime()
	past_due = graphene.Field(PastDueType, required=True)
	queued_count = graphene.Int(required=True, description='Past due dates being filled')

	def resolve_past_due(rule, info):
		dates = offered_dates(rule)
		return PastDueType(count=len(dates), first=dates[0] if dates else None,
			last=dates[-1] if dates else None)

	def resolve_queued_count(rule, info):
		return rule.occurrences.filter(status=OccurrenceStatus.QUEUED).count()

	def resolve_loan(rule, info):
		return rule.loan_terms()

	def resolve_next_amount(rule, info):
		return _money(_next_amount(rule))

	def resolve_monthly_base_amount(rule, info):
		amount = _next_amount(rule) or rule.amount
		return _in_base(amount / rule.schedule().months_per_period, rule, info)

	def resolve_posted_count(rule, info):
		return rule.occurrences.filter(status=OccurrenceStatus.POSTED).count()

	def resolve_pending_count(rule, info):
		return rule.occurrences.filter(
			status__in=[OccurrenceStatus.PENDING, OccurrenceStatus.FAILED]).count()

	def resolve_occurrences(rule, info, statuses=None):
		handled = rule.occurrences.select_related('store').order_by('-due_date')
		return handled.filter(status__in=statuses) if statuses else handled

	def resolve_upcoming(rule, info, count=6):
		try:
			return upcoming_payments(rule, min(count, MAX_UPCOMING))
		except PostingError:
			return []


class LoanInput(graphene.InputObjectType):
	principal = graphene.Float(required=True, description="The amount borrowed, in the rule's currency")
	annual_rate = graphene.Float(default_value=0, description='Yearly interest, in percent')
	installments = graphene.Int(required=True)
	method = graphene.String(
		default_value='fixed', description='fixed | annuity | equal_principal | interest_only | daily_annuity')
	disbursed_on = graphene.Date(
		description='The day the money was received; one period before the first payment by default')
	charge_rate = graphene.Float(
		default_value=0, description='Yearly percent of the balance charged on top, eg: 1.18 for a 1% fee with 18% tax')
	level_payment = graphene.Float(
		description="annuity methods: the lender's equal payment, without the extra charge, used instead of the computed one")


class RecurringTransactionInput(graphene.InputObjectType):
	description = graphene.String(required=True)
	household_id = graphene.String(required=True)
	amount = graphene.Float(description="In `currency`; ignored for a loan (its schedule decides)")
	currency = graphene.String(description='ISO code; the base currency when empty')
	start_date = graphene.Date(required=True)
	end_date = graphene.Date()
	frequency = graphene.String(default_value='monthly', description='monthly | yearly')
	interval = graphene.Int(default_value=1, description='Every `interval` months or years')
	anchor_day = graphene.Int(description="Day of the month it is due; the start date's by default")
	anchor_month = graphene.Int(description="Yearly: month it is due; the start date's by default")
	notes = graphene.String()
	kind = graphene.String(description='subscription | loan | other')
	is_inflow = graphene.Boolean(default_value=False)
	record_type = graphene.String(default_value='use')
	item_id = graphene.String(description='Budget item; budgets are also matched by name when posting')
	property_id = graphene.String()
	requires_confirmation = graphene.Boolean(default_value=False)
	loan = graphene.Field(LoanInput, description='Makes it a loan')
