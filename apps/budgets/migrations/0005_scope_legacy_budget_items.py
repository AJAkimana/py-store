from django.db import migrations


class Migration(migrations.Migration):
	"""Turned the items inside budgets copied from legacy budgeting into budget-only items.
	Nothing to do since legacy budgeting was removed (see 0002)."""

	dependencies = [
		('budgets', '0004_budget_scoped_items'),
		('budgeting', '0009_userdefaultbudgetline'),
		('stores', '0008_store_budget_protect'),
	]

	operations = [
		migrations.RunPython(migrations.RunPython.noop, migrations.RunPython.noop),
	]
