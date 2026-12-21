# The user's "default currency" becomes a copy of their household's base currency
# (apps/users/currencies.py), and common currencies are seeded so households have one.
import django.db.models.deletion
from django.db import migrations, models

# A copy of apps.users.currencies.KNOWN_CURRENCIES at the time of writing: migrations don't
# import app code that may change later
CURRENCIES = {
	'RWF': ('Rwandan Franc', 'FRw', 0),
	'USD': ('US Dollar', '$', 2),
	'EUR': ('Euro', '€', 2),
	'GBP': ('British Pound', '£', 2),
	'KES': ('Kenyan Shilling', 'KSh', 2),
	'UGX': ('Ugandan Shilling', 'USh', 0),
	'TZS': ('Tanzanian Shilling', 'TSh', 2),
	'BIF': ('Burundian Franc', 'FBu', 0),
	'CDF': ('Congolese Franc', 'FC', 2),
	'ZAR': ('South African Rand', 'R', 2),
	'NGN': ('Nigerian Naira', '₦', 2),
	'CNY': ('Chinese Yuan', '¥', 2),
	'INR': ('Indian Rupee', '₹', 2),
	'RUB': ('Russian Ruble', '₽', 2),
}


def seed_currencies(apps, schema_editor):
	"""Add the common currencies that are missing; existing rows are left as admins set them."""
	Currency = apps.get_model('users', 'Currency')
	for code, (name, symbol, minor_unit) in CURRENCIES.items():
		Currency._base_manager.get_or_create(
			code=code, defaults={'name': name, 'symbol': symbol, 'minor_unit': minor_unit})


class Migration(migrations.Migration):

	dependencies = [
		('users', '0011_exchange_rates'),
	]

	operations = [
		migrations.RenameField('usersettings', 'default_currency', 'base_currency'),
		migrations.AlterField(
			model_name='usersettings',
			name='base_currency',
			field=models.ForeignKey(
				blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+',
				to='users.currency', help_text='The household base currency every amount is stored in.'),
		),
		migrations.RunPython(seed_currencies, migrations.RunPython.noop),
	]
