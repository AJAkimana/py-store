"""
Turning due dates of recurring rules into transactions.

post_due_rules() runs daily (the `recurring_transactions` job). For every active rule it walks
each due date up to today, so a few days the server was down are caught up:
- a rule that requires confirmation gets a pending occurrence and moves on,
- any other rule gets a posted transaction (Store) for the date,
- a date that can't be posted (no exchange rate) is marked failed and the rule stops there,
  to be retried on the next run.

A transaction already recorded by hand for the same description and day is linked instead of
duplicated. An expense is linked to a budget automatically when an active budget of its owner
covers the day and plans an item named like the rule (or the rule's own item); its notes then
start with AUTO_LINK_PREFIX. With overlapping matches, the budget that started last wins.
"""
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import islice
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.budgets.alerts import check_budget_alerts
from apps.budgets.models import BudgetAllocation, BudgetStatus
from apps.budgets.owner import BudgetOwner
from apps.recurring import loans
from apps.recurring.models import (
	OccurrenceStatus, RecurringOccurrence, RecurringStatus, RecurringTransaction)
from apps.recurring.schedule import Schedule, next_due, occurrences
from apps.stores.models import Store
from d2dstore.logger import logger
from d2dstore.models import MoneyError


AUTO_LINK_PREFIX = '[Auto-linked]'


class PostingError(Exception):
	"""A due date that can't become a transaction; the message is meant for the user."""


@dataclass(frozen=True)
class Planned:
	"""What a due date should post, in the rule's currency."""
	amount: Decimal
	principal: Optional[Decimal] = None
	interest: Optional[Decimal] = None


@dataclass(frozen=True)
class ScheduledPayment:
	"""A due date and what it posts (or posted), in the rule's currency."""
	number: int  # 1 for the rule's first due date
	due_date: date
	payment: Decimal
	principal: Optional[Decimal] = None
	interest: Optional[Decimal] = None
	balance: Optional[Decimal] = None  # loans: still owed after this payment
	charge: Optional[Decimal] = None  # loans: extra charge on the balance
	status: Optional[str] = None  # an occurrence's status, MISSED, or None when still to come


@dataclass
class PostingSummary:
	posted: int = 0
	pending: int = 0
	failed: int = 0
	ended: int = 0
	errors: list[str] = field(default_factory=list)

	def add(self, other: 'PostingSummary') -> None:
		self.posted += other.posted
		self.pending += other.pending
		self.failed += other.failed
		self.ended += other.ended
		self.errors += other.errors


def _rounded(value: Decimal, places: int) -> Decimal:
	return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def loan_balance(rule: RecurringTransaction, before: Optional[date] = None) -> Decimal:
	"""What is still owed: the principal less the principal of posted payments (before a day)."""
	posted = rule.occurrences.filter(status=OccurrenceStatus.POSTED)
	if before is not None:
		posted = posted.filter(due_date__lt=before)
	paid = posted.aggregate(total=Sum('principal'))['total'] or Decimal(0)
	return rule.loan.principal - paid


def loan_payment(
		rule: RecurringTransaction, number: int, balance: Decimal, amount: Optional[Decimal] = None) -> Planned:
	"""Payment `number` of a loan when `balance` is still owed, recalculated over the payments
	left so earlier extra or changed payments reshape the rest. With `amount` (an override),
	only the split is worked out: interest on the balance first, the rest repays principal."""
	payment = rule.loan.plan(number, balance)[0]
	if amount is None:
		return Planned(payment.payment, payment.principal, payment.interest)
	# Interest first, then the extra charge, then principal
	interest = min(payment.interest, amount)
	charge = min(payment.charge, amount - interest)
	return Planned(amount, min(amount - interest - charge, balance), interest)


def _planned_loan_payment(rule: RecurringTransaction, due: date, amount: Optional[Decimal]) -> Planned:
	"""The payment due on `due`, from what is still owed before it."""
	dates = list(occurrences(rule.schedule(), until=due))
	if not dates or dates[-1] != due:
		raise PostingError(f'{due} is not a payment date of this loan.')
	balance = loan_balance(rule, before=due)
	if balance <= 0:
		raise PostingError('This loan is already repaid.')
	return loan_payment(rule, len(dates), balance, amount)


