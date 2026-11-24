from datetime import date, timedelta
from decimal import Decimal
from itertools import count

from django.apps import apps as django_apps
from django.db import IntegrityError, transaction
from django.test import TestCase
from graphql import GraphQLError

from apps.budgeting import models as old
from apps.budgets.legacy import (
	link_transactions_to_budgets, migrate_legacy_budgeting, scope_legacy_budget_items,
)
from apps.budgets.models import Budget, BudgetAllocation, BudgetItem, BudgetStatus, ItemActivation
from apps.budgets.owner import BudgetOwner, resolve_owner
from apps.budgets.services import (
	AllocationSpec, active_budgets, allocations_with_spending, budget_totals, change_status, set_allocations,
	validate_budget,
)
from apps.households.models import Household
from apps.stores.models import Store
from apps.users.models import User

_seq = count()


def make_user(**extra):
	n = next(_seq)
	return User.objects.create(
		first_name='Test', last_name=f'User{n}', middle_name='', user_name=f'user{n}',
		phone=f'0780000{n:03d}', email=f'user{n}@example.com', **extra)


def make_store(user, amount, on, item=None, is_inflow=False, **extra):
	return Store.objects.create(
		user=user, amount=amount, action_date=on, item=item, is_inflow=is_inflow,
		description=f'tx {next(_seq)}', **extra)


def make_budget(user, start, end, status=BudgetStatus.DRAFT, name=None, **allocations):
	budget = Budget.objects.create(
		user=user, created_by=user, name=name or f'Budget {next(_seq)}',
		start_date=start, end_date=end, status=status)
	for item, amount in allocations.items():
		BudgetAllocation.objects.create(budget=budget, item=item_by_name(user, item), amount=amount)
	return budget


def item_by_name(user, name):
	item, _ = BudgetItem.objects.get_or_create(user=user, name=name.capitalize())
	return item


class ConstraintTests(TestCase):
	def setUp(self):
		self.user = make_user()
		self.household = Household.objects.create(name='Home')

	def assertViolates(self, fn):
		with self.assertRaises(IntegrityError), transaction.atomic():
			fn()

	def test_budget_needs_exactly_one_owner(self):
		dates = dict(name='B', start_date=date(2026, 1, 1), end_date=date(2026, 1, 31))
		self.assertViolates(lambda: Budget.objects.create(**dates))
		self.assertViolates(
			lambda: Budget.objects.create(user=self.user, household=self.household, **dates))
		Budget.objects.create(household=self.household, **dates)
		Budget.objects.create(user=self.user, **dates)

	def test_budget_end_not_before_start(self):
		self.assertViolates(lambda: Budget.objects.create(
			user=self.user, name='B', start_date=date(2026, 2, 1), end_date=date(2026, 1, 1)))

	def test_item_names_unique_per_owner_case_insensitive(self):
		BudgetItem.objects.create(name='Transport', user=self.user)
		self.assertViolates(lambda: BudgetItem.objects.create(name='transport', user=self.user))
		BudgetItem.objects.create(name='Transport', user=make_user())
		BudgetItem.objects.create(name='Transport')  # system
		self.assertViolates(lambda: BudgetItem.objects.create(name='TRANSPORT'))

	def test_budget_only_items_have_their_own_namespace(self):
		budget = make_budget(self.user, date(2026, 11, 1), date(2026, 11, 30))
		BudgetItem.objects.create(name='Gifts', user=self.user)
		BudgetItem.objects.create(name='Gifts', user=self.user, budget=budget)  # no clash with recurring
		self.assertViolates(
			lambda: BudgetItem.objects.create(name='gifts', user=self.user, budget=budget))
		self.assertViolates(lambda: BudgetItem.objects.create(name='Orphan', budget=budget))

	def test_soft_deleted_item_frees_the_name(self):
		item = BudgetItem.objects.create(name='Rent', user=self.user)
		item.delete()
		BudgetItem.objects.create(name='Rent', user=self.user)

	def test_allocation_unique_per_budget_and_not_negative(self):
		budget = make_budget(self.user, date(2026, 1, 1), date(2026, 1, 31), rent=100)
		rent = item_by_name(self.user, 'rent')
		self.assertViolates(
			lambda: BudgetAllocation.objects.create(budget=budget, item=rent, amount=5))
		food = item_by_name(self.user, 'food')
		self.assertViolates(
			lambda: BudgetAllocation.objects.create(budget=budget, item=food, amount=-1))


