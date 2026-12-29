"""
Creating, changing and stopping recurring rules for the GraphQL API. Errors are GraphQLErrors
with messages meant for the user.

A rule only acts from today on: creating, changing or resuming one never posts past due dates
(back-filling them is a separate, previewed action). Changes apply to the due dates still to
come; posted transactions are left as they are.
"""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from graphql import GraphQLError

from app_utils.constants import STORE_CHOICES
from apps.budgets.owner import BudgetOwner
from apps.budgets.services import validate_item_usable
from apps.household_members.helpers import get_user_household
from apps.properties.models import Property
from apps.recurring import backfill, loans
from apps.recurring.models import (
	Frequency, LoanMethod, LoanTerms, OccurrenceStatus, RecurringKind, RecurringOccurrence,
	RecurringStatus, RecurringTransaction)
from apps.recurring.posting import PostingError, post_occurrence, skip_occurrence
from apps.recurring.schedule import Schedule, next_due, occurrences
from apps.users.currencies import base_currency_for, find_currency
from apps.users.models import Currency
from d2dstore.models import MoneyError

MAX_INTERVAL = 120


def owned_rules(user):
	return RecurringTransaction.objects.filter(user=user)


def get_owned_rule(user, rule_id) -> RecurringTransaction:
	rule = owned_rules(user).filter(id=rule_id).select_related('currency').first()
	if rule is None:
		raise GraphQLError('Recurring transaction not found')
	return rule


def get_owned_occurrence(user, occurrence_id) -> RecurringOccurrence:
	occurrence = RecurringOccurrence.objects.filter(
		id=occurrence_id, rule__user=user, rule__deleted_at__isnull=True).select_related('rule').first()
	if occurrence is None:
		raise GraphQLError('Due date not found')
	return occurrence


def to_decimal(value, label: str, allow_zero: bool = False) -> Decimal:
	try:
		number = Decimal(str(value))
	except (InvalidOperation, TypeError, ValueError):
		raise GraphQLError(f'Invalid {label}') from None
	if not number.is_finite() or number < 0:
		raise GraphQLError(f'Invalid {label}')
	if number == 0 and not allow_zero:
		raise GraphQLError(f'The {label} must be more than 0')
	return number


def _text(value, label: str, max_length: Optional[int] = None, required: bool = True) -> str:
	text = (value or '').strip()
	if required and not text:
		raise GraphQLError(f"The {label} can't be empty")
	if max_length and len(text) > max_length:
		raise GraphQLError(f'The {label} must be at most {max_length} characters')
	return text


def _choice(value, choices, label: str, default: str) -> str:
	value = value or default
	if value not in choices:
		raise GraphQLError(f'Invalid {label}: {value}')
	return value


def _rule_currency(user, household_id, code) -> Currency:
	if not code:
		return base_currency_for(user_id=user.id, household_id=household_id)
	try:
		return find_currency(code)
	except MoneyError as error:
		raise GraphQLError(str(error)) from error


def build_schedule(data: dict[str, Any], count: Optional[int] = None) -> Schedule:
	"""A Schedule from input fields, checked; anchors default to the start date."""
	start = data.get('start_date')
	if not isinstance(start, date):
		raise GraphQLError('Choose a start date')
	end = data.get('end_date')
	if end and end < start:
		raise GraphQLError("The end date can't be before the start date")
	frequency = _choice(data.get('frequency'), Frequency.values, 'frequency', Frequency.MONTHLY)
	interval = data.get('interval') or 1
	if not 1 <= interval <= MAX_INTERVAL:
		raise GraphQLError(f'Repeat every 1 to {MAX_INTERVAL} periods')
	anchor_day = data.get('anchor_day') or start.day
	if not 1 <= anchor_day <= 31:
		raise GraphQLError('The day of the month must be from 1 to 31')
	anchor_month = None
	if frequency == Frequency.YEARLY:
		anchor_month = data.get('anchor_month') or start.month
		if not 1 <= anchor_month <= 12:
			raise GraphQLError('The month must be from 1 to 12')
	return Schedule(frequency, interval, anchor_day, anchor_month, start, end, count)


def _optional_decimal(value, label: str) -> Optional[Decimal]:
	return None if value in (None, '') else to_decimal(value, label)


