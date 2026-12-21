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

	def save(self, *args, **kwargs):
		if self.base_currency_id is None:
			# pylint: disable-next=import-outside-toplevel  # currencies imports this module
			from apps.users.currencies import system_currency, user_base_currency
			self.base_currency = (
				user_base_currency(self.created_by_id) if self.created_by_id else system_currency())
		super().save(*args, **kwargs)