class OwnerTests(TestCase):
	def setUp(self):
		self.user = make_user()
		self.other = make_user()

	def test_owner_requires_exactly_one(self):
		with self.assertRaises(ValueError):
			BudgetOwner()
		with self.assertRaises(ValueError):
			BudgetOwner(user=self.user, household=Household.objects.create())

	def test_resolve_owner_defaults_to_user_and_blocks_households(self):
		self.assertEqual(resolve_owner(self.user).user, self.user)
		with self.assertRaises(GraphQLError):
			resolve_owner(self.user, household_id='some-id')

	def test_usable_items(self):
		own = BudgetItem.objects.create(name='Gym', user=self.user)
		BudgetItem.objects.create(name='Archived', user=self.user, is_active=False)
		BudgetItem.objects.create(name='Theirs', user=self.other)
		enabled = BudgetItem.objects.create(name='Transport')
		disabled = BudgetItem.objects.create(name='Rent')
		BudgetItem.objects.create(name='Never enabled')
		ItemActivation.objects.create(item=enabled, user=self.user, enabled=True)
		ItemActivation.objects.create(item=disabled, user=self.user, enabled=False)
		ItemActivation.objects.create(item=disabled, user=self.other, enabled=True)

		usable = set(BudgetOwner(user=self.user).usable_items())
		self.assertEqual(usable, {own, enabled})


class SpendingTests(TestCase):
	def setUp(self):
		self.user = make_user()
		self.budget = make_budget(
			self.user, date(2026, 11, 10), date(2026, 12, 9), status=BudgetStatus.ACTIVE,
			transport=50000, rent=200000)
		self.transport = item_by_name(self.user, 'transport')
		self.rent = item_by_name(self.user, 'rent')
		self.food = item_by_name(self.user, 'food')

	def test_spending_counts_only_transactions_linked_to_the_budget(self):
		make_store(self.user, 6000, date(2026, 11, 14), self.transport, budget=self.budget)
		make_store(self.user, 4000, date(2026, 12, 9), self.transport, budget=self.budget)
		make_store(self.user, 9999, date(2026, 11, 20), self.transport)  # tagged, not linked
		other = make_budget(
			self.user, date(2026, 11, 1), date(2027, 6, 30), status=BudgetStatus.ACTIVE,
			name='House', transport=1000000)
		make_store(self.user, 8888, date(2026, 11, 20), self.transport, budget=other)

		rows = {a.item.name: a for a in allocations_with_spending(self.budget)}
		self.assertEqual(rows['Transport'].spent, Decimal('10000'))
		self.assertEqual(rows['Transport'].remaining, Decimal('40000'))
		self.assertEqual(rows['Rent'].spent, Decimal('0'))
		house = {a.item.name: a for a in allocations_with_spending(other)}
		self.assertEqual(house['Transport'].spent, Decimal('8888'))

	def test_totals_and_unlinked_spending_in_the_period(self):
		make_store(self.user, 6000, date(2026, 11, 14), self.transport, budget=self.budget)
		make_store(self.user, 150000, date(2026, 11, 15), self.rent, budget=self.budget)
		make_store(self.user, 3000, date(2026, 11, 16), self.food)  # not linked to a budget
		make_store(self.user, 1000, date(2026, 11, 16))  # untagged
		make_store(self.user, 500, date(2026, 12, 20))  # outside the period
		make_store(self.user, 700, date(2026, 11, 16), is_inflow=True)  # income

		totals = budget_totals(self.budget)
		self.assertEqual(totals['allocated'], Decimal('250000'))
		self.assertEqual(totals['spent'], Decimal('156000'))
		self.assertEqual(totals['remaining'], Decimal('94000'))
		self.assertEqual(totals['unbudgeted'], Decimal('4000'))

	def test_items_with_transactions_cannot_be_removed(self):
		make_store(self.user, 6000, date(2026, 11, 14), self.transport, budget=self.budget)
		with self.assertRaisesMessage(GraphQLError, 'Transport'):
			set_allocations(self.budget, [AllocationSpec(Decimal('1'), self.rent.id)])
		set_allocations(self.budget, [AllocationSpec(Decimal('70000'), self.transport.id)])  # drop rent
		self.assertEqual(self.budget.allocations.count(), 1)

	def test_dates_cannot_exclude_linked_transactions(self):
		make_store(self.user, 6000, date(2026, 12, 5), self.transport, budget=self.budget)
		self.budget.end_date = date(2026, 11, 30)
		with self.assertRaisesMessage(GraphQLError, 'outside the new period'):
			validate_budget(self.budget)


