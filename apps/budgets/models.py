"""
Budgeting, revamped.

- BudgetItem: the things money is planned for ("Transport", "Rent"). Three kinds:
  1. system: no owner, managed by admins; each owner switches them on/off (ItemActivation),
  2. recurring: created by an owner and offered in every budget they create,
  3. budget: created while planning one budget and only part of that budget
     (`budget` is set). Removing it from the budget deletes it.
  System and recurring items form the catalogue offered when planning a budget.
- Budget: a plan over any period (start_date..end_date), owned by a user or a household.
- BudgetAllocation: how much a budget plans for one item.
- Transactions (stores.Store) point at a BudgetItem. The budget a transaction counts
  toward is derived from its date, never stored.

Every owned row has two nullable owner columns (user, household); the database
enforces who may own what. Only user ownership is wired up for now
(see apps/budgets/owner.py).
"""
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

from apps.households.models import Household
from apps.users.models import User
from apps.users.currencies import base_currency_for
from d2dstore.models import MONEY_DECIMAL_PLACES, MONEY_MAX_DIGITS, BaseModel, MoneyMixin

ALIVE = Q(deleted_at__isnull=True)
USER_OWNED = Q(user__isnull=False, household__isnull=True)
HOUSEHOLD_OWNED = Q(user__isnull=True, household__isnull=False)
NO_OWNER = Q(user__isnull=True, household__isnull=True)


CATALOGUE = Q(budget__isnull=True)


class BudgetItemKind(models.TextChoices):
	SYSTEM = 'system', 'System'
	RECURRING = 'recurring', 'Recurring'
	BUDGET = 'budget', 'Budget only'


class BudgetStatus(models.TextChoices):
	DRAFT = 'draft', 'Draft'
	ACTIVE = 'active', 'Active'
	CLOSED = 'closed', 'Closed'


class BudgetItem(MoneyMixin, BaseModel):
	"""A budget item: system-wide (no owner), owned by a user or a household (recurring),
	or owned and scoped to a single budget. default_amount is in the owner's base currency;
	system items' in SYSTEM_CURRENCY."""
	MONEY_FIELD = 'default_amount'

	name = models.CharField(max_length=100)
	description = models.TextField(blank=True, default='')
	default_amount = models.DecimalField(
		max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES, default=0,
		help_text='Pre-fills allocations when this item is added to a budget.')
	is_active = models.BooleanField(default=True)
	user = models.ForeignKey(
		User, null=True, blank=True, related_name='budget_catalog_items', on_delete=models.PROTECT)
	household = models.ForeignKey(
		Household, null=True, blank=True, related_name='budget_catalog_items',
		on_delete=models.PROTECT)
	budget = models.ForeignKey(
		'Budget', null=True, blank=True, related_name='scoped_items', on_delete=models.CASCADE,
		help_text='Set for items that only exist in this budget.')

	class Meta:
		db_table = 'budgets_item'
		ordering = ['name']
		constraints = [
			models.CheckConstraint(
				condition=USER_OWNED | HOUSEHOLD_OWNED | NO_OWNER, name='budget_item_at_most_one_owner'),
			models.CheckConstraint(
				condition=CATALOGUE | ~NO_OWNER, name='budget_item_scoped_has_owner'),
			models.UniqueConstraint(
				Lower('name'), 'user', condition=ALIVE & USER_OWNED & CATALOGUE,
				name='budget_item_unique_name_per_user'),
			models.UniqueConstraint(
				Lower('name'), 'household', condition=ALIVE & HOUSEHOLD_OWNED & CATALOGUE,
				name='budget_item_unique_name_per_household'),
			models.UniqueConstraint(
				Lower('name'), condition=ALIVE & NO_OWNER, name='budget_item_unique_system_name'),
			models.UniqueConstraint(
				Lower('name'), 'budget', condition=ALIVE & ~CATALOGUE,
				name='budget_item_unique_name_per_budget'),
		]

	@property
	def is_system(self):
		return self.user_id is None and self.household_id is None

	@property
	def kind(self) -> str:
		if self.budget_id:
			return BudgetItemKind.BUDGET
		if self.is_system:
			return BudgetItemKind.SYSTEM
		return BudgetItemKind.RECURRING

	def __str__(self):
		return self.name

	def money_base_currency(self):
		if not (self.user_id or self.household_id) and self.budget_id:
			return self.budget.money_base_currency()
		return base_currency_for(user_id=self.user_id, household_id=self.household_id)


