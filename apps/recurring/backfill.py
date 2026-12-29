"""
Filling in the past due dates of a rule, once.

Creating a rule never records the past. The due dates before it started acting (before today,
or before a due date still waiting for a retry) that have no occurrence yet are *offered*:
- preview() lists them with their amounts, the exchange rate of each day (one series request
  per currency), the budget each would be linked to and whether a transaction recorded by hand
  would be linked instead. It signs the dates and rates into a token.
- fill() checks the token and, in one insert, queues the ticked dates and marks the others
  skipped. Up to SYNC_LIMIT dates are then recorded at once, more by the recurring_backfill job,
  which holds budget alerts back and checks each budget once at the end.
- decline() marks every offered date skipped.

Either way the decision is final for those dates: they all have an occurrence afterwards, so
only dates uncovered later (eg: an earlier start date) are offered again.
"""
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterator, Optional

from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.budgets.alerts import check_budget_alerts
from apps.recurring.models import OccurrenceStatus, RecurringOccurrence, RecurringTransaction
from apps.recurring.posting import (
	Planned, PostingError, PostingSummary, auto_budget_link, loan_payment, post_occurrence)
from apps.recurring.schedule import occurrences
from apps.stores.models import Store
from apps.users.currencies import base_currency_for
from apps.users.exchange_rates import get_rates
from apps.users.models import Currency

SYNC_LIMIT = 6  # Fills up to this many dates at once; more in the background
MAX_DATES = 1200
TOKEN_SALT = 'apps.recurring.backfill'
TOKEN_MAX_AGE = 30 * 60  # seconds a preview can be confirmed for

NEW = 'new'
EXISTING = 'existing'  # a transaction recorded by hand: it will be linked
TAKEN = 'taken'  # a transaction already linked to another recurring transaction
NO_RATE = 'no_rate'
REPAID = 'repaid'  # a loan already repaid by then
SKIPPED = 'skipped'
CAN_FILL = (NEW, EXISTING, NO_RATE)


class BackfillError(Exception):
	"""A fill that can't be done; the message is meant for the user."""


@dataclass(frozen=True)
class RowChoice:
	"""What the user chose for one offered date."""
	include: bool = True
	amount: Optional[Decimal] = None  # in the rule's currency
	rate: Optional[Decimal] = None  # units of the base currency per 1 of the rule's currency


@dataclass
class PreviewRow:
	due_date: date
	status: str
	include: bool
	amount: Optional[Decimal] = None
	principal: Optional[Decimal] = None
	interest: Optional[Decimal] = None
	balance: Optional[Decimal] = None  # loans: still owed after this payment
	rate: Optional[Decimal] = None
	rate_date: Optional[date] = None  # the day the rate was published
	base_amount: Optional[Decimal] = None
	budget_name: str = ''
	item_name: str = ''


@dataclass
class Preview:
	currency: Currency
	base: Currency
	token: str = ''
	rows: list[PreviewRow] = field(default_factory=list)

	@property
	def included(self) -> list[PreviewRow]:
		return [row for row in self.rows if row.include]

	@property
	def total(self) -> Decimal:
		return sum((row.amount or Decimal(0) for row in self.included), Decimal(0))

	@property
	def base_total(self) -> Decimal:
		return sum((row.base_amount or Decimal(0) for row in self.included), Decimal(0))


@dataclass
class FillResult:
	queued: int
	skipped: int
	in_background: bool


def _rounded(value: Decimal, places: int) -> Decimal:
	return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def past_cutoff(rule: RecurringTransaction, today: Optional[date] = None) -> date:
	"""The first day the daily job handles itself: today, or an earlier due date waiting for a
	retry. Due dates before it are the past."""
	today = today or timezone.localdate()
	return min(rule.next_due, today) if rule.next_due else today


def offered_dates(rule: RecurringTransaction, today: Optional[date] = None) -> list[date]:
	"""The past due dates of a rule that have no occurrence yet, oldest first."""
	until = past_cutoff(rule, today) - timedelta(days=1)
	if until < rule.start_date:
		return []
	handled = set(rule.occurrences.values_list('due_date', flat=True))
	return [due for due in occurrences(rule.schedule(), until=until) if due not in handled]


def _fingerprint(rule: RecurringTransaction) -> str:
	"""What a preview depends on: changing any of it makes the preview's token stale."""
	terms = rule.loan_terms()
	loan = [
		str(terms.principal), str(terms.annual_rate), terms.installments, terms.method, str(terms.disbursed_on),
		str(terms.fee_rate), str(terms.fee_tax), str(terms.level_payment),
	] if terms else None
	return json.dumps([
		rule.description, str(rule.amount), str(rule.currency_id), rule.frequency, rule.interval,
		rule.anchor_day, rule.anchor_month, str(rule.start_date), str(rule.end_date),
		str(rule.item_id), rule.is_inflow, loan,
	])


