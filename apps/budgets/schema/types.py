"""
GraphQL types for budgeting.

Plain ObjectTypes (not DjangoObjectType) on purpose: registering the models with
graphene-django would add reverse fields such as `ownedBudgets` to UserType and
HouseholdType and expose budgets wherever a user or household is shown.
Money is returned as Float, which is what the UI expects.
"""
# pylint: disable=no-self-argument  # resolvers get the model instance, not self
import graphene

from apps.budgets.services import allocations_with_spending, budget_totals, default_amount_in
from apps.users.currencies import user_base_currency


def _money(value):
	return float(value) if value is not None else 0.0


def viewer_base_currency(info):
	"""The signed-in user's base currency, looked up once per request."""
	currency = getattr(info.context, 'base_currency', None)
	if currency is None:
		currency = user_base_currency(info.context.user.id)
		info.context.base_currency = currency
	return currency


class BudgetItemType(graphene.ObjectType):
	id = graphene.ID(required=True)
	name = graphene.String(required=True)
	description = graphene.String()
	default_amount = graphene.Float(description=(
		"Pre-fills allocations, in the viewer's base currency: system items are converted. Empty "
		'when no exchange rate is available.'))
	is_active = graphene.Boolean()
	is_system = graphene.Boolean(description='Managed by admins; users enable it for their account.')
	kind = graphene.String(
		required=True,
		description='system (admin-managed, switched on per account) | recurring (the owner\'s, '
		'offered in every budget) | budget (only part of one budget)')
	budget_id = graphene.ID(description='For budget-only items: the budget they belong to.')
	enabled = graphene.Boolean(
		description="Whether the owner can use it: their own active items, or system items they enabled.")

	def resolve_kind(item, info):
		return item.kind

	def resolve_default_amount(item, info):
		if not item.is_system:
			return _money(item.default_amount)
		amount = default_amount_in(item, viewer_base_currency(info))
		return None if amount is None else _money(amount)

	def resolve_enabled(item, info):
		# Set by the resolver that knows the owner (see queries); own items fall back to is_active.
		return getattr(item, 'enabled', item.is_active)


class BudgetAllocationType(graphene.ObjectType):
	id = graphene.ID(required=True)
	item = graphene.Field(BudgetItemType, required=True)
	amount = graphene.Float()
	spent = graphene.Float()
	remaining = graphene.Float()

	def resolve_amount(allocation, info):
		return _money(allocation.amount)

	def resolve_spent(allocation, info):
		return _money(getattr(allocation, 'spent', 0))

	def resolve_remaining(allocation, info):
		return _money(getattr(allocation, 'remaining', allocation.amount))


class BudgetType(graphene.ObjectType):
	id = graphene.ID(required=True)
	name = graphene.String(required=True)
	description = graphene.String()
	start_date = graphene.Date()
	end_date = graphene.Date()
	status = graphene.String(description='draft | active | closed')
	is_household = graphene.Boolean()
	allocated = graphene.Float(description='Total planned across items')
	spent = graphene.Float(description='Expenses on planned items within the period')
	remaining = graphene.Float()
	unbudgeted = graphene.Float(
		description='Expenses within the period on items not in this budget, or untagged')
	allocations = graphene.List(graphene.NonNull(BudgetAllocationType), required=True)

	@staticmethod
	def _totals(budget):
		if not hasattr(budget, '_totals_cache'):
			budget._totals_cache = budget_totals(budget)
		return budget._totals_cache

	def resolve_is_household(budget, info):
		return budget.household_id is not None

	def resolve_allocated(budget, info):
		return _money(BudgetType._totals(budget)['allocated'])

	def resolve_spent(budget, info):
		return _money(BudgetType._totals(budget)['spent'])

	def resolve_remaining(budget, info):
		return _money(BudgetType._totals(budget)['remaining'])

	def resolve_unbudgeted(budget, info):
		return _money(BudgetType._totals(budget)['unbudgeted'])

	def resolve_allocations(budget, info):
		return allocations_with_spending(budget)


class BudgetPaginatorType(graphene.ObjectType):
	num_pages = graphene.Int()
	total_count = graphene.Int()
	page_data = graphene.List(graphene.NonNull(BudgetType))


class AllocationInput(graphene.InputObjectType):
	"""A budget row: an existing item (`itemId`), or a new item (`name`).
	New items only exist in this budget unless `recurring: true`, which makes them one of
	the owner's recurring items. With the id of one of the budget's own items, `name`
	renames it and `recurring: true` promotes it."""
	item_id = graphene.ID()
	name = graphene.String()
	description = graphene.String()
	recurring = graphene.Boolean(
		default_value=False,
		description="Keep the new item for future budgets (it becomes a recurring item; "
		"the amount becomes its default).")
	amount = graphene.Float(required=True)
