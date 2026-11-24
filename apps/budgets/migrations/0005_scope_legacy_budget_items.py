from django.db import migrations


def forwards(apps, schema_editor):
	from apps.budgets.legacy import scope_legacy_budget_items
	scope_legacy_budget_items(apps, schema_editor)


class Migration(migrations.Migration):
	"""Old items inside a budget become budget-only items of that budget.
	Not reversible: budget-only items can't be told back to the items they replaced."""

	dependencies = [
		('budgets', '0004_budget_scoped_items'),
		('budgeting', '0009_userdefaultbudgetline'),
		('stores', '0008_store_budget_protect'),
	]

	operations = [
		migrations.RunPython(forwards, migrations.RunPython.noop),
	]
