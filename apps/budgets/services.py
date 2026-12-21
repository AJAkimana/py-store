"""
Budget rules and spending calculations.

Budgets of one owner may overlap (eg: a monthly budget next to a house-building budget),
so a transaction says which budget it belongs to: `Store.budget` plus `Store.item`.
Spending is never stored; it is the sum of the expenses linked to a budget.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import List, Optional

from django.db.models import DecimalField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Cast, Coalesce
from graphql import GraphQLError

from app_utils.poxies.currency_proxy import round_money
from apps.budgets.models import Budget, BudgetAllocation, BudgetItem, BudgetStatus
from apps.budgets.owner import BudgetOwner
from apps.stores.models import Store
from apps.users.exchange_rates import RateUnavailable, get_rate
from d2dstore.models import MONEY_DECIMAL_PLACES, MONEY_MAX_DIGITS

MONEY = DecimalField(max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES)
ZERO = Value(Decimal('0'), output_field=MONEY)


def owner_of(budget: Budget) -> BudgetOwner:
	if budget.user_id:
		return BudgetOwner(user=budget.user)
	return BudgetOwner(household=budget.household)


def budget_expenses(budget: Budget):
	"""Expenses linked to the budget."""
	return Store.objects.filter(budget=budget, is_inflow=False)


def _total(queryset) -> Decimal:
	return Decimal(str(queryset.aggregate(total=Sum('amount'))['total'] or 0))


def allocations_with_spending(budget: Budget):
	"""The budget's allocations annotated with `spent` and `remaining`."""
	spent = (
		budget_expenses(budget)
		.filter(item=OuterRef('item'))
		.values('item')
		.annotate(total=Sum('amount'))
		.values('total')
	)
	spent_value = Coalesce(Cast(Subquery(spent), MONEY), ZERO)
	return (
		BudgetAllocation.objects.filter(budget=budget)
		.select_related('item')
		.annotate(spent=spent_value)
		.annotate(remaining=Cast('amount', MONEY) - spent_value)
	)


def budget_totals(budget: Budget) -> dict:
	"""allocated / spent / remaining for a budget, plus `unbudgeted`: the owner's expenses
	within the period that aren't linked to any budget."""
	allocated = budget.allocations.aggregate(total=Sum('amount'))['total'] or Decimal('0')
	spent = _total(budget_expenses(budget))
	unbudgeted = _total(Store.objects.filter(
		owner_of(budget).store_filter(),
		is_inflow=False,
		budget__isnull=True,
		action_date__range=(budget.start_date, budget.end_date),
	))
	return {
		'allocated': allocated,
		'spent': spent,
		'remaining': allocated - spent,
		'unbudgeted': unbudgeted,
	}


def active_budgets(owner: BudgetOwner, on: date = None):
	"""The owner's active budgets covering a date (today by default); they may overlap."""
	on = on or date.today()
	return Budget.objects.filter(
		owner.filter(), status=BudgetStatus.ACTIVE, start_date__lte=on, end_date__gte=on,
	).order_by('end_date', 'name')


ALLOWED_TRANSITIONS = {
	BudgetStatus.DRAFT: {BudgetStatus.ACTIVE},
	BudgetStatus.ACTIVE: {BudgetStatus.DRAFT, BudgetStatus.CLOSED},
	BudgetStatus.CLOSED: {BudgetStatus.ACTIVE},
}


def validate_budget(budget: Budget):
	"""Rules checked whenever a budget is saved."""
	if not budget.name or not budget.name.strip():
		raise GraphQLError("The budget name can't be empty")
	if budget.end_date < budget.start_date:
		raise GraphQLError('The end date must be on or after the start date')
	duplicate = Budget.objects.filter(
		owner_of(budget).filter(), name__iexact=budget.name.strip()).exclude(id=budget.id)
	if duplicate.exists():
		raise GraphQLError(f"A budget named '{budget.name.strip()}' already exists")
	if budget.pk:
		outside = Store.objects.filter(budget=budget).exclude(
			action_date__range=(budget.start_date, budget.end_date)).count()
		if outside:
			raise GraphQLError(
				f'{outside} transaction(s) linked to this budget would fall outside the new '
				'period. Move or unlink them first.')


def change_status(budget: Budget, new_status: str) -> Budget:
	"""Move a budget through draft → active → closed, enforcing the rules."""
	if new_status not in BudgetStatus.values:
		raise GraphQLError('Invalid budget status')
	if new_status == budget.status:
		return budget
	if new_status not in ALLOWED_TRANSITIONS[BudgetStatus(budget.status)]:
		raise GraphQLError(f"A {budget.status} budget can't become {new_status}")
	if new_status == BudgetStatus.ACTIVE and not budget.allocations.exists():
		raise GraphQLError('Add at least one item before activating the budget')
	if new_status == BudgetStatus.DRAFT and Store.objects.filter(budget=budget).exists():
		raise GraphQLError(
			"This budget already has transactions; close it instead of moving it back to draft")
	budget.status = new_status
	validate_budget(budget)
	budget.save()
	return budget


