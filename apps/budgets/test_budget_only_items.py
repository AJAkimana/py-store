"""Budget-only items: created while planning one budget, and only part of that budget."""
from apps.budgets.models import BudgetItem, ItemActivation
from apps.budgets.test_api import CREATE_BUDGET, CREATE_ITEM, CREATE_STORE, ITEMS, GraphQLTestCase

BUDGET_ITEMS_OF = '''
query($id: ID!) { budget(id: $id) { allocations { amount item { id name kind budgetId } } } }'''
SET_ALLOCATIONS = '''
mutation($id: ID!, $allocations: [AllocationInput!]!) {
  setBudgetAllocations(budgetId: $id, allocations: $allocations) { budget { allocated } }
}'''
COPY_BUDGET = '''
mutation($id: ID!) {
  copyBudget(id: $id, name: "Dec", startDate: "2026-12-01", endDate: "2026-12-31") { budget { id } }
}'''
MAKE_RECURRING = '''
mutation($id: ID!) { makeBudgetItemRecurring(id: $id) { item { kind budgetId } } }'''
DELETE_ITEM = 'mutation($id: ID!) { deleteBudgetItem(id: $id) { archived } }'
DELETE_BUDGET = 'mutation($id: ID!) { deleteBudget(id: $id) { message } }'