def loan_fields(loan: dict[str, Any]) -> dict[str, Any]:
	"""The LoanTerms fields of loan input, checked."""
	installments = loan.get('installments') or 0
	if installments < 1:
		raise GraphQLError('A loan needs at least 1 instalment')
	method = _choice(loan.get('method'), LoanMethod.values, 'loan method', LoanMethod.FIXED)
	level_payment = _optional_decimal(loan.get('level_payment'), 'lender payment')
	return {
		'principal': to_decimal(loan.get('principal'), 'loan amount'),
		'annual_rate': to_decimal(loan.get('annual_rate') or 0, 'interest rate', allow_zero=True),
		'installments': installments,
		'method': method,
		'disbursed_on': loan.get('disbursed_on') or None,
		'fee_rate': to_decimal(loan.get('fee_rate') or 0, 'fee rate', allow_zero=True),
		'fee_tax': to_decimal(loan.get('fee_tax') or 0, 'tax on the fee', allow_zero=True),
		'level_payment': level_payment if method in loans.LEVEL_METHODS else None,
	}


def loan_plan(loan: dict[str, Any], schedule: Schedule, places: int) -> list[loans.Installment]:
	"""The repayment schedule of loan input, checked."""
	terms = LoanTerms(**loan_fields(loan))
	if terms.disbursed_on and terms.disbursed_on > schedule.start:
		raise GraphQLError('The money must be received on or before the first payment')
	try:
		return terms.plan(schedule=schedule, places=places)
	except ValueError as error:
		raise GraphQLError(str(error)) from error


def _validate_links(user, rule: RecurringTransaction, data: dict[str, Any]) -> None:
	item_id, property_id = data.get('item_id'), data.get('property_id')
	if item_id and rule.is_inflow:
		raise GraphQLError("An income can't be linked to a budget item")
	if item_id:
		validate_item_usable(BudgetOwner(user=user), item_id)
	if property_id and not Property.objects.filter(id=property_id, owner=user).exists():
		raise GraphQLError('Invalid asset')
	rule.item_id = item_id or None
	rule.property_id = property_id or None


def reschedule(rule: RecurringTransaction, today: Optional[date] = None, from_today: bool = False) -> None:
	"""Point next_due at the next due date still to handle: never before today (or before a due
	date that failed and waits for a retry, unless `from_today`), never at or before a date
	already handled. Ends the rule when it has none left."""
	today = today or timezone.localdate()
	earliest = today
	if rule.next_due and not from_today:
		earliest = min(rule.next_due, today)
	after = earliest - timedelta(days=1)
	if rule.pk:
		handled = rule.occurrences.exclude(status=OccurrenceStatus.FAILED).aggregate(
			last=Max('due_date'))['last']
		if handled and handled > after:
			after = handled
	rule.next_due = next_due(rule.schedule(), after=after)
	if rule.next_due is None:
		rule.status = RecurringStatus.ENDED
	elif rule.status == RecurringStatus.ENDED:
		rule.status = RecurringStatus.ACTIVE


def save_rule(user, data: dict[str, Any], rule: Optional[RecurringTransaction] = None) -> RecurringTransaction:
	"""Create a rule (no `rule`) or change one from input fields."""
	rule = rule or RecurringTransaction(user=user, created_by=user)
	household = get_user_household(user, data.get('household_id'))
	rule.household = household
	rule.description = _text(data.get('description'), 'description', max_length=200)
	rule.notes = _text(data.get('notes'), 'notes', required=False)
	rule.is_inflow = bool(data.get('is_inflow'))
	rule.record_type = _choice(
		data.get('record_type'), [value for value, _ in STORE_CHOICES], 'record type', 'use')
	rule.requires_confirmation = bool(data.get('requires_confirmation'))
	_validate_links(user, rule, data)
	rule.currency = _rule_currency(user, household.id, data.get('currency'))

	loan = data.get('loan')
	kind = RecurringKind.LOAN if loan else data.get('kind')
	rule.kind = _choice(kind, RecurringKind.values, 'kind', RecurringKind.OTHER)
	if rule.kind == RecurringKind.LOAN and not loan:
		raise GraphQLError('Fill in the loan details')

	count = loan.get('installments') if loan else None
	schedule = build_schedule(data, count)
	rule.frequency, rule.interval = schedule.frequency, schedule.interval
	rule.anchor_day, rule.anchor_month = schedule.anchor_day, schedule.anchor_month
	rule.start_date, rule.end_date = schedule.start, schedule.end

	plan = loan_plan(loan, schedule, rule.currency.minor_unit) if loan else None
	# A loan's amount is its first payment; the schedule gives the others
	rule.amount = plan[0].payment if plan else to_decimal(data.get('amount'), 'amount')

	with transaction.atomic():
		rule.save()
		if loan:
			LoanTerms.objects.update_or_create(rule=rule, defaults=loan_fields(loan))
		else:
			LoanTerms.objects.filter(rule=rule).delete()
		rule = RecurringTransaction.objects.get(pk=rule.pk)
		reschedule(rule)
		rule.save()
	return rule