def ensure_editable(budget: Budget):
	if budget.status == BudgetStatus.CLOSED:
		raise GraphQLError("A closed budget can't be changed; reopen it first")


def validate_item_usable(owner: BudgetOwner, item_id) -> None:
	"""Raise unless the item is one the owner may use (own or enabled system item)."""
	if not owner.usable_items().filter(id=item_id).exists():
		raise GraphQLError('Invalid budget item')


def validate_transaction_budget(owner: BudgetOwner, budget_id, item_id, action_date) -> Budget:
	"""Check a transaction may be linked to a budget and one of its items."""
	budget = Budget.objects.filter(owner.filter(), id=budget_id).first()
	if budget is None:
		raise GraphQLError('Budget not found')
	if budget.status != BudgetStatus.ACTIVE:
		raise GraphQLError(f"'{budget.name}' is not active; only active budgets take transactions")
	if not budget.start_date <= action_date <= budget.end_date:
		raise GraphQLError(
			f"The date is outside '{budget.name}' ({budget.start_date} → {budget.end_date})")
	if not item_id:
		raise GraphQLError(f"Choose which item of '{budget.name}' this expense is for")
	if not budget.allocations.filter(item_id=item_id).exists():
		raise GraphQLError(f"That item isn't planned in '{budget.name}'")
	return budget


@dataclass
class AllocationSpec:
	"""One row of a budget: an existing item (`item_id`), or a new item (`name`).

	New items only exist in this budget unless `recurring` is set, which makes them one
	of the owner's recurring items (offered in future budgets). For one of this budget's
	own items, `name` renames it and `recurring` promotes it."""
	amount: Decimal
	item_id: Optional[str] = None
	name: Optional[str] = None
	description: Optional[str] = None
	recurring: bool = False


def clean_item_name(name) -> str:
	"""Item names are trimmed and inner spaces collapsed, so 'Car  fuel' and 'car fuel'
	are recognised as the same name."""
	text = ' '.join((name or '').split())
	if not text:
		raise GraphQLError("A budget item name can't be empty")
	if len(text) > 100:
		raise GraphQLError('A budget item name must be at most 100 characters')
	return text


def set_allocations(budget: Budget, allocations: List[AllocationSpec]) -> None:
	"""Replace a budget's allocations with `allocations`.

	Items already allocated keep their row (amount updated); others are added or removed.
	Rows without an item create a budget-only item. Budget-only items dropped from the
	budget are deleted. Items that already have transactions in this budget can't be removed.
	"""
	ensure_editable(budget)
	owner = owner_of(budget)
	scoped = {str(i.id): i for i in BudgetItem.objects.filter(budget=budget)}
	existing = {str(a.item_id): a for a in BudgetAllocation.objects.filter(
		budget=budget).select_related('item')}

	wanted = {}  # item id -> amount, for existing items
	renames = {}  # scoped item id -> new name
	promote = set()  # scoped item ids to make recurring
	new_items = []  # (name, description, amount, recurring)
	for spec in allocations:
		if spec.item_id:
			key = str(spec.item_id)
			if key in wanted:
				raise GraphQLError('Each item can only appear once in a budget')
			wanted[key] = spec.amount
			if spec.name is not None and key in scoped:
				renames[key] = clean_item_name(spec.name)
			if spec.recurring and key in scoped:
				promote.add(key)
		else:
			new_items.append((
				clean_item_name(spec.name), (spec.description or '').strip(), spec.amount,
				spec.recurring))

	new_ids = set(wanted) - set(existing) - set(scoped)
	if new_ids:
		usable = {str(i) for i in owner.usable_items().filter(id__in=new_ids).values_list('id', flat=True)}
		if usable != new_ids:
			raise GraphQLError('Invalid budget item')
	if budget.status == BudgetStatus.ACTIVE and not wanted and not new_items:
		raise GraphQLError("An active budget needs at least one item")

	# Names must be distinct within the budget, so expenses can be told apart
	names = [renames.get(str(key)) or name for key, name in BudgetItem.objects.filter(
		id__in=list(wanted)).values_list('id', 'name')]
	seen = {}
	for name in names + [name for name, _, _, _ in new_items]:
		lower = name.lower()
		if lower in seen:
			raise GraphQLError(f"'{name}' appears twice in this budget")
		seen[lower] = name

	# A new or renamed item can't repeat a common item or one of the owner's items
	renames = {key: name for key, name in renames.items() if name != scoped[key].name}
	for key, name in renames.items():
		if name.lower() != scoped[key].name.lower():
			check_item_name(owner, name)
	for name, _, _, _ in new_items:
		check_item_name(owner, name)

	removed = [existing[key] for key in set(existing) - set(wanted)]
	used = {str(i) for i in Store.objects.filter(
		budget=budget, item_id__in=[a.item_id for a in removed]).values_list('item_id', flat=True)}
	if used:
		labels = ', '.join(sorted(existing[key].item.name for key in used))
		raise GraphQLError(f"{labels} already have transactions in this budget and can't be removed")

	BudgetAllocation.objects.filter(budget=budget).exclude(
		item_id__in=list(wanted)).hard_delete()
	_drop_scoped_items([item for key, item in scoped.items() if key not in wanted])
	for key, name in renames.items():
		item = scoped[key]
		if item.name != name:
			item.name = name
			item.save(update_fields=['name', 'updated_at'])
	for key in promote:
		make_recurring(scoped[key], default_amount=wanted[key])
	for key, amount in wanted.items():
		if key in existing:
			allocation = existing[key]
			if allocation.amount != amount:
				allocation.amount = amount
				allocation.save(update_fields=['amount'])
		else:
			BudgetAllocation.objects.create(budget=budget, item_id=key, amount=amount)
	for name, description, amount, recurring in new_items:
		item = owner.assign(BudgetItem(budget=budget, name=name, description=description))
		if recurring:
			item.budget = None
			item.default_amount = amount
		item.save()
		BudgetAllocation.objects.create(budget=budget, item=item, amount=amount)