class BudgetOnlyItemTests(GraphQLTestCase):
	def setUp(self):
		super().setUp()
		self.rent = BudgetItem.objects.create(name='Rent', user=self.user)

	def create(self, allocations, status='draft', name='Nov'):
		data = self.ok(
			CREATE_BUDGET, name=name, start='2026-11-01', end='2026-11-30', status=status,
			allocations=allocations)
		return data['createBudget']['budget']['id']

	def items_of(self, budget_id):
		rows = self.ok(BUDGET_ITEMS_OF, id=budget_id)['budget']['allocations']
		return {row['item']['name']: row for row in rows}

	def store(self, item_id, budget_id=None):
		return self.run_gql(
			CREATE_STORE, amount=100, date='2026-11-05', desc=f'Expense {budget_id}',
			household=str(self.household.id), itemId=item_id, budgetId=budget_id)

	def test_created_with_the_budget_and_kept_out_of_the_catalogue(self):
		budget_id = self.create(
			[{'itemId': str(self.rent.id), 'amount': 200000},
			 {'name': ' Wedding gift ', 'amount': 50000}],
			status='active')
		items = self.items_of(budget_id)
		self.assertEqual(items['Rent']['item']['kind'], 'recurring')
		gift = items['Wedding gift']['item']
		self.assertEqual((gift['kind'], gift['budgetId']), ('budget', budget_id))

		self.assertEqual({i['name'] for i in self.ok(ITEMS)['budgetItems']}, {'Rent'})
		self.assertEqual({i['name'] for i in self.ok(ITEMS, all=True)['budgetItems']}, {'Rent'})

		# Expenses can use it within its budget, not as a free-standing tag
		linked = self.store(gift['id'], budget_id)
		self.assertIsNone(linked.errors, linked.errors)
		self.assertIn('Invalid budget item', str(self.store(gift['id']).errors[0]))

	def test_rows_need_an_item_or_a_unique_name(self):
		message = self.error(
			CREATE_BUDGET, name='Nov', start='2026-11-01', end='2026-11-30',
			allocations=[{'itemId': str(self.rent.id), 'amount': 1}, {'name': 'rent', 'amount': 2}])
		self.assertIn('appears twice', message)
		message = self.error(
			CREATE_BUDGET, name='Nov', start='2026-11-01', end='2026-11-30',
			allocations=[{'name': 'Party', 'amount': 1}, {'name': ' party ', 'amount': 2}])
		self.assertIn('appears twice', message)
		message = self.error(
			CREATE_BUDGET, name='Nov', start='2026-11-01', end='2026-11-30',
			allocations=[{'amount': 2}])
		self.assertIn('needs an item or a name', message)

	def test_rename_and_remove_in_the_editor(self):
		budget_id = self.create([{'name': 'Party', 'amount': 10}])
		party_id = self.items_of(budget_id)['Party']['item']['id']
		self.ok(SET_ALLOCATIONS, id=budget_id, allocations=[
			{'itemId': party_id, 'name': 'Birthday party', 'amount': 20}])
		self.assertEqual(self.items_of(budget_id)['Birthday party']['amount'], 20)

		self.ok(SET_ALLOCATIONS, id=budget_id, allocations=[
			{'itemId': str(self.rent.id), 'amount': 5}])
		self.assertFalse(BudgetItem.all_objects.filter(id=party_id).exists())

	def test_other_budgets_cannot_use_it(self):
		nov = self.create([{'name': 'Party', 'amount': 10}])
		party_id = self.items_of(nov)['Party']['item']['id']
		dec = self.create([], name='Dec')
		self.assertIn('Invalid budget item', self.error(
			SET_ALLOCATIONS, id=dec, allocations=[{'itemId': party_id, 'amount': 1}]))

	def test_copy_makes_fresh_budget_only_items(self):
		nov = self.create([
			{'itemId': str(self.rent.id), 'amount': 1}, {'name': 'Party', 'amount': 10}])
		dec = self.ok(COPY_BUDGET, id=nov)['copyBudget']['budget']['id']
		nov_party = self.items_of(nov)['Party']['item']
		dec_items = self.items_of(dec)
		self.assertNotEqual(nov_party['id'], dec_items['Party']['item']['id'])
		self.assertEqual(dec_items['Party']['item']['budgetId'], dec)
		self.assertEqual(dec_items['Party']['amount'], 10)
		self.assertEqual(dec_items['Rent']['item']['id'], str(self.rent.id))

	def test_make_recurring(self):
		budget_id = self.create([{'name': 'Gym', 'amount': 10}])
		gym_id = self.items_of(budget_id)['Gym']['item']['id']
		item = self.ok(MAKE_RECURRING, id=gym_id)['makeBudgetItemRecurring']['item']
		self.assertEqual(item, {'kind': 'recurring', 'budgetId': None})
		self.assertIn('Gym', {i['name'] for i in self.ok(ITEMS)['budgetItems']})
		self.assertIn('already offered', self.error(MAKE_RECURRING, id=gym_id))

		# A budget-only item that clashes (eg: from old budgets) can't be kept
		other = self.create([{'name': 'Yoga', 'amount': 1}], name='Other')
		BudgetItem.objects.filter(budget_id=other).update(name='Rent')
		rent_copy = self.items_of(other)['Rent']['item']['id']
		self.assertIn('already one of your items', self.error(MAKE_RECURRING, id=rent_copy))

	def test_new_items_can_be_kept_for_future_budgets(self):
		BudgetItem.objects.create(name='Transport')  # a common item
		budget_id = self.create([
			{'name': 'Gym', 'amount': 15000, 'recurring': True},
			{'name': 'Party', 'amount': 10}])
		items = self.items_of(budget_id)
		self.assertEqual(items['Gym']['item']['kind'], 'recurring')
		self.assertEqual(items['Party']['item']['kind'], 'budget')
		gym = BudgetItem.objects.get(id=items['Gym']['item']['id'])
		self.assertEqual(gym.default_amount, 15000)
		self.assertEqual({i['name'] for i in self.ok(ITEMS)['budgetItems']}, {'Rent', 'Gym'})

		for name in ('rent', 'transport'):
			message = self.error(
				CREATE_BUDGET, name=f'B {name}', start='2026-11-01', end='2026-11-30',
				allocations=[{'name': name, 'amount': 1, 'recurring': True}])
			self.assertIn('then pick it' if name == 'transport' else 'pick it from the list', message)

		# Promote an existing budget-only row from the editor
		party_id = items['Party']['item']['id']
		self.ok(SET_ALLOCATIONS, id=budget_id, allocations=[
			{'itemId': items['Gym']['item']['id'], 'amount': 15000},
			{'itemId': party_id, 'amount': 40, 'recurring': True}])
		party = BudgetItem.objects.get(id=party_id)
		self.assertEqual((party.kind, party.default_amount), ('recurring', 40))

	def test_names_are_unique_across_the_three_kinds(self):
		common = BudgetItem.objects.create(name='Transport')
		BudgetItem.objects.create(name='Old gym', user=self.user, is_active=False)

		def new_row(name, **extra):
			return self.run_gql(
				CREATE_BUDGET, name=f'B {name}', start='2026-11-01', end='2026-11-30',
				allocations=[{'name': name, 'amount': 1, **extra}])

		self.assertIn('switch it on in Settings', str(new_row(' transport ').errors[0]))
		ItemActivation.objects.create(item=common, user=self.user)
		self.assertIn("common item; pick it from the list", str(new_row('TRANSPORT').errors[0]))
		self.assertIn('already one of your items', str(new_row('rent', recurring=True).errors[0]))
		self.assertIn('archived item', str(new_row('old   GYM').errors[0]))  # spaces collapsed

		# Renaming a budget-only row into a catalogue name is refused too
		budget_id = self.create([{'name': 'Party', 'amount': 10}])
		party_id = self.items_of(budget_id)['Party']['item']['id']
		message = self.error(SET_ALLOCATIONS, id=budget_id, allocations=[
			{'itemId': party_id, 'name': 'Rent', 'amount': 10}])
		self.assertIn('already one of your items', message)
		rename = 'mutation($id: ID!, $name: String) { updateBudgetItem(id: $id, name: $name) { item { name } } }'
		self.assertIn('already one of your items', self.error(rename, id=party_id, name='rent'))
		self.assertIn('common item', self.error(rename, id=str(self.rent.id), name='transport'))

		# Rows whose name hasn't changed are left alone, even if they clash (old budgets)
		BudgetItem.objects.filter(id=party_id).update(name='Rent')
		self.ok(SET_ALLOCATIONS, id=budget_id, allocations=[
			{'itemId': party_id, 'name': 'Rent', 'amount': 20}])

	def test_catalogue_mutations_leave_budget_only_items_alone(self):
		budget_id = self.create([{'name': 'Party', 'amount': 10}])
		party_id = self.items_of(budget_id)['Party']['item']['id']
		self.assertIn('remove it from the budget', self.error(DELETE_ITEM, id=party_id))
		self.ok(CREATE_ITEM, name='Party')  # a recurring item may share the name

	def test_deleting_the_budget_deletes_its_items(self):
		budget_id = self.create([{'name': 'Party', 'amount': 10}])
		party_id = self.items_of(budget_id)['Party']['item']['id']
		self.ok(DELETE_BUDGET, id=budget_id)
		self.assertFalse(BudgetItem.objects.filter(id=party_id).exists())
