from django.db import migrations


class Migration(migrations.Migration):
	"""Linked the transactions copied from legacy budgeting to their budgets. Nothing to do
	since legacy budgeting was removed (see 0002)."""

	dependencies = [
		('budgets', '0002_copy_legacy_budgeting'),
		('stores', '0007_store_budget'),
	]

	operations = [
		migrations.RunPython(migrations.RunPython.noop, migrations.RunPython.noop),
	]