def _drop_scoped_items(items) -> None:
	"""Budget-only items no longer in their budget have no use left. Items still referenced
	by a deleted transaction are soft-deleted (the FK protects them), the rest removed."""
	for item in items:
		if Store.all_objects.filter(item=item).exists():
			item.delete()
		else:
			item.hard_delete()


def copy_allocations(source: Budget, target: Budget) -> None:
	"""Plan `target` like `source`: catalogue items the owner can still use, and fresh
	copies of the source's budget-only items."""
	usable = {str(i) for i in owner_of(target).usable_items().values_list('id', flat=True)}
	specs = []
	for allocation in source.allocations.select_related('item'):
		item = allocation.item
		if item.budget_id == source.id:
			specs.append(AllocationSpec(
				amount=allocation.amount, name=item.name, description=item.description))
		elif str(item.id) in usable:
			specs.append(AllocationSpec(amount=allocation.amount, item_id=str(item.id)))
	set_allocations(target, specs)


def check_item_name(owner: BudgetOwner, name: str, exclude_id=None) -> None:
	"""Names are unique across the item kinds an owner plans with: a new or renamed item
	(budget-only or recurring) can't repeat a common item or one of the owner's recurring
	items, archived ones included. Budget-only items of other budgets don't count."""
	common = BudgetItem.objects.filter(
		user__isnull=True, household__isnull=True, is_active=True, name__iexact=name).first()
	if common:
		if owner.usable_items().filter(id=common.id).exists():
			raise GraphQLError(f"'{common.name}' is a common item; pick it from the list")
		raise GraphQLError(
			f"'{common.name}' is a common item; switch it on in Settings, then pick it")
	clash = owner.catalogue().filter(name__iexact=name).exclude(id=exclude_id).first()
	if clash and clash.is_active:
		raise GraphQLError(f"'{clash.name}' is already one of your items; pick it from the list")
	if clash:
		raise GraphQLError(
			f"You have an archived item named '{clash.name}'. Restore it in Settings, or use "
			"another name.")


def make_recurring(item: BudgetItem, default_amount: Optional[Decimal] = None) -> BudgetItem:
	"""Turn a budget-only item into one of the owner's recurring items, so future budgets
	offer it too. It stays in the budget it was created in. `default_amount` (eg: the
	amount planned in that budget) pre-fills future budgets."""
	if not item.budget_id:
		raise GraphQLError('This item is already offered in every budget')
	check_item_name(owner_of(item.budget), item.name, exclude_id=item.id)
	item.budget = None
	fields = ['budget', 'updated_at']
	if default_amount is not None:
		item.default_amount = default_amount
		fields.append('default_amount')
	item.save(update_fields=fields)
	return item


def delete_budget_items(budget: Budget) -> None:
	"""A deleted budget takes its budget-only items with it."""
	for item in BudgetItem.objects.filter(budget=budget):
		item.delete()


def default_amount_in(item: BudgetItem, currency) -> Optional[Decimal]:
	"""
	The item's default amount in `currency` (a Currency), to pre-fill a budget with. Owned items
	are already in their owner's base currency, which their base currency changes convert. System
	items are in the currency they were saved in, so they are converted here: back to what was
	typed when that was `currency`, else at the latest rate. None when no rate is available,
	so nothing is pre-filled rather than an amount in the wrong currency.
	"""
	if not item.is_system or currency.pk == item.entry_base_id:
		return item.default_amount
	if currency.pk == item.orig_currency_id:
		return item.orig_amount
	try:
		rate = get_rate(item.entry_base.code, currency.code).rate
	except (RateUnavailable, ValueError):
		return None
	return round_money(item.default_amount * rate, currency.minor_unit)