def planned_payment(rule: RecurringTransaction, due: date, amount: Optional[Decimal] = None) -> Planned:
	"""What `due` should post: `amount` when given, else the rule's amount, or for a loan its
	scheduled payment. Raises PostingError when a loan has no payment that day."""
	if rule.loan_terms():
		return _planned_loan_payment(rule, due, amount)
	return Planned(_rounded(Decimal(amount if amount is not None else rule.amount), rule.money_places()))


def _from_installment(due: date, installment: loans.Installment) -> ScheduledPayment:
	return ScheduledPayment(installment.number, due, installment.payment, installment.principal,
		installment.interest, installment.balance, installment.charge)


def scheduled_payments(
		schedule: Schedule,
		count: int,
		amount: Optional[Decimal] = None,
		plan: Optional[list[loans.Installment]] = None,
) -> list[ScheduledPayment]:
	"""The first `count` due dates of `schedule` with what each pays: the loan `plan`'s payments,
	or `amount` every time."""
	dates = islice(occurrences(schedule), max(count, 0))
	if plan is not None:
		return [_from_installment(due, installment) for due, installment in zip(dates, plan)]
	return [ScheduledPayment(number, due, amount) for number, due in enumerate(dates, 1)]


def upcoming_payments(rule: RecurringTransaction, count: int) -> list[ScheduledPayment]:
	"""The next `count` due dates from next_due and what they will post. A loan's are projected
	from what is still owed, assuming each is paid as planned."""
	if rule.next_due is None or count <= 0:
		return []
	schedule = rule.schedule()
	number = len(list(occurrences(schedule, until=rule.next_due)))
	dates = list(islice(occurrences(schedule, after=rule.next_due - timedelta(days=1)), count))
	terms = rule.loan_terms()
	if terms is None:
		amount = planned_payment(rule, rule.next_due).amount
		return [ScheduledPayment(number + offset, due, amount) for offset, due in enumerate(dates)]

	balance = loan_balance(rule, before=rule.next_due)
	if balance <= 0:
		return []
	plan = terms.plan(number, balance, schedule)
	return [_from_installment(due, installment) for due, installment in zip(dates, plan)]


def loan_totals(rule: RecurringTransaction) -> tuple[Decimal, Decimal]:
	"""(total repayment, total interest) of a loan: the posted payments plus the ones still to
	come, projected from what is still owed."""
	posted = rule.occurrences.filter(status=OccurrenceStatus.POSTED).aggregate(
		paid=Sum('amount'), interest=Sum('interest'))
	coming = upcoming_payments(rule, rule.loan.installments)
	repayment = (posted['paid'] or Decimal(0)) + sum((p.payment for p in coming), Decimal(0))
	interest = (posted['interest'] or Decimal(0)) + sum((p.interest or Decimal(0) for p in coming), Decimal(0))
	return repayment, interest


MISSED = 'missed'  # a past due date with nothing recorded


def _past_payment(rule: RecurringTransaction, number: int, due: date, balance: Decimal, occurrence) -> ScheduledPayment:
	"""A loan's due date before next_due: what was posted, or what was planned and not paid."""
	if occurrence is not None and occurrence.status == OccurrenceStatus.POSTED:
		principal, interest = occurrence.principal or Decimal(0), occurrence.interest or Decimal(0)
		charge = occurrence.amount - principal - interest
		return ScheduledPayment(
			number, due, occurrence.amount, principal, interest, balance - principal, charge, occurrence.status)
	status = occurrence.status if occurrence is not None else MISSED
	if status == OccurrenceStatus.SKIPPED or balance <= 0:
		zero = Decimal(0)
		return ScheduledPayment(number, due, zero, zero, zero, balance, zero, status)
	planned = loan_payment(rule, number, balance)
	return ScheduledPayment(
		number, due, planned.amount, planned.principal, planned.interest, balance,
		planned.amount - planned.principal - planned.interest, status)


