"""
GraphQL for changing a household's base currency (apps/households/currency_change.py).
Each takes an optional householdId: the user's home household when empty.
"""
# pylint: disable=no-self-argument  # resolvers get the parent object, not self
from datetime import date

import graphene
from graphql import GraphQLError
from graphql_jwt.decorators import login_required

from app_utils.model_types.store import HouseholdType
from app_utils.model_types.user import CurrencyType
from apps.household_members.helpers import get_user_household
from apps.households import currency_change
from apps.households.currency_change import KINDS, CurrencyChangeError
from apps.users.currencies import home_household


class CurrencyRateType(graphene.ObjectType):
	currency = graphene.String(required=True, description='ISO code converted from')
	rate = graphene.Float(required=True, description='Units of the new base currency per 1 currency')
	date = graphene.Date(required=True)


class ConvertedCountType(graphene.ObjectType):
	kind = graphene.String(
		required=True, description='transactions | assets | asset_details | budget_items | budget_allocations')
	exact = graphene.Int(required=True, description='Typed in the new currency: back to what was typed')
	saved_rate = graphene.Int(
		required=True, description='Saved while the new currency was the base: at the rate saved then')
	current_rate = graphene.Int(required=True, description="Converted at today's rate")
	total = graphene.Int(required=True)


class MoneyTotalsType(graphene.ObjectType):
	income = graphene.Float(required=True)
	expenses = graphene.Float(required=True)
	assets = graphene.Float(required=True)
	planned = graphene.Float(required=True, description='Planned in budgets')


class ChangeBlockerType(graphene.ObjectType):
	member = graphene.String(required=True)
	household = graphene.String(required=True, description='Their other household')


class BaseCurrencyChangePreviewType(graphene.ObjectType):
	from_currency = graphene.Field(CurrencyType, required=True)
	to_currency = graphene.Field(CurrencyType, required=True)
	rates = graphene.List(graphene.NonNull(CurrencyRateType), required=True)
	counts = graphene.List(graphene.NonNull(ConvertedCountType), required=True)
	totals_before = graphene.Field(MoneyTotalsType, required=True)
	totals_after = graphene.Field(MoneyTotalsType, required=True)
	blockers = graphene.List(
		graphene.NonNull(ChangeBlockerType), required=True,
		description='While not empty the change is refused')
	token = graphene.String(description='Pass to changeBaseCurrency within 30 minutes; empty while blocked')


class BaseCurrencyChangeType(graphene.ObjectType):
	id = graphene.ID(required=True)
	from_currency = graphene.Field(CurrencyType, required=True)
	to_currency = graphene.Field(CurrencyType, required=True)
	rates = graphene.List(graphene.NonNull(CurrencyRateType), required=True)
	counts = graphene.List(graphene.NonNull(ConvertedCountType), required=True)
	totals_before = graphene.Field(MoneyTotalsType, required=True)
	totals_after = graphene.Field(MoneyTotalsType, required=True)
	changed_by = graphene.String()
	created_at = graphene.DateTime(required=True)

	def resolve_rates(change, info):
		return [{'currency': code, 'rate': rate, 'date': date.fromisoformat(day)}
			for code, (rate, day) in change.rates.items()]

	def resolve_counts(change, info):
		return _counts(change.counts)

	def resolve_changed_by(change, info):
		user = change.changed_by
		return (f'{user.first_name} {user.last_name}'.strip() or user.email) if user else None


def _counts(counts):
	return [{'kind': kind, **counts[kind], 'total': sum(counts[kind].values())}
		for kind in KINDS if kind in counts]


def _household(user, household_id):
	if household_id:
		return get_user_household(user, household_id)
	household = home_household(user.id)
	if household is None:
		raise GraphQLError('No household set yet')
	return household


class CurrencyChangeQuery(graphene.ObjectType):
	base_currency_change_preview = graphene.Field(
		BaseCurrencyChangePreviewType,
		currency=graphene.String(required=True, description='ISO code of the new base currency'),
		household_id=graphene.ID(),
		description='What changing the base currency would convert, before confirming it.')
	base_currency_changes = graphene.List(
		graphene.NonNull(BaseCurrencyChangeType), required=True, household_id=graphene.ID())

	@login_required
	def resolve_base_currency_change_preview(self, info, currency, household_id=None):
		user = info.context.user
		try:
			preview = currency_change.preview(user, _household(user, household_id), currency)
		except CurrencyChangeError as error:
			raise GraphQLError(str(error)) from error
		return {
			'from_currency': preview.from_currency, 'to_currency': preview.to_currency,
			'rates': [{'currency': code, 'rate': rate, 'date': day}
				for code, (rate, day) in preview.rates.items()],
			'counts': _counts(preview.counts),
			'totals_before': preview.totals_before, 'totals_after': preview.totals_after,
			'blockers': [{'member': member, 'household': other} for member, other in preview.blockers],
			'token': preview.token,
		}

	@login_required
	def resolve_base_currency_changes(self, info, household_id=None):
		household = _household(info.context.user, household_id)
		return household.currency_changes.select_related('from_currency', 'to_currency', 'changed_by')


class ChangeBaseCurrency(graphene.Mutation):
	"""Convert every amount of the household into a new base currency, with the rates of a
	preview (baseCurrencyChangePreview)."""
	message = graphene.String()
	change = graphene.Field(BaseCurrencyChangeType)
	household = graphene.Field(HouseholdType)

	class Arguments:
		token = graphene.String(required=True, description="The preview's token")
		household_id = graphene.ID()

	@login_required
	def mutate(self, info, token, household_id=None):
		user = info.context.user
		household = _household(user, household_id)
		try:
			record = currency_change.change(user, household, token)
		except CurrencyChangeError as error:
			raise GraphQLError(str(error)) from error
		household.refresh_from_db()
		return ChangeBaseCurrency(
			message=f'Every amount is now in {record.to_currency.code}', change=record, household=household)


class CurrencyChangeMutations(graphene.ObjectType):
	change_base_currency = ChangeBaseCurrency.Field()