class StatusTests(TestCase):
	def setUp(self):
		self.user = make_user()

	def test_cannot_activate_empty_budget(self):
		budget = make_budget(self.user, date(2026, 1, 1), date(2026, 1, 31))
		with self.assertRaises(GraphQLError):
			change_status(budget, BudgetStatus.ACTIVE)

	def test_active_budgets_may_overlap(self):
		monthly = make_budget(self.user, date(2026, 1, 1), date(2026, 1, 31), rent=1)
		house = make_budget(self.user, date(2025, 6, 1), date(2027, 6, 1), rent=1, name='House')
		change_status(monthly, BudgetStatus.ACTIVE)
		change_status(house, BudgetStatus.ACTIVE)
		owner = BudgetOwner(user=self.user)
		self.assertEqual(list(active_budgets(owner, date(2026, 1, 15))), [monthly, house])
		self.assertEqual(list(active_budgets(owner, date(2026, 2, 1))), [house])
		self.assertEqual(list(active_budgets(owner, date(2028, 1, 1))), [])

	def test_transitions(self):
		budget = make_budget(self.user, date(2026, 1, 1), date(2026, 1, 31), rent=1)
		with self.assertRaises(GraphQLError):
			change_status(budget, BudgetStatus.CLOSED)
		change_status(budget, BudgetStatus.ACTIVE)
		change_status(budget, BudgetStatus.CLOSED)
		with self.assertRaises(GraphQLError):
			change_status(budget, 'approved')

	def test_budget_with_transactions_cannot_go_back_to_draft(self):
		budget = make_budget(
			self.user, date(2026, 1, 1), date(2026, 1, 31), status=BudgetStatus.ACTIVE, rent=1)
		make_store(self.user, 10, date(2026, 1, 2), item_by_name(self.user, 'rent'), budget=budget)
		with self.assertRaisesMessage(GraphQLError, 'close it instead'):
			change_status(budget, BudgetStatus.DRAFT)

	def test_duplicate_name_rejected(self):
		make_budget(self.user, date(2026, 1, 1), date(2026, 1, 31), name='November')
		dup = Budget(
			user=self.user, name='november', start_date=date(2027, 1, 1), end_date=date(2027, 1, 2))
		with self.assertRaises(GraphQLError):
			validate_budget(dup)