def loan_payments(rule: RecurringTransaction) -> list[ScheduledPayment]:
	"""Every payment of a loan, in order: those before next_due as they were recorded (with
	their status; the balance only drops for posted ones), then the rest projected from what is
	still owed."""
	terms = rule.loan
	handled = {occurrence.due_date: occurrence for occurrence in rule.occurrences.all()}
	payments, balance = [], terms.principal
	for number, due in enumerate(islice(occurrences(rule.schedule()), terms.installments), 1):
		if rule.next_due is not None and due >= rule.next_due:
			break
		payment = _past_payment(rule, number, due, balance, handled.get(due))
		balance = payment.balance
		payments.append(payment)
	return payments + upcoming_payments(rule, terms.installments - len(payments))


def _matching_store(rule: RecurringTransaction, on: date, title: str) -> Optional[Store]:
	"""A transaction recorded by hand that this due date is, if any. Raises PostingError when it
	already belongs to another due date."""
	store = Store.objects.filter(user_id=rule.user_id, description=title, action_date=on).first()
	if store is None:
		return None
	if RecurringOccurrence.objects.filter(store=store).exists():
		raise PostingError(f'"{title}" on {on} is already linked to another recurring transaction.')
	return store


def auto_budget_link(
		rule: RecurringTransaction, on: date, title: Optional[str] = None) -> Optional[BudgetAllocation]:
	"""The planned item of an active budget this expense counts toward on `on`: the rule's own
	item when it has one, else an item named like the transaction (`title`, the rule's by
	default). None for income or no match."""
	if rule.is_inflow:
		return None
	name = (title or rule.description).strip()
	item_filter = Q(item_id=rule.item_id) if rule.item_id else Q(item__name__iexact=name)
	owner = BudgetOwner(user=rule.user)
	return BudgetAllocation.objects.filter(
		owner.filter('budget__'), item_filter,
		budget__status=BudgetStatus.ACTIVE, budget__start_date__lte=on, budget__end_date__gte=on,
	).select_related('budget', 'item').order_by('-budget__start_date', '-budget__created_at').first()


def _auto_link_note(allocation: BudgetAllocation, notes: str) -> str:
	note = f"{AUTO_LINK_PREFIX} {allocation.budget.name} / {allocation.item.name}"
	return f'{note}\n{notes}' if notes else note


def _new_store(
		rule: RecurringTransaction, on: date, amount: Decimal, rate: Optional[Decimal], title: str) -> Store:
	link = auto_budget_link(rule, on, title)
	store = Store(
		user_id=rule.user_id,
		household_id=rule.household_id,
		description=title,
		notes=_auto_link_note(link, rule.notes) if link else rule.notes,
		record_type=rule.record_type,
		is_inflow=rule.is_inflow,
		property_id=rule.property_id,
		action_date=on,
	)
	if link:
		store.budget_id, store.item_id = link.budget_id, link.item_id
	elif not rule.is_inflow:  # Income can't be linked to a budget item
		store.item_id = rule.item_id
	try:
		store.set_money(amount, rule.currency, rate, on)
	except MoneyError as error:
		raise PostingError(str(error)) from error
	store.save()
	return store


def post_occurrence(
		occurrence: RecurringOccurrence,
		amount: Optional[Decimal] = None,
		on: Optional[date] = None,
		rate: Optional[Decimal] = None,
		title: Optional[str] = None,
		check_alerts: bool = True,
) -> RecurringOccurrence:
	"""
	Record a due date as a transaction: on `on` (the due date by default), for `amount` (the
	occurrence's override or the planned amount by default), converted at `rate` (that day's
	rate by default, or the one previewed for a back-filled date), titled `title` (the rule's
	by default; the rule keeps its own). `check_alerts=False` leaves budget alerts to the caller,
	eg: to check each budget once after filling many dates. Raises PostingError, leaving nothing
	saved, when it can't be.
	"""
	rule = occurrence.rule
	if occurrence.status == OccurrenceStatus.POSTED:
		raise PostingError(f'{occurrence.due_date} is already posted.')
	on = on or occurrence.due_date
	title = (title or '').strip() or rule.description
	rate = rate if rate is not None else occurrence.rate
	planned = planned_payment(rule, occurrence.due_date, amount if amount is not None else occurrence.amount)

	with transaction.atomic():
		store = _matching_store(rule, on, title) or _new_store(rule, on, planned.amount, rate, title)
		occurrence.store = store
		occurrence.amount = planned.amount
		occurrence.principal = planned.principal
		occurrence.interest = planned.interest
		occurrence.status = OccurrenceStatus.POSTED
		occurrence.error = ''
		occurrence.updated_at = timezone.now()
		occurrence.save()
	if check_alerts:
		check_budget_alerts(store.budget_id)
	return occurrence


