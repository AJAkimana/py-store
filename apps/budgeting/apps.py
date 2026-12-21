from django.apps import AppConfig


class BudgetingConfig(AppConfig):
	"""Legacy budgeting: kept only for its migrations (see models.py)."""
	default_auto_field = 'django.db.models.BigAutoField'
	name = 'apps.budgeting'
