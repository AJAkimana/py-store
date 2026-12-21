from datetime import date
from decimal import Decimal
from itertools import count

from django.db import IntegrityError, transaction
from django.test import TestCase
from graphql import GraphQLError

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