class LegacyMigrationTests(TestCase):
	"""Runs the 0002 data copy against legacy rows built with the old models."""

	def setUp(self):
		self.user = make_user()
		self.other = make_user()
		self.admin = make_user(is_superuser=True)
		self.today = date(2026, 11, 14)

		self.sys_transport = old.DefaultBudgetLine.objects.create(name='Transport')
		self.sys_disabled = old.DefaultBudgetLine.objects.create(name='Water', enabled=False)
		old.UserDefaultBudgetLine.objects.create(user=self.user, line=self.sys_transport)
		self.u_rent = old.UserBudgetLine.objects.create(
			name='Rent', user=self.user, amount=Decimal('200000'))

		self.past = old.Budget.objects.create(
			name='October', user=self.user, status='approved',
			start_date=date(2026, 10, 1), end_date=date(2026, 10, 31))
		self.current = old.Budget.objects.create(
			name='November', user=self.user, status='approved', household=None,
			start_date=date(2026, 11, 1), end_date=date(2026, 11, 30))
		self.draft = old.Budget.objects.create(
			name='December', user=self.user, status='pending',
			start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))

		def item(**kw):
			kw.setdefault('user', self.user)
			return old.BudgetItem.objects.create(**kw)

		self.i_transport = item(
			name='Transport', amount=30000, budget=self.current, d_budget_line=self.sys_transport)
		item(name='Transport extra', amount=20000, budget=self.current,
			d_budget_line=self.sys_transport)  # same item twice: summed
		self.i_rent = item(name='Rent', amount=200000, budget=self.current, u_budget_line=self.u_rent)
		self.i_free = item(name=' Gym ', amount=15000, budget=self.past)  # free text
		self.i_gym_again = item(name='gym', amount=1000, budget=self.current)  # same archived item
		item(name='transport', amount=7000, budget=self.past)  # free text, same as a common item
		self.i_netflix = item(name='Netflix', amount=12000, budget=None, is_recurring=True)
		item(name='Internet', amount=30000, budget=None, user=self.other)  # recurring, other user
		other_sys = old.DefaultBudgetLine.objects.create(name='Electricity')
		item(name='Electricity', amount=5000, budget=self.past, d_budget_line=other_sys)

		self.s_transport = make_store(
			self.user, 6000, date(2026, 11, 14), budget_item=self.i_transport)
		self.s_gym = make_store(self.user, 15000, date(2026, 10, 5), budget_item=self.i_free)
		self.s_netflix = make_store(self.user, 12000, date(2026, 11, 3), budget_item=self.i_netflix)
		self.s_plain = make_store(self.user, 999, date(2026, 11, 2))

		migrate_legacy_budgeting(django_apps, today=self.today, log=lambda *_: None)
		link_transactions_to_budgets(django_apps, log=lambda *_: None)

	def refresh_stores(self):
		for store in (self.s_transport, self.s_gym, self.s_netflix, self.s_plain):
			store.refresh_from_db()

	def test_lines_become_items_with_same_ids(self):
		transport = BudgetItem.objects.get(id=self.sys_transport.id)
		self.assertTrue(transport.is_system)
		self.assertFalse(BudgetItem.objects.get(id=self.sys_disabled.id).is_active)
		rent = BudgetItem.objects.get(id=self.u_rent.id)
		self.assertEqual(rent.user, self.user)
		self.assertEqual(rent.default_amount, Decimal('200000'))

	def test_recurring_items_become_the_superadmins_items(self):
		netflix = BudgetItem.objects.get(name='Netflix')
		self.assertEqual(netflix.user, self.admin)
		self.assertFalse(netflix.is_system)
		self.assertTrue(netflix.is_active)
		self.assertEqual(netflix.default_amount, Decimal('12000'))
		self.assertEqual(BudgetItem.objects.get(name='Internet').user, self.admin)

	def test_budgets_and_statuses(self):
		self.assertEqual(Budget.objects.get(id=self.past.id).status, BudgetStatus.CLOSED)
		current = Budget.objects.get(id=self.current.id)
		self.assertEqual(current.status, BudgetStatus.ACTIVE)
		self.assertEqual(current.user, self.user)
		self.assertIsNone(current.household)
		self.assertEqual(Budget.objects.get(id=self.draft.id).status, BudgetStatus.DRAFT)

	def test_items_in_budgets_become_allocations(self):
		gym = BudgetItem.objects.get(user=self.user, name='Gym')
		current = {a.item_id: a.amount for a in BudgetAllocation.objects.filter(budget=self.current.id)}
		self.assertEqual(current, {
			self.sys_transport.id: Decimal('50000'),
			self.u_rent.id: Decimal('200000'),
			gym.id: Decimal('1000'),
		})
		past = {a.item.name: a.amount for a in BudgetAllocation.objects.filter(budget=self.past.id)}
		# free-text 'transport' reuses the common item
		self.assertEqual(past, {
			'Gym': Decimal('15000'), 'Transport': Decimal('7000'), 'Electricity': Decimal('5000')})

	def test_items_only_known_from_old_budgets_are_archived(self):
		gym = BudgetItem.objects.get(user=self.user, name='Gym')  # one item for both budgets
		self.assertFalse(gym.is_active)
		self.assertNotIn(gym, BudgetOwner(user=self.user).usable_items())

	def test_transactions_keep_their_budget_and_item(self):
		self.refresh_stores()
		self.assertEqual(
			(self.s_transport.item_id, self.s_transport.budget_id),
			(self.sys_transport.id, self.current.id))
		self.assertEqual((self.s_gym.item.name, self.s_gym.budget_id), ('Gym', self.past.id))
		self.assertEqual((self.s_netflix.item.name, self.s_netflix.budget_id), ('Netflix', None))
		self.assertEqual((self.s_plain.item_id, self.s_plain.budget_id), (None, None))

	def test_used_system_items_are_enabled_for_the_user(self):
		owner = BudgetOwner(user=self.user)
		names = set(owner.usable_items().values_list('name', flat=True))
		self.assertEqual(names, {'Transport', 'Rent', 'Electricity'})
		self.assertEqual(ItemActivation.objects.filter(user=self.other).count(), 0)

	def test_spending_after_migration(self):
		budget = Budget.objects.get(id=self.current.id)
		rows = {a.item.name: a.spent for a in allocations_with_spending(budget)}
		self.assertEqual(rows['Transport'], Decimal('6000'))
		past = Budget.objects.get(id=self.past.id)
		self.assertEqual({a.item.name: a.spent for a in allocations_with_spending(past)}['Gym'],
			Decimal('15000'))


