import graphene
import graphql_jwt
from django.conf import settings
from graphene_django.debug import DjangoDebug

from apps.behavior_ip.schema.mutations import BehaviorMutations
from apps.behavior_ip.schema.queries import BehaviorQuery
from apps.budgets.schema.mutations import BudgetMutations
from apps.budgets.schema.queries import BudgetQuery
from apps.households.schema.mutations import HouseholdMutations
from apps.households.schema.queries import HouseholdQuery
from apps.manage_system.schema.mutations import ManageSystemMutations
from apps.stores.schema.queries import StoreQuery
from apps.properties.schema.queries import PropertyQuery
from apps.properties.schema.mutations import PropertyMutations
from apps.recurring.schema.mutations import RecurringMutations
from apps.recurring.schema.queries import RecurringQuery
from apps.stores.schema.mutations import StoreMutations
from apps.users.schema.mutations import UserMutations
from apps.users.schema.queries import UserQuery
from apps.manage_system.schema.queries import ManageSystemQuery


class AppQuery(
	UserQuery,
	StoreQuery,
	PropertyQuery,
	ManageSystemQuery,
	HouseholdQuery,
	BudgetQuery,
	RecurringQuery,
	BehaviorQuery,
	graphene.ObjectType
):
	# Exposes raw SQL, so only available in development
	if settings.DEBUG:
		debug = graphene.Field(DjangoDebug, name="_debug")


class AppMutations(
	StoreMutations,
	UserMutations,
	PropertyMutations,
	ManageSystemMutations,
	HouseholdMutations,
	BudgetMutations,
	RecurringMutations,
	BehaviorMutations,
	graphene.ObjectType
):
	verify_token = graphql_jwt.Verify.Field()


schema = graphene.Schema(query=AppQuery, mutation=AppMutations)
