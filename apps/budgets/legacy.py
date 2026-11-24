"""
One-off copy of the legacy `apps.budgeting` data into `apps.budgets`.

Called from migration 0002 with the historical app registry; kept here so tests can
run it against fixtures. Old rows are left untouched, so the old API keeps working
until it is removed.

Mapping
- DefaultBudgetLine        -> BudgetItem (system), same id
- UserBudgetLine           -> BudgetItem (owned by the user), same id, amount -> default_amount
- UserDefaultBudgetLine    -> ItemActivation
- BudgetItem without a budget (the recurring items) -> the superadmin's own BudgetItems,
                              amount -> default_amount. They are not made system items.
- Budget                   -> Budget (owned by the user), same id; approved -> closed once
                              expired (active otherwise), draft/pending -> draft. The old
                              `household` column only recorded where the budget was created.
- BudgetItem in a budget   -> BudgetAllocation of that budget. The item reuses the owner's
                              active item (or common item) with the same name; otherwise an
                              archived item is created, so it labels history without showing
                              up in new budgets or transactions.
- Store.budget_item        -> Store.item here, then Store.budget in migration 0003 (exactly
                              the old item's budget), so every transaction keeps its link.

Migration 0005 (scope_legacy_budget_items) then turns the items inside old budgets into
budget-only items of those budgets; lines and recurring items stay in the catalogue.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db.models import F


def _clean_name(name):
	return (name or '').strip()[:100] or 'Unnamed'


class _Migrator:
	def __init__(self, apps, today=None, log=print):
		self.today = today or date.today()
		self.log = log
		self.Item = apps.get_model('budgets', 'BudgetItem')
		self.Activation = apps.get_model('budgets', 'ItemActivation')
		self.Budget = apps.get_model('budgets', 'Budget')
		self.Allocation = apps.get_model('budgets', 'BudgetAllocation')
		self.Store = apps.get_model('stores', 'Store')
		self.OldDefaultLine = apps.get_model('budgeting', 'DefaultBudgetLine')
		self.OldUserDefaultLine = apps.get_model('budgeting', 'UserDefaultBudgetLine')
		self.OldUserLine = apps.get_model('budgeting', 'UserBudgetLine')
		self.OldBudget = apps.get_model('budgeting', 'Budget')
		self.OldItem = apps.get_model('budgeting', 'BudgetItem')
		self.User = apps.get_model('users', 'User')

		self.items = {}  # id -> new BudgetItem
		self.alive_items = {}  # (user_id | None, lower(name)) -> new BudgetItem
		self.line_map = {}  # old line id -> new item id
		self.old_item_map = {}  # old budgeting.BudgetItem id -> new item id
		self.activations = {}  # (item_id, user_id) -> enabled
		self.budget_ids = set()

	# --- items -------------------------------------------------------------------------

	def _item(self, *, id=None, name, user_id, description='', default_amount=0,
			is_active=True, deleted_at=None, created_at=None):
		"""Create an item, or reuse the alive one with the same owner and name."""
		name = _clean_name(name)
		key = (user_id, name.lower())
		if deleted_at is None and key in self.alive_items:
			existing = self.alive_items[key]
			if is_active and not existing.is_active:
				existing.is_active = True
				existing.save(update_fields=['is_active'])
			return existing
		fields = dict(
			name=name, user_id=user_id, description=description or '',
			default_amount=Decimal(str(default_amount or 0)), is_active=is_active,
			deleted_at=deleted_at,
		)
		if id is not None:
			fields['id'] = id
		if created_at is not None:
			fields['created_at'] = created_at
		item = self.Item._base_manager.create(**fields)
		self.items[item.id] = item
		if deleted_at is None:
			self.alive_items[key] = item
		return item

	def migrate_lines(self):
		for line in self.OldDefaultLine._base_manager.order_by('created_at'):
			item = self._item(
				id=line.id, name=line.name, user_id=None, description=line.description,
				is_active=line.active and line.enabled, deleted_at=line.deleted_at,
				created_at=line.created_at)
			self.line_map[line.id] = item.id

		for line in self.OldUserLine._base_manager.order_by('created_at'):
			item = self._item(
				id=line.id, name=line.name, user_id=line.user_id, description=line.description,
				default_amount=line.amount, is_active=line.active and line.enabled,
				deleted_at=line.deleted_at, created_at=line.created_at)
			self.line_map[line.id] = item.id

		for udl in self.OldUserDefaultLine._base_manager.filter(deleted_at__isnull=True):
			key = (self.line_map[udl.line_id], udl.user_id)
			self.activations[key] = self.activations.get(key, False) or udl.enabled

	# --- recurring items -> the superadmin's items -----------------------------------

	def _superadmin_id(self):
		admin = (
			self.User._base_manager.filter(is_superuser=True, is_active=True)
			.order_by('created_at', 'id').first()
			or self.User._base_manager.filter(is_superuser=True).order_by('created_at', 'id').first()
		)
		return admin.id if admin else None

	def migrate_recurring_items(self):
		"""Old items without a budget are the recurring items; they become the superadmin's
		own items. Items inside budgets are left in the legacy table."""
		admin_id = self._superadmin_id()
		if admin_id is None:
			self.log('  budget items: no superadmin found; recurring items keep their own user')
		skipped = 0
		recurring = self.OldItem._base_manager.filter(
			budget__isnull=True, deleted_at__isnull=True).order_by('created_at')
		for old in recurring:
			line_id = old.d_budget_line_id or old.u_budget_line_id
			owner_id = admin_id or old.user_id
			if line_id:
				item = self.items[self.line_map[line_id]]
			elif owner_id:
				item = self._item(name=old.name, user_id=owner_id)
			else:
				skipped += 1
				continue
			self.old_item_map[old.id] = item.id
			if item.user_id and not item.default_amount:
				item.default_amount = max(Decimal(str(old.amount or 0)), Decimal('0'))
				item.save(update_fields=['default_amount'])
		if skipped:
			self.log(f'  budget items: skipped {skipped} recurring item(s) without an owner')

	# --- budgets ---------------------------------------------------------------------

	def _status(self, old):
		if old.status == 'approved':
			return 'closed' if old.end_date < self.today else 'active'
		return 'draft'

	def migrate_budgets(self):
		taken = defaultdict(set)  # user_id -> lower(names) of alive budgets
		skipped = 0
		for old in self.OldBudget._base_manager.order_by('start_date', 'created_at'):
			if old.user_id is None:
				skipped += 1
				continue
			name = _clean_name(old.name)
			if old.deleted_at is None:
				base, n = name, 2
				while name.lower() in taken[old.user_id]:
					name = f'{base[:94]} ({n})'
					n += 1
				taken[old.user_id].add(name.lower())
			self.Budget._base_manager.create(
				id=old.id, name=name, description=old.description or '',
				start_date=old.start_date, end_date=max(old.start_date, old.end_date),
				status=self._status(old), user_id=old.user_id, created_by_id=old.user_id,
				deleted_at=old.deleted_at, created_at=old.created_at)
			self.budget_ids.add(old.id)
		if skipped:
			self.log(f'  budgets: skipped {skipped} legacy budget(s) without a user')

	def _budget_item(self, old, owner_id):
		"""The item for an old item inside a budget: its line, else an existing active item
		of the owner (or common item) with the same name, else a new archived item."""
		line_id = old.d_budget_line_id or old.u_budget_line_id
		if line_id:
			return self.items[self.line_map[line_id]]
		name = _clean_name(old.name).lower()
		for key in ((owner_id, name), (None, name)):
			existing = self.alive_items.get(key)
			if existing is not None and existing.is_active:
				return existing
		return self._item(name=old.name, user_id=owner_id, is_active=False)

	def migrate_budget_items(self):
		"""Items inside old budgets become those budgets' allocations (same item twice in one
		budget: amounts summed). Deleted items are only mapped, for their transactions."""
		allocations = defaultdict(Decimal)  # (budget_id, item_id) -> amount
		skipped = 0
		for old in self.OldItem._base_manager.filter(budget__isnull=False).select_related(
				'budget').order_by('created_at'):
			owner_id = old.budget.user_id or old.user_id
			if owner_id is None:
				skipped += 1
				continue
			item = self._budget_item(old, owner_id)
			self.old_item_map[old.id] = item.id
			if item.user_id is None:
				self.activations.setdefault((item.id, owner_id), True)
			if old.deleted_at is None and old.budget_id in self.budget_ids:
				allocations[(old.budget_id, item.id)] += Decimal(str(old.amount or 0))
		self.Allocation._base_manager.bulk_create([
			self.Allocation(budget_id=budget_id, item_id=item_id, amount=max(amount, Decimal('0')))
			for (budget_id, item_id), amount in allocations.items()
		])
		if skipped:
			self.log(f'  budget items: skipped {skipped} item(s) of budgets without a user')

	# --- transactions ------------------------------------------------------------------

	def migrate_stores(self):
		"""Every transaction tagged with an old item keeps it, under its new item."""
		by_item = defaultdict(list)
		for store_id, old_item_id, user_id in self.Store._base_manager.filter(
				budget_item__isnull=False).values_list('id', 'budget_item_id', 'user_id'):
			item_id = self.old_item_map.get(old_item_id)
			if item_id is None:
				continue
			if self.items[item_id].user_id is None:
				self.activations.setdefault((item_id, user_id), True)
			by_item[item_id].append(store_id)
		for item_id, store_ids in by_item.items():
			self.Store._base_manager.filter(id__in=store_ids).update(item_id=item_id)
		return sum(len(ids) for ids in by_item.values())

	def save_activations(self):
		self.Activation._base_manager.bulk_create([
			self.Activation(item_id=item_id, user_id=user_id, enabled=enabled)
			for (item_id, user_id), enabled in self.activations.items()
		])

	def run(self):
		self.migrate_lines()
		self.migrate_recurring_items()
		self.migrate_budgets()
		self.migrate_budget_items()
		stores = self.migrate_stores()
		self.save_activations()
		self.log(
			f'  budgets: migrated {len(self.items)} items, {len(self.budget_ids)} budgets, '
			f'{self.Allocation._base_manager.count()} allocations, {len(self.activations)} activations, '
			f'{stores} tagged transactions')


def migrate_legacy_budgeting(apps, schema_editor=None, today=None, log=print):
	_Migrator(apps, today=today, log=log).run()


def link_transactions_to_budgets(apps, schema_editor=None, log=print):
	"""Link each transaction to the budget its old item belonged to, exactly as before."""
	Store = apps.get_model('stores', 'Store')
	Budget = apps.get_model('budgets', 'Budget')
	OldItem = apps.get_model('budgeting', 'BudgetItem')

	migrated = set(Budget._base_manager.values_list('id', flat=True))
	item_budget = dict(OldItem._base_manager.filter(budget__isnull=False).values_list('id', 'budget_id'))
	by_budget = defaultdict(list)
	for store_id, old_item_id in Store._base_manager.filter(
			budget_item__isnull=False, budget__isnull=True).values_list('id', 'budget_item_id'):
		budget_id = item_budget.get(old_item_id)
		if budget_id in migrated:
			by_budget[budget_id].append(store_id)
	for budget_id, store_ids in by_budget.items():
		Store._base_manager.filter(id__in=store_ids).update(budget_id=budget_id)
	log(f'  budgets: linked {sum(len(i) for i in by_budget.values())} transaction(s) to their budget')


def unlink_transactions_from_budgets(apps, schema_editor=None):
	apps.get_model('stores', 'Store')._base_manager.update(budget=None)


def undo_legacy_budgeting(apps, schema_editor=None):
	apps.get_model('stores', 'Store')._base_manager.update(item=None)
	for model in ('BudgetAllocation', 'ItemActivation', 'Budget', 'BudgetItem'):
		apps.get_model('budgets', model)._base_manager.all().delete()


def _legacy_copy_time(schema_editor):
	"""When 0002 copied the legacy data: items created later are the users' own."""
	from django.utils import timezone

	if schema_editor is not None:
		with schema_editor.connection.cursor() as cursor:
			cursor.execute(
				"SELECT applied FROM django_migrations WHERE app = 'budgets' "
				"AND name = '0002_copy_legacy_budgeting'")
			row = cursor.fetchone()
			if row:
				return row[0]
	return timezone.now()


