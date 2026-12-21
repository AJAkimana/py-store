from django.db import migrations

LEGACY_MODELS = ('DefaultBudgetLine', 'UserDefaultBudgetLine', 'UserBudgetLine', 'Budget', 'BudgetItem')


def forwards(apps, schema_editor):
	"""This copied the legacy `apps.budgeting` data into this app. The copy code was removed with
	legacy budgeting; every database that had legacy data has run it. A database that still
	holds legacy data here hasn't: refuse rather than drop that data later."""
	for name in LEGACY_MODELS:
		if apps.get_model('budgeting', name)._base_manager.exists():
			raise RuntimeError(
				'Legacy budgeting data was never copied into budgets. Deploy a release from before '
				'legacy budgeting was removed and run its migrations first.')


class Migration(migrations.Migration):

	dependencies = [
		('budgets', '0001_initial'),
		('budgeting', '0009_userdefaultbudgetline'),
		('stores', '0006_store_item'),
	]

	operations = [
		migrations.RunPython(forwards, migrations.RunPython.noop),
	]