def _fetch_rates(rule: RecurringTransaction, base: Currency, dates: list[date]) -> dict[date, tuple]:
	"""{due date: (rate, published day)}; a day without a rate is left out."""
	if rule.currency_id == base.id:
		return {due: (Decimal(1), due) for due in dates}
	try:
		found = get_rates(rule.currency.code, base.code, dates[0], dates[-1])
	except ValueError as error:
		raise BackfillError(str(error)) from error
	return {due: (found[due].rate, found[due].date) for due in dates if due in found}


def _existing_stores(rule: RecurringTransaction, dates: list[date]) -> dict[date, bool]:
	"""{day: whether it is already linked to a recurring transaction} for transactions recorded
	with the rule's title on offered dates."""
	stores = list(Store.objects.filter(
		user_id=rule.user_id, description=rule.description, action_date__in=dates))
	linked = set(RecurringOccurrence.objects.filter(store__in=stores).values_list('store_id', flat=True))
	return {store.action_date: store.id in linked for store in stores}


def _row_status(due: date, existing: dict[date, bool], rate) -> str:
	if due in existing:
		return TAKEN if existing[due] else EXISTING
	return NEW if rate is not None else NO_RATE


class _LoanState:
	"""The balance of a loan as the offered dates are walked in order."""

	def __init__(self, rule: RecurringTransaction):
		self.rule = rule
		self.terms = rule.loan_terms()
		self.balance = self.terms.principal if self.terms else Decimal(0)
		self.posted = {}
		if self.terms:
			posted = rule.occurrences.filter(status=OccurrenceStatus.POSTED)
			self.posted = dict(posted.values_list('due_date', 'principal'))

	def plan(self, number: int, amount: Optional[Decimal]) -> Optional[Planned]:
		"""The payment `number` would make, or None once the loan is repaid."""
		if self.balance <= 0:
			return None
		planned = loan_payment(self.rule, number, self.balance, amount)
		self.balance -= planned.principal
		return planned


def _plan(rule: RecurringTransaction, loan: _LoanState, number: int, choice: RowChoice) -> Optional[Planned]:
	if loan.terms:
		return loan.plan(number, choice.amount)
	amount = choice.amount if choice.amount is not None else rule.amount
	return Planned(_rounded(Decimal(amount), rule.money_places()))


def _rows(
		rule: RecurringTransaction,
		dates: list[date],
		rates: dict[date, tuple],
		choices: dict[date, RowChoice],
		base: Currency,
) -> Iterator[PreviewRow]:
	offered = set(dates)
	existing = _existing_stores(rule, dates)
	loan = _LoanState(rule)
	for number, due in enumerate(occurrences(rule.schedule(), until=dates[-1]), 1):
		if due in loan.posted:
			loan.balance -= loan.posted[due] or Decimal(0)
		if due not in offered:
			continue
		choice = choices.get(due, RowChoice())
		rate, rate_date = (choice.rate, due) if choice.rate is not None else rates.get(due, (None, None))
		status = _row_status(due, existing, rate)
		if not choice.include or status == TAKEN:
			yield PreviewRow(due, status if status == TAKEN else SKIPPED, include=False)
			continue
		planned = _plan(rule, loan, number, choice)
		if planned is None:
			yield PreviewRow(due, REPAID, include=False)
			continue
		base_amount = _rounded(planned.amount * rate, base.minor_unit) if rate is not None else None
		link = auto_budget_link(rule, due) if status != EXISTING else None
		yield PreviewRow(
			due, status, include=True, amount=planned.amount, principal=planned.principal,
			interest=planned.interest, balance=loan.balance if loan.terms else None, rate=rate,
			rate_date=rate_date, base_amount=base_amount,
			budget_name=link.budget.name if link else '', item_name=link.item.name if link else '')


def preview(
		rule: RecurringTransaction,
		choices: Optional[dict[date, RowChoice]] = None,
		today: Optional[date] = None,
		rates: Optional[dict[date, tuple]] = None,
) -> Preview:
	"""What filling the offered dates would record, with the user's `choices` applied."""
	base = base_currency_for(user_id=rule.user_id, household_id=rule.household_id)
	result = Preview(currency=rule.currency, base=base)
	dates = offered_dates(rule, today)
	if not dates:
		return result
	if len(dates) > MAX_DATES:
		raise BackfillError(f'There are more than {MAX_DATES} past due dates; choose a later start date.')
	rates = rates if rates is not None else _fetch_rates(rule, base, dates)
	result.rows = list(_rows(rule, dates, rates, choices or {}, base))
	result.token = signing.dumps({
		'rule': str(rule.id),
		'fingerprint': _fingerprint(rule),
		'dates': [due.isoformat() for due in dates],
		'rates': {due.isoformat(): [str(rate), str(day)] for due, (rate, day) in rates.items()},
	}, salt=TOKEN_SALT)
	return result


def _signed_rates(rule: RecurringTransaction, token: str, dates: list[date]) -> dict[date, tuple]:
	"""The rates a preview signed, after checking it still matches the rule and its dates."""
	try:
		data = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
	except signing.SignatureExpired as error:
		raise BackfillError('The preview expired; review the past dates again.') from error
	except signing.BadSignature as error:
		raise BackfillError('Invalid preview; review the past dates again.') from error
	if data.get('rule') != str(rule.id) or data.get('fingerprint') != _fingerprint(rule):
		raise BackfillError('The recurring transaction changed since the preview; review it again.')
	if data.get('dates') != [due.isoformat() for due in dates]:
		raise BackfillError('The past due dates changed since the preview; review them again.')
	return {
		date.fromisoformat(due): (Decimal(rate), date.fromisoformat(day))
		for due, (rate, day) in data.get('rates', {}).items()
	}