def pause_rule(rule: RecurringTransaction) -> RecurringTransaction:
	if rule.status == RecurringStatus.ENDED:
		raise GraphQLError('This recurring transaction has ended')
	rule.status = RecurringStatus.PAUSED
	rule.save(update_fields=['status', 'updated_at'])
	return rule


def _skip_missed(rule: RecurringTransaction, today: date) -> None:
	"""Record the due dates missed while paused as skipped, so they show in the history and
	aren't offered as past dates to fill."""
	if rule.next_due is None or rule.next_due >= today:
		return
	handled = set(rule.occurrences.values_list('due_date', flat=True))
	after = rule.next_due - timedelta(days=1)
	missed = [due for due in occurrences(rule.schedule(), until=today - timedelta(days=1), after=after)
		if due not in handled]
	RecurringOccurrence.objects.bulk_create(
		[RecurringOccurrence(rule=rule, due_date=due, status=OccurrenceStatus.SKIPPED) for due in missed],
		ignore_conflicts=True)


def resume_rule(rule: RecurringTransaction) -> RecurringTransaction:
	"""Start again from today: due dates missed while paused are recorded as skipped."""
	if rule.status != RecurringStatus.PAUSED:
		raise GraphQLError('This recurring transaction is not paused')
	_skip_missed(rule, timezone.localdate())
	rule.status = RecurringStatus.ACTIVE
	reschedule(rule, from_today=True)
	rule.last_error = ''
	rule.save(update_fields=['status', 'next_due', 'last_error', 'updated_at'])
	return rule


def delete_rule(rule: RecurringTransaction, delete_transactions: bool = False) -> int:
	"""Delete a rule; its posted transactions stay unless `delete_transactions`. Returns how
	many transactions were deleted."""
	deleted = 0
	with transaction.atomic():
		if delete_transactions:
			posted = rule.occurrences.filter(status=OccurrenceStatus.POSTED, store__isnull=False)
			for occurrence in posted.select_related('store'):
				occurrence.store.delete()
				deleted += 1
		rule.delete()
	return deleted


def confirm_occurrence(
		occurrence: RecurringOccurrence,
		amount=None,
		on: Optional[date] = None,
		rate=None,
		description: Optional[str] = None,
) -> RecurringOccurrence:
	"""Post a due date that waits for confirmation, or retry one that failed, optionally with
	another amount, day, exchange rate or title (for this transaction only)."""
	if occurrence.status not in (OccurrenceStatus.PENDING, OccurrenceStatus.FAILED):
		raise GraphQLError(f'{occurrence.due_date} is already {occurrence.get_status_display().lower()}')
	amount = to_decimal(amount, 'amount') if amount is not None else None
	rate = to_decimal(rate, 'exchange rate') if rate is not None else None
	title = _text(description, 'title', max_length=200) if description is not None else None
	try:
		return post_occurrence(occurrence, amount=amount, on=on, rate=rate, title=title)
	except PostingError as error:
		raise GraphQLError(str(error)) from error


def skip(occurrence: RecurringOccurrence) -> RecurringOccurrence:
	try:
		return skip_occurrence(occurrence)
	except PostingError as error:
		raise GraphQLError(str(error)) from error


def _choices(rows) -> dict[date, 'backfill.RowChoice']:
	"""The user's choices per offered date, from BackfillRowInput rows."""
	choices = {}
	for row in rows or []:
		amount = to_decimal(row.get('amount'), 'amount') if row.get('amount') is not None else None
		rate = to_decimal(row.get('rate'), 'exchange rate') if row.get('rate') is not None else None
		include = row.get('include') is not False
		choices[row['due_date']] = backfill.RowChoice(include=include, amount=amount, rate=rate)
	return choices


def backfill_preview(rule: RecurringTransaction, rows=None) -> 'backfill.Preview':
	try:
		return backfill.preview(rule, _choices(rows))
	except backfill.BackfillError as error:
		raise GraphQLError(str(error)) from error


def fill_past(user, rule: RecurringTransaction, token: str, rows=None) -> 'backfill.FillResult':
	try:
		return backfill.fill(rule, token, _choices(rows), user=user)
	except backfill.BackfillError as error:
		raise GraphQLError(str(error)) from error


def decline_past(rule: RecurringTransaction) -> int:
	count = backfill.decline(rule)
	if not count:
		raise GraphQLError('There are no past due dates to decline')
	return count
