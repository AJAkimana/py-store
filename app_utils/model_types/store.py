import graphene
from graphene_django import DjangoObjectType

from apps.behavior_ip.models import Behavior
from apps.budgets.schema.types import BudgetItemType, BudgetType
from apps.household_members.models import HouseholdMember
from apps.households.models import Household
from apps.manage_system.models import Salary
from apps.stores.models import Store, RecurringStore
from app_utils.model_types.money import MoneyFields


class StoreType(MoneyFields, DjangoObjectType):
	class Meta:
		model = Store
		fields = '__all__'

	amount = graphene.Float(required=True)

	item = graphene.Field(BudgetItemType, description='The budget item this expense is for')
	budget = graphene.Field(BudgetType, description='The budget this expense counts toward')
	recurring_id = graphene.ID(description='The recurring transaction that posted it, if any')

	def resolve_recurring_id(self, info):
		# A missing reverse one-to-one raises an AttributeError subclass, so the default applies
		occurrence = getattr(self, 'occurrence', None)
		return occurrence.rule_id if occurrence else None


class RecurringStoreType(DjangoObjectType):
	class Meta:
		model = RecurringStore
		fields = '__all__'


class HouseholdType(DjangoObjectType):
	class Meta:
		model = Household
		fields = '__all__'


class HouseholdMemberType(DjangoObjectType):
	class Meta:
		model = HouseholdMember
		fields = '__all__'


class BehaviorType(DjangoObjectType):
	class Meta:
		model = Behavior
		fields = '__all__'


class PaginatorType(graphene.ObjectType):
	num_pages = graphene.Int()
	total_count = graphene.Int()


class AggregatedInOutFlow(graphene.ObjectType):
	inflow = graphene.Float()
	outflow = graphene.Float()
	diff = graphene.Float()


class StoreInputType(graphene.InputObjectType):
	amount = graphene.Float()
	record_type = graphene.String()
	is_property = graphene.Boolean()
	is_inflow = graphene.Boolean()
	action_date = graphene.Date()
	description = graphene.String()


class StorePaginatorType(PaginatorType):
	page_data = graphene.List(StoreType)
	aggregate = graphene.Field(AggregatedInOutFlow)


class RecurringStorePaginatorType(PaginatorType):
	page_data = graphene.List(RecurringStoreType)


class BehaviorPaginatorType(PaginatorType):
	page_data = graphene.List(BehaviorType)


class HouseholdPaginatorType(PaginatorType):
	page_data = graphene.List(HouseholdType)


class MonthType(graphene.ObjectType):
	label = graphene.String()
	value = graphene.Float()


class StoreRatioType(graphene.ObjectType):
	inflow = graphene.Float()
	outflow = graphene.Float()
	percent = graphene.Float()


class FacilityType(graphene.InputObjectType):
	is_constant = graphene.Boolean()
	amount = graphene.Float()
	percent_amount = graphene.Float()
	percent_field = graphene.String()


class SalaryType(DjangoObjectType):
	class Meta:
		model = Salary
		fields = '__all__'
# gross_salary = graphene.Float()
# net_salary = graphene.Float()
# net_pay = graphene.Float()
# pension = graphene.Float()
# maternity = graphene.Float()
# facilities = graphene.Float()
# tax = graphene.Float()


class SalaryPaginatorType(PaginatorType):
	page_data = graphene.List(SalaryType)