def _occurrence(rule: RecurringTransaction, row: PreviewRow) -> RecurringOccurrence:
	if row.include:
		return RecurringOccurrence(rule=rule, due_date=row.due_date, status=OccurrenceStatus.QUEUED,
			amount=row.amount, rate=row.rate, is_backfill=True)
	return RecurringOccurrence(
		rule=rule, due_date=row.due_date, status=OccurrenceStatus.SKIPPED, is_backfill=True)


def fill(
		rule: RecurringTransaction,
		token: str,
		choices: Optional[dict[date, RowChoice]] = None,
		user=None,
		today: Optional[date] = None,
		run_now: Optional[bool] = None,
) -> FillResult:
	"""Queue the ticked offered dates and skip the others, as previewed with `token`. Small
	fills (or `run_now`) are recorded at once, others by the recurring_backfill job."""
	dates = offered_dates(rule, today)
	if not dates:
		raise BackfillError('There are no past due dates to fill.')
	rates = _signed_rates(rule, token, dates)
	rows = preview(rule, choices, today, rates=rates).rows
	missing = [row.due_date for row in rows if row.include and row.status == NO_RATE]
	if missing:
		raise BackfillError(f'Enter the exchange rate of {missing[0]} or untick it.')

	try:
		with transaction.atomic():
			RecurringTransaction.objects.select_for_update().filter(id=rule.id).first()
			RecurringOccurrence.objects.bulk_create([_occurrence(rule, row) for row in rows])
	except IntegrityError as error:
		raise BackfillError('Some of these dates were filled meanwhile; review them again.') from error

	queued = sum(1 for row in rows if row.include)
	in_background = queued > SYNC_LIMIT if run_now is None else not run_now
	if queued and in_background:
		_start_background(user)
	elif queued:
		fill_queued([rule.id])
	return FillResult(queued=queued, skipped=len(rows) - queued, in_background=bool(queued and in_background))


def decline(rule: RecurringTransaction, today: Optional[date] = None) -> int:
	"""Mark every offered date skipped; returns how many."""
	dates = offered_dates(rule, today)
	RecurringOccurrence.objects.bulk_create([
		RecurringOccurrence(rule=rule, due_date=due, status=OccurrenceStatus.SKIPPED, is_backfill=True)
		for due in dates
	], ignore_conflicts=True)
	return len(dates)


def _start_background(user) -> None:
	from apps.manage_system.jobs import start_job  # pylint: disable=import-outside-toplevel  # jobs import this module

	try:
		start_job('recurring_backfill', user)
	except ValueError:
		pass  # Already running: it fills whatever is queued until nothing is left


def _post_queued(occurrence_id, summary: PostingSummary, budgets: set) -> None:
	with transaction.atomic():
		occurrence = RecurringOccurrence.objects.select_for_update().filter(
			id=occurrence_id, status=OccurrenceStatus.QUEUED).select_related('rule', 'rule__currency').first()
		if occurrence is None:
			return  # Filled meanwhile by another run
		try:
			post_occurrence(occurrence, check_alerts=False)
		except PostingError as error:
			occurrence.status = OccurrenceStatus.FAILED
			occurrence.error = str(error)
			occurrence.save(update_fields=['status', 'error', 'updated_at'])
			summary.failed += 1
			summary.errors.append(f'{occurrence.rule.description} {occurrence.due_date}: {error}')
			return
	summary.posted += 1
	budgets.add(occurrence.store.budget_id)


def fill_queued(rule_ids: Optional[list] = None) -> PostingSummary:
	"""Record the queued dates (of `rule_ids`, or all), oldest first so loan balances add up,
	then check each budget they touched once."""
	summary = PostingSummary()
	budgets: set = set()
	queue = RecurringOccurrence.objects.filter(status=OccurrenceStatus.QUEUED, rule__deleted_at__isnull=True)
	if rule_ids is not None:
		queue = queue.filter(rule_id__in=rule_ids)
	# Loop: dates queued while this ran are filled too
	seen: set = set()
	while True:
		ids = [pk for pk in queue.order_by('rule_id', 'due_date').values_list('id', flat=True)[:500]
			if pk not in seen]
		if not ids:
			break
		seen.update(ids)
		for occurrence_id in ids:
			_post_queued(occurrence_id, summary, budgets)
	check_budget_alerts(*budgets)
	return summary


def retry_failed() -> int:
	"""Queue the back-filled dates that failed again; returns how many."""
	return RecurringOccurrence.objects.filter(
		is_backfill=True, status=OccurrenceStatus.FAILED, rule__deleted_at__isnull=True,
	).update(status=OccurrenceStatus.QUEUED, updated_at=timezone.now())