def skip_occurrence(occurrence: RecurringOccurrence) -> RecurringOccurrence:
	"""Mark a due date as not happening; nothing is recorded for it."""
	if occurrence.status == OccurrenceStatus.POSTED:
		raise PostingError(f'{occurrence.due_date} is already posted; delete its transaction instead.')
	occurrence.status = OccurrenceStatus.SKIPPED
	occurrence.error = ''
	occurrence.updated_at = timezone.now()
	occurrence.save()
	return occurrence


def _is_repaid(rule: RecurringTransaction) -> bool:
	return rule.loan_terms() is not None and loan_balance(rule) <= 0


def _advance(rule: RecurringTransaction, after: Optional[date]) -> bool:
	"""Move the rule to its first due date after `after` (its very first without it); True
	when it has none left and ended."""
	rule.next_due = None if _is_repaid(rule) else next_due(rule.schedule(), after=after)
	if rule.next_due is None:
		rule.status = RecurringStatus.ENDED
		return True
	return False


def _handle_due(rule: RecurringTransaction, due: date, summary: PostingSummary) -> bool:
	"""Deal with one due date; False when the rule must stop here and retry later."""
	occurrence, _ = RecurringOccurrence.objects.get_or_create(rule=rule, due_date=due)
	if occurrence.status in (OccurrenceStatus.POSTED, OccurrenceStatus.SKIPPED):
		return True
	if rule.requires_confirmation:
		if occurrence.status != OccurrenceStatus.PENDING:
			occurrence.status = OccurrenceStatus.PENDING
			occurrence.save(update_fields=['status', 'updated_at'])
		summary.pending += 1
		return True
	try:
		post_occurrence(occurrence)
	except PostingError as error:
		occurrence.status = OccurrenceStatus.FAILED
		occurrence.error = str(error)
		occurrence.save(update_fields=['status', 'error', 'updated_at'])
		rule.last_error = f'{due}: {error}'
		summary.failed += 1
		summary.errors.append(f'{rule.description} ({rule.id}) {due}: {error}')
		return False
	summary.posted += 1
	return True


def post_due_rule(rule_id, today: Optional[date] = None) -> PostingSummary:
	"""Post or queue every due date of one rule up to `today`."""
	today = today or timezone.localdate()
	summary = PostingSummary()
	with transaction.atomic():
		rule = RecurringTransaction.objects.select_for_update().get(id=rule_id)
		if rule.status != RecurringStatus.ACTIVE:
			return summary
		rule.last_error = ''
		if rule.next_due is None and _advance(rule, after=None):
			summary.ended += 1
		while rule.status == RecurringStatus.ACTIVE and rule.next_due and rule.next_due <= today:
			if _is_repaid(rule):
				# Repaid early by a confirmed or edited payment
				rule.next_due, rule.status = None, RecurringStatus.ENDED
				summary.ended += 1
				break
			if not _handle_due(rule, rule.next_due, summary):
				break
			if _advance(rule, after=rule.next_due):
				summary.ended += 1
		rule.updated_at = timezone.now()
		rule.save(update_fields=['next_due', 'status', 'last_error', 'updated_at'])
	return summary


def due_rules(today: date):
	return RecurringTransaction.objects.filter(status=RecurringStatus.ACTIVE).exclude(next_due__gt=today)


def post_due_rules(today: Optional[date] = None) -> PostingSummary:
	"""Post or queue every due date of every active rule up to `today`. One rule failing never
	stops the others."""
	today = today or timezone.localdate()
	summary = PostingSummary()
	for rule_id in due_rules(today).values_list('id', flat=True):
		try:
			summary.add(post_due_rule(rule_id, today))
		except Exception as error:  # pylint: disable=broad-exception-caught  # reported in the summary
			logger.exception('Recurring transaction %s could not be posted', rule_id)
			summary.failed += 1
			summary.errors.append(f'{rule_id}: {error}')
	return summary
