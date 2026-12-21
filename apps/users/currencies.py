"""
Which currency money is in.

Every household has a base currency (Household.base_currency). Each member's
UserSettings.base_currency is a copy of their household's, kept in step by
sync_member_settings, so emails and the UI read it from the user's settings.

- Money that belongs to a household (its transactions, assets, budgets) is in the
  household's base currency.
- Money that belongs to a user alone (their own budgets and budget items) is in the user's copy.
- Money with no owner (system budget items) is in SYSTEM_CURRENCY.
Money records keep the currency they were typed in too: see d2dstore.models.MoneyMixin.
"""
from typing import Optional

from django.conf import settings
from graphql import GraphQLError

from apps.users.models import Currency, UserSettings
from d2dstore.models import MoneyError

# Name, symbol and decimal places for currencies created without an admin filling them in
KNOWN_CURRENCIES = {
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


def get_or_create_currency(code: str) -> Currency:
	"""The Currency row for an ISO code, created (from KNOWN_CURRENCIES when listed) if missing."""
	code = code.strip().upper()
	name, symbol, minor_unit = KNOWN_CURRENCIES.get(code, (code, '', 2))
	currency, _ = Currency.objects.get_or_create(
		code=code, defaults={'name': name, 'symbol': symbol, 'minor_unit': minor_unit})
	return currency


def system_currency() -> Currency:
	return get_or_create_currency(settings.SYSTEM_CURRENCY)


def home_household(user_id):
	"""The household a user's own settings follow: the one they created, else the one they
	joined first. None for a user in no household."""
	from apps.households.models import Household  # pylint: disable=import-outside-toplevel  # households imports users

	households = Household.objects.filter(family__user_id=user_id, family__deleted_at=None)
	return (households.filter(created_by_id=user_id).order_by('created_at').first()
		or households.order_by('family__created_at').first())


def user_base_currency(user_id) -> Currency:
	"""The base currency of a user's own money: their settings' copy, else their home
	household's, else SYSTEM_CURRENCY."""
	user_settings = UserSettings.objects.filter(
		user_id=user_id).select_related('base_currency').first()
	if user_settings and user_settings.base_currency:
		return user_settings.base_currency
	household = home_household(user_id)
	return household.base_currency if household else system_currency()


def base_currency_for(user_id=None, household_id=None) -> Currency:
	"""The base currency of money owned by `household_id`, else by `user_id`, else by no one."""
	from apps.households.models import Household  # pylint: disable=import-outside-toplevel

	if household_id:
		household = Household.all_objects.filter(pk=household_id).select_related('base_currency').first()
		if household:
			return household.base_currency
	if user_id:
		return user_base_currency(user_id)
	return system_currency()


def sync_member_settings(household, user_ids: Optional[list] = None) -> None:
	"""Copy the household's base currency into its members' settings (only `user_ids` when
	given), creating settings for members who never saved theirs."""
	from apps.household_members.models import HouseholdMember  # pylint: disable=import-outside-toplevel

	members = HouseholdMember.objects.filter(household=household)
	if user_ids is not None:
		members = members.filter(user_id__in=user_ids)
	for user_id in members.values_list('user_id', flat=True):
		UserSettings.objects.update_or_create(
			user_id=user_id, defaults={'base_currency_id': household.base_currency_id})


def find_currency(code) -> Currency:
	"""An active currency by ISO code ('usd' or 'USD'). Raises MoneyError for any other."""
	currency = Currency.objects.filter(code__iexact=str(code or '').strip(), is_active=True).first()
	if currency is None:
		raise MoneyError(f'Unknown currency: {code}')
	return currency


def apply_money(record, amount, currency=None, rate=None, on=None) -> None:
	"""MoneyMixin.set_money from GraphQL arguments: `currency` is an ISO code (the base
	currency when empty) and `rate` the one the user confirmed, if any. Errors become
	GraphQLErrors for the user."""
	try:
		record.set_money(amount, find_currency(currency) if currency else None, rate, on)
	except MoneyError as error:
		raise GraphQLError(str(error)) from error