def scope_legacy_budget_items(apps, schema_editor=None, created_before=None, log=print):
	"""Old items inside a budget become budget-only items of that budget (0004).

	0002 pointed the allocations of copied budgets at catalogue items (the line's item, an
	item with the same name, or an archived item). Each of those allocations now gets its
	own budget-only item (named as the item is now), and the budget's transactions follow
	it. Catalogue items stay: lines are system/user items, old items without a budget are
	the superadmin's items. Allocations made after the copy (`created_before`) are the
	users' own choices and kept.
	Archived items 0002 made only to label old budgets are removed once unused.
	"""
	Item = apps.get_model('budgets', 'BudgetItem')
	Budget = apps.get_model('budgets', 'Budget')
	Allocation = apps.get_model('budgets', 'BudgetAllocation')
	Store = apps.get_model('stores', 'Store')
	OldBudget = apps.get_model('budgeting', 'Budget')
	cutoff = created_before or _legacy_copy_time(schema_editor)
	legacy_ids = list(OldBudget._base_manager.values_list('id', flat=True))

	emptied = set()
	scoped_count = 0
	budgets = Budget._base_manager.filter(id__in=legacy_ids).order_by('start_date')
	for budget in budgets:
		scoped = {}  # lower name -> budget-only item
		# Rows 0002 made from the old items; rows added since are the user's own choice.
		# Items may have been renamed since, so rows are matched by when they were made.
		allocations = Allocation._base_manager.filter(
			budget=budget, deleted_at__isnull=True, item__budget__isnull=True,
			created_at__lte=cutoff).select_related('item').order_by('created_at')
		for allocation in allocations:
			old_item = allocation.item
			key = old_item.name.lower()
			item = scoped.get(key)
			if item is None:
				item = Item._base_manager.create(
					name=old_item.name, description=old_item.description, budget=budget,
					user_id=budget.user_id, household_id=budget.household_id,
					deleted_at=budget.deleted_at)
				scoped[key] = item
				Allocation._base_manager.filter(id=allocation.id).update(item=item)
			else:  # two old items with the same name: one row, amounts summed
				Allocation._base_manager.filter(budget=budget, item=item).update(
					amount=F('amount') + allocation.amount)
				Allocation._base_manager.filter(id=allocation.id).delete()
			Store._base_manager.filter(budget=budget, item=old_item).update(item=item)
			emptied.add(old_item.id)
		scoped_count += len(scoped)

	removed = 0
	for item in Item._base_manager.filter(id__in=emptied, is_active=False, budget__isnull=True):
		if not (Allocation._base_manager.filter(item=item).exists()
				or Store._base_manager.filter(item=item).exists()):
			Item._base_manager.filter(id=item.id).delete()  # a real delete, also with live models
			removed += 1
	log(f'  budgets: {scoped_count} budget-only item(s) for {budgets.count()} legacy budget(s); '
		f'removed {removed} unused archived item(s)')
