from django.db import models
from django.utils.timezone import now

from app_utils.constants import STORE_CHOICES
from apps.households.models import Household
from apps.properties.models import Property
from apps.users.currencies import base_currency_for
from apps.users.models import User
from d2dstore.models import MONEY_DECIMAL_PLACES, MONEY_MAX_DIGITS, BaseModel, MoneyMixin


class Store(MoneyMixin, BaseModel):
	# In the household's base currency; MoneyMixin keeps the amount as typed
	amount = models.DecimalField(max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES)
	record_type = models.CharField(
		max_length=20,
		choices=STORE_CHOICES,
		default='use'
	)
	is_property = models.BooleanField(default=False)
	is_inflow = models.BooleanField(default=False)
	description = models.CharField(max_length=200, default='*Home expense')
	notes = models.TextField(blank=True, default='')
	action_date = models.DateField(blank=False, null=False, default=now)
	user = models.ForeignKey(
		User, related_name='stores', on_delete=models.PROTECT)
	property = models.ForeignKey(
		Property, related_name='stores', on_delete=models.PROTECT, null=True)
	household = models.ForeignKey(
		Household, related_name='stores', on_delete=models.PROTECT, null=True)
	# The budget item this expense is for
	item = models.ForeignKey(
		'budgets.BudgetItem', related_name='stores', on_delete=models.PROTECT, null=True, blank=True)
	# The budget this expense counts toward; budgets may overlap, so it is chosen explicitly.
	# A budget with transactions can't be deleted (close it instead).
	budget = models.ForeignKey(
		'budgets.Budget', related_name='stores', on_delete=models.PROTECT, null=True, blank=True)

	class Meta:
		db_table = "stores"
		ordering = ['-action_date']
		unique_together = ['description', 'action_date', 'user']

	def __str__(self):
		return f"{self.description} Amount: {self.amount}"

	def money_base_currency(self):
		return base_currency_for(user_id=self.user_id, household_id=self.household_id)


class RecurringStore(BaseModel):
	name = models.CharField(max_length=200)
	user = models.ForeignKey(
		User, related_name='recurring_stores', on_delete=models.PROTECT)

	class Meta:
		db_table = 'recurring_stores'
		ordering = ['name']
		unique_together = ['name', 'user']
