from django.db import models

from apps.users.models import Currency, User
from d2dstore.models import BaseModel


class Household(BaseModel):
	name = models.CharField(blank=False, max_length=255, default='Our house')
	description = models.CharField(
		blank=False, max_length=255, default='Our family')
	created_by = models.ForeignKey(User, related_name='creator', on_delete=models.PROTECT, null=True)
	members = models.ManyToManyField(User, through='household_members.HouseholdMember')
	# Every amount of the household is stored in it; members' settings keep a copy
	# (apps/users/currencies.py). Changing it converts the household's money.
	base_currency = models.ForeignKey(
		Currency, on_delete=models.PROTECT, related_name='+',
		help_text='The currency every amount of the household is stored in.')

	def __str__(self):
		return self.name

	class Meta:
		db_table = "households"
		ordering = ['name']

	def save(self, *args, **kwargs):  # pylint: disable=arguments-differ
		if self.base_currency_id is None:
			# pylint: disable-next=import-outside-toplevel  # currencies imports this module
			from apps.users.currencies import system_currency, user_base_currency
			self.base_currency = (
				user_base_currency(self.created_by_id) if self.created_by_id else system_currency())
		super().save(*args, **kwargs)


class BaseCurrencyChange(BaseModel):
	"""
	A change of a household's base currency, kept so every converted amount can be explained
	(apps/households/currency_change.py). `rates` holds today's rates used, as
	{'USD': ['1450.25', '2026-12-21'], ...} (units of `to_currency` per 1 unit of each, and the
	rate's day); amounts typed in `to_currency` or saved while it was the base needed none.
	`rate_date` is the latest of those days.
	"""
	household = models.ForeignKey(Household, related_name='currency_changes', on_delete=models.CASCADE)
	from_currency = models.ForeignKey(Currency, on_delete=models.PROTECT, related_name='+')
	to_currency = models.ForeignKey(Currency, on_delete=models.PROTECT, related_name='+')
	rates = models.JSONField(default=dict, blank=True)
	rate_date = models.DateField(null=True, blank=True)
	counts = models.JSONField(default=dict, help_text='Records converted, by kind and rule.')
	totals_before = models.JSONField(default=dict)
	totals_after = models.JSONField(default=dict)
	changed_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')

	class Meta:
		db_table = 'household_currency_changes'
		ordering = ['-created_at']

	def __str__(self):
		return f'{self.household}: {self.from_currency.code} → {self.to_currency.code}'