class ScopeLegacyItemsTests(LegacyMigrationTests):
	"""0005: items inside old budgets become budget-only items; the catalogue stays."""

	def setUp(self):
		super().setUp()
		# Used after the revamp: a new item added to an old budget, and a new budget
		# planned with the superadmin's recurring item.
		self.later = BudgetItem.objects.create(name='Savings', user=self.user)
		BudgetAllocation.objects.create(budget_id=self.draft.id, item=self.later, amount=5)
		netflix = BudgetItem.objects.get(name='Netflix')
		self.new_budget = make_budget(self.admin, date(2027, 1, 1), date(2027, 1, 31))
		BudgetAllocation.objects.create(budget=self.new_budget, item=netflix, amount=12000)
		cutoff = self.later.created_at
		BudgetItem.objects.filter(id=self.u_rent.id).update(name='House rent')  # renamed since
		BudgetItem.objects.filter(id=self.later.id).update(created_at=cutoff + timedelta(seconds=1))
		scope_legacy_budget_items(django_apps, created_before=cutoff, log=lambda *_: None)

	def rows(self, budget_id):
		return {a.item.name: (a.item.budget_id, a.amount)
			for a in BudgetAllocation.objects.filter(budget=budget_id).select_related('item')}

	def test_items_in_old_budgets_become_budget_only(self):
		current = self.rows(self.current.id)
		self.assertEqual(current, {
			'Transport': (self.current.id, Decimal('50000')),
			'House rent': (self.current.id, Decimal('200000')),
			'Gym': (self.current.id, Decimal('1000')),
		})
		past = self.rows(self.past.id)
		self.assertEqual({k: v[0] for k, v in past.items()}, {
			'Gym': self.past.id, 'Transport': self.past.id, 'Electricity': self.past.id})

	def test_catalogue_items_stay(self):
		self.assertTrue(BudgetItem.objects.get(id=self.sys_transport.id).is_system)
		self.assertEqual(BudgetItem.objects.get(id=self.u_rent.id).kind, 'recurring')
		self.assertFalse(BudgetAllocation.objects.filter(item_id=self.u_rent.id).exists())
		self.assertEqual(BudgetItem.objects.get(name='Netflix', budget__isnull=True).user, self.admin)
		owner = BudgetOwner(user=self.user)
		self.assertEqual(
			set(owner.usable_items().values_list('name', flat=True)),
			{'Transport', 'House rent', 'Electricity', 'Savings'})  # Savings: made after the revamp

	def test_items_added_after_the_revamp_are_kept(self):
		self.assertEqual(self.rows(self.draft.id), {'Savings': (None, Decimal('5'))})
		self.assertEqual(self.rows(self.new_budget.id), {'Netflix': (None, Decimal('12000'))})

	def test_unused_archived_items_are_removed(self):
		self.assertFalse(BudgetItem.all_objects.filter(
			user=self.user, name='Gym', budget__isnull=True, is_active=False).exists())

	def test_transactions_follow_their_items(self):
		self.refresh_stores()
		self.assertEqual(self.s_transport.item.budget_id, self.current.id)
		self.assertEqual(self.s_transport.budget_id, self.current.id)
		self.assertEqual((self.s_gym.item.budget_id, self.s_gym.budget_id), (self.past.id, self.past.id))
		self.assertEqual((self.s_netflix.item.name, self.s_netflix.item.budget_id), ('Netflix', None))

	def test_spending_after_migration(self):
		budget = Budget.objects.get(id=self.current.id)
		rows = {a.item.name: a.spent for a in allocations_with_spending(budget)}
		self.assertEqual(rows['Transport'], Decimal('6000'))

	def test_runs_twice_without_changes(self):
		before = BudgetItem.all_objects.count()
		scope_legacy_budget_items(
			django_apps, created_before=self.later.created_at, log=lambda *_: None)
		self.assertEqual(BudgetItem.all_objects.count(), before)

	# Inherited checks that describe the state before 0005
	test_items_in_budgets_become_allocations = None
	test_items_only_known_from_old_budgets_are_archived = None
	test_transactions_keep_their_budget_and_item = None
	test_used_system_items_are_enabled_for_the_user = None
