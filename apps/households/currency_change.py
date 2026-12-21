"""
Changing a household's base currency converts all of its money.

What changes: every money record of the household (its transactions, assets and their details,
budgets and budget items) plus its members' own records that belong to no household (their
budgets and budget items follow their settings, a copy of the household's currency).
Soft-deleted records too, so a restored record is right. System budget items don't change.

Each record's new amount, computed from what was typed (MoneyMixin), never from the old amount,
so changes don't pile up rounding:
1. exact: typed in the new currency -> the typed amount.
2. saved rate: saved while the new currency was the base -> typed amount × the rate saved then.
3. current rate: anything else -> typed amount × today's rate from its currency.

The preview shows the rates and totals before and after, and hands out a signed token with
those rates; the change only runs with that token, so it uses exactly what the user saw.
It is refused while a member belongs to another household with another currency: their own
records and settings can follow only one.
"""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from django.core import signing
from django.db import transaction
from django.db.models import Case, Count, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Round

from apps.budgets.models import Budget, BudgetAllocation, BudgetItem
from apps.household_members.models import HouseholdMember
from apps.households.models import BaseCurrencyChange, Household
from apps.properties.models import PropDetail, Property
from apps.stores.models import Store
from apps.users.currencies import find_currency, sync_member_settings
from apps.users.exchange_rates import RateUnavailable, get_rate
from apps.users.models import Currency
from d2dstore.models import MONEY_DECIMAL_PLACES, MONEY_MAX_DIGITS, MoneyError

HOUSEHOLD_ADMIN_ACCESS_LEVEL = 1
TOKEN_SALT = 'apps.households.currency-change'
TOKEN_MAX_AGE = 30 * 60  # seconds a preview can be confirmed for
MONEY = DecimalField(max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES)

# kind -> (model, money field), in the order they are shown
KINDS = {
	'transactions': (Store, 'amount'),
	'assets': (Property, 'price'),
	'asset_details': (PropDetail, 'amount'),
	'budget_items': (BudgetItem, 'default_amount'),
	'budget_allocations': (BudgetAllocation, 'amount'),
}
RULES = ('exact', 'saved_rate', 'current_rate')


class CurrencyChangeError(Exception):
	"""The change can't be previewed or made; the message is meant for the user."""


@dataclass
class Preview:  # pylint: disable=too-many-instance-attributes
	household: Household
	from_currency: Currency
	to_currency: Currency
	rates: Dict[str, Tuple[Decimal, date]]  # currency code -> (rate to to_currency, its day)
	counts: Dict[str, Dict[str, int]]  # kind -> rule -> records
	totals_before: Dict[str, Decimal]
	totals_after: Dict[str, Decimal]
	blockers: List[Tuple[str, str]] = field(default_factory=list)  # (member, other household)
	token: Optional[str] = None  # empty while blocked


def can_change(user, household) -> bool:
	"""The household's creator; for households without one, its admin members."""
	if household.created_by_id:
		return household.created_by_id == user.id
	return HouseholdMember.objects.filter(
		household=household, user=user, access_level=HOUSEHOLD_ADMIN_ACCESS_LEVEL).exists()


def blockers(household, target) -> List[Tuple[str, str]]:
	"""Members who also belong to a household whose currency would then differ."""
	members = HouseholdMember.objects.filter(household=household).values('user_id')
	others = (HouseholdMember.objects.filter(user_id__in=members, household__deleted_at__isnull=True)
		.exclude(household=household).exclude(household__base_currency=target)
		.select_related('user', 'household').order_by('user__first_name'))
	return [(f'{m.user.first_name} {m.user.last_name}'.strip() or m.user.email, m.household.name)
		for m in others]


def preview(user, household, currency) -> Preview:
	"""What changing `household` to `currency` would do. Raises CurrencyChangeError."""
	target = _check(user, household, currency)
	scopes = _scopes(household)
	rates = _current_rates(scopes, target)
	result = Preview(
		household=household, from_currency=household.base_currency, to_currency=target, rates=rates,
		counts=_counts(scopes, target), totals_before=_totals(scopes),
		totals_after=_totals(scopes, target, {code: rate for code, (rate, _) in rates.items()}),
		blockers=blockers(household, target))
	if not result.blockers:
		result.token = signing.dumps({
			'household': str(household.id), 'from': household.base_currency.code, 'to': target.code,
			'rates': {code: [str(rate), day.isoformat()] for code, (rate, day) in rates.items()},
		}, salt=TOKEN_SALT)
	return result


def change(user, household, token) -> BaseCurrencyChange:  # pylint: disable=too-many-locals
	"""Convert the household's money with the rates of a preview's `token`."""
	try:
		data = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
	except signing.SignatureExpired as error:
		raise CurrencyChangeError('This preview has expired. Preview the change again.') from error
	except signing.BadSignature as error:
		raise CurrencyChangeError('Invalid preview. Preview the change again.') from error
	if data['household'] != str(household.id):
		raise CurrencyChangeError('Invalid preview. Preview the change again.')

	with transaction.atomic():
		household = Household.objects.select_for_update().select_related('base_currency').get(
			pk=household.pk)
		if household.base_currency.code != data['from']:
			raise CurrencyChangeError(
				'The base currency was changed since this preview. Preview the change again.')
		target = _check(user, household, data['to'])
		if blockers(household, target):
			raise CurrencyChangeError('A member now belongs to another household with another currency.')

		rates = {code: Decimal(rate) for code, (rate, _) in data['rates'].items()}
		days = [date.fromisoformat(day) for _, day in data['rates'].values()]
		rate_date = max(days) if days else None
		scopes = _scopes(household)
		ids = dict(Currency.objects.filter(code__in=rates).values_list('code', 'id'))
		for queryset in scopes.values():
			if queryset.filter(_current(target)).exclude(orig_currency_id__in=ids.values()).exists():
				raise CurrencyChangeError(
					'Amounts in another currency were added since this preview. Preview the change again.')

		counts, before = _counts(scopes, target), _totals(scopes)
		for kind, queryset in scopes.items():
			_convert(queryset, KINDS[kind][1], target, {ids[code]: rate for code, rate in rates.items()},
				data['rates'])
		record = BaseCurrencyChange.objects.create(
			household=household, from_currency=household.base_currency, to_currency=target,
			rates=data['rates'], rate_date=rate_date,
			counts=counts, totals_before=_as_text(before), totals_after=_as_text(_totals(scopes)),
			changed_by=user)
		household.base_currency = target
		household.save(update_fields=['base_currency', 'updated_at'])
		sync_member_settings(household)
	return record