class ItemActivation(BaseModel):
	"""An owner's on/off switch for a system BudgetItem."""
	item = models.ForeignKey(BudgetItem, related_name='activations', on_delete=models.CASCADE)
	enabled = models.BooleanField(default=True)
	user = models.ForeignKey(
		User, null=True, blank=True, related_name='budget_item_activations',
		on_delete=models.CASCADE)
	household = models.ForeignKey(
		Household, null=True, blank=True, related_name='budget_item_activations',
		on_delete=models.CASCADE)

	class Meta:
		db_table = 'budgets_item_activation'
		constraints = [
			models.CheckConstraint(
				condition=USER_OWNED | HOUSEHOLD_OWNED, name='item_activation_single_owner'),
			models.UniqueConstraint(
				fields=['item', 'user'], condition=USER_OWNED, name='item_activation_unique_user'),
			models.UniqueConstraint(
				fields=['item', 'household'], condition=HOUSEHOLD_OWNED,
				name='item_activation_unique_household'),
		]

	def __str__(self):
		return f'{self.user or self.household} => {self.item} ({"on" if self.enabled else "off"})'


class Budget(BaseModel):
	"""A spending plan over any period, owned by exactly one user or household."""
	name = models.CharField(max_length=100)
	description = models.TextField(blank=True, default='')
	start_date = models.DateField()
	end_date = models.DateField()
	status = models.CharField(
		max_length=10, choices=BudgetStatus.choices, default=BudgetStatus.DRAFT)
	user = models.ForeignKey(
		User, null=True, blank=True, related_name='owned_budgets', on_delete=models.PROTECT)
	household = models.ForeignKey(
		Household, null=True, blank=True, related_name='owned_budgets', on_delete=models.PROTECT)
	created_by = models.ForeignKey(
		User, null=True, related_name='created_budgets', on_delete=models.PROTECT)

	class Meta:
		db_table = 'budgets_budget'
		ordering = ['-start_date']
		constraints = [
			models.CheckConstraint(condition=USER_OWNED | HOUSEHOLD_OWNED, name='budget_single_owner'),
			models.CheckConstraint(
				condition=Q(end_date__gte=models.F('start_date')), name='budget_end_after_start'),
			models.UniqueConstraint(
				Lower('name'), 'user', condition=ALIVE & USER_OWNED,
				name='budget_unique_name_per_user'),
			models.UniqueConstraint(
				Lower('name'), 'household', condition=ALIVE & HOUSEHOLD_OWNED,
				name='budget_unique_name_per_household'),
		]

	def __str__(self):
		return f'{self.name} ({self.start_date} → {self.end_date})'

	def money_base_currency(self):
		"""The base currency of the budget's money (it has none of its own)."""
		return base_currency_for(user_id=self.user_id, household_id=self.household_id)


class BudgetAllocation(MoneyMixin, BaseModel):
	"""The amount a budget plans for one item, e.g. November budget: Transport = 50,000,
	in the budget owner's base currency."""
	budget = models.ForeignKey(Budget, related_name='allocations', on_delete=models.CASCADE)
	item = models.ForeignKey(BudgetItem, related_name='allocations', on_delete=models.PROTECT)
	amount = models.DecimalField(max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES)

	class Meta:
		db_table = 'budgets_allocation'
		ordering = ['item__name']
		constraints = [
			models.CheckConstraint(condition=Q(amount__gte=0), name='allocation_amount_not_negative'),
			models.UniqueConstraint(
				fields=['budget', 'item'], condition=ALIVE, name='allocation_unique_item_per_budget'),
		]

	def __str__(self):
		return f'{self.budget.name}: {self.item.name} = {self.amount}'

	def money_base_currency(self):
		return self.budget.money_base_currency()


class BudgetAlertLevel(models.TextChoices):
	THRESHOLD = 'threshold', "Reached the owner's alert threshold"
	EXCEEDED = 'exceeded', 'Spent more than planned'


class BudgetAlert(BaseModel):
	"""A budget alert that was emailed, so it isn't sent again for every new expense.
	`item` is empty for the budget as a whole. The row is removed when spending drops back
	below the level (eg: an expense moved out, a bigger amount planned), so it can fire again."""
	budget = models.ForeignKey(Budget, related_name='alerts', on_delete=models.CASCADE)
	item = models.ForeignKey(
		BudgetItem, null=True, blank=True, related_name='alerts', on_delete=models.CASCADE)
	level = models.CharField(max_length=10, choices=BudgetAlertLevel.choices)

	class Meta:
		db_table = 'budgets_alert'
		constraints = [
			models.UniqueConstraint(
				fields=['budget', 'level'], condition=Q(item__isnull=True),
				name='budget_alert_unique_total'),
			models.UniqueConstraint(
				fields=['budget', 'item', 'level'], condition=Q(item__isnull=False),
				name='budget_alert_unique_item'),
		]

	def __str__(self):
		return f'{self.budget.name}: {self.item or "total"} {self.level}'