# --- internals ----------------------------------------------------------------------


def _check(user, household, currency) -> Currency:
	if not can_change(user, household):
		raise CurrencyChangeError("Only the household's creator can change its base currency.")
	try:
		target = find_currency(currency)
	except MoneyError as error:
		raise CurrencyChangeError(str(error)) from error
	if target.pk == household.base_currency_id:
		raise CurrencyChangeError(f'{target.code} is already the base currency.')
	return target


def _scopes(household) -> dict:
	"""kind -> every record (soft-deleted too) whose money is in the household's currency."""
	members = HouseholdMember.objects.filter(household=household).values('user_id')
	own = Q(household=household) | Q(household__isnull=True, user_id__in=members)
	properties = Property.all_objects.filter(
		Q(household=household) | Q(household__isnull=True, owner_id__in=members))
	budgets = Budget.all_objects.filter(own)
	return {
		'transactions': Store.all_objects.filter(own),
		'assets': properties,
		'asset_details': PropDetail.all_objects.filter(property__in=properties),
		'budget_items': BudgetItem.all_objects.filter(own),
		'budget_allocations': BudgetAllocation.all_objects.filter(budget__in=budgets),
	}


def _exact(target):
	return Q(orig_currency=target)


def _saved_rate(target):
	return ~Q(orig_currency=target) & Q(entry_base=target)


def _current(target):
	return ~Q(orig_currency=target) & ~Q(entry_base=target)


def _current_rates(scopes, target) -> Dict[str, Tuple[Decimal, date]]:
	codes = set()
	for queryset in scopes.values():
		codes.update(queryset.filter(_current(target)).values_list('orig_currency__code', flat=True))
	rates = {}
	for code in sorted(codes):
		try:
			found = get_rate(code, target.code)
		except RateUnavailable as error:
			raise CurrencyChangeError(
				f'No exchange rate from {code} to {target.code} is available right now. Try again later.'
			) from error
		rates[code] = (found.rate, found.date)
	return rates


def _counts(scopes, target) -> Dict[str, Dict[str, int]]:
	counts = {}
	for kind, queryset in scopes.items():
		row = queryset.aggregate(
			exact=Count('id', filter=_exact(target)),
			saved_rate=Count('id', filter=_saved_rate(target)),
			current_rate=Count('id', filter=_current(target)))
		counts[kind] = row
	return counts


def _new_amount(money_field, target, rates_by_code):
	"""The amount each record gets, as an SQL expression (the three rules)."""
	whens = [
		When(_exact(target), then=F('orig_amount')),
		When(_saved_rate(target), then=Round(F('orig_amount') * F('entry_rate'), target.minor_unit)),
	]
	whens += [
		When(Q(orig_currency__code=code), then=Round(F('orig_amount') * Value(rate), target.minor_unit))
		for code, rate in rates_by_code.items()
	]
	return Case(*whens, default=F(money_field), output_field=MONEY)


def _totals(scopes, target=None, rates_by_code=None) -> Dict[str, Decimal]:
	"""Income and expenses (everyday transactions, as on the dashboard), asset value and planned
	budgets, of records that aren't deleted. With `target`, as they would be after the change."""
	def total(kind, **filters):
		money_field = KINDS[kind][1]
		value = _new_amount(money_field, target, rates_by_code) if target else F(money_field)
		queryset = scopes[kind].filter(deleted_at__isnull=True, **filters)
		return queryset.aggregate(total=Sum(value, output_field=MONEY))['total'] or Decimal(0)

	return {
		'income': total('transactions', record_type='use', is_inflow=True),
		'expenses': total('transactions', record_type='use', is_inflow=False),
		'assets': total('assets'),
		'planned': total('budget_allocations'),
	}


def _convert(queryset, money_field, target, rates_by_id, raw_rates) -> None:
	queryset.filter(_exact(target)).update(**{money_field: F('orig_amount')}, rate=1, rate_date=None)
	# The saved rate's day isn't kept
	queryset.filter(_saved_rate(target)).update(
		**{money_field: Round(F('orig_amount') * F('entry_rate'), target.minor_unit)},
		rate=F('entry_rate'), rate_date=None)
	codes = {currency_id: code for code, currency_id in
		Currency.objects.filter(id__in=rates_by_id).values_list('code', 'id')}
	for currency_id, rate in rates_by_id.items():
		queryset.filter(_current(target), orig_currency_id=currency_id).update(
			**{money_field: Round(F('orig_amount') * Value(rate), target.minor_unit)},
			rate=rate, rate_date=date.fromisoformat(raw_rates[codes[currency_id]][1]))


def _as_text(totals) -> Dict[str, str]:
	return {key: str(value) for key, value in totals.items()}
