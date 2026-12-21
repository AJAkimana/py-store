import graphene
from graphql import GraphQLError
from django.core.paginator import Paginator
from graphql_jwt.decorators import login_required, \
	superuser_required
from app_utils.model_types.user import UserType, \
	PaginatorManagedUserType, WelcomeType, UserSettingsType, CurrencyType, MfaStatusType, \
	PaginatorLoginEventType, LoginActivitySummaryType, ExchangeRateType
from app_utils.helpers import PAGINATION_DEFAULT, paginate_data
from apps.users import login_activity
from apps.users.mfa import get_mfa_status
from apps.users.user_management import filter_managed_users
from apps.users.currencies import find_currency, user_base_currency
from apps.users.exchange_rates import RateUnavailable, get_rate
from apps.users.models import Currency, UserSettings
from d2dstore.models import MoneyError


class UserQuery(graphene.ObjectType):
	me = graphene.Field(UserType)
	welcome = graphene.Field(WelcomeType)
	users = graphene.Field(
		PaginatorManagedUserType,
		search=graphene.String(),
		status=graphene.String(description="'active', 'invited' or 'disabled'; all when empty"),
		page_count=graphene.Int(),
		page_number=graphene.Int())
	user_settings = graphene.Field(UserSettingsType)
	currencies = graphene.List(CurrencyType, description='Currencies amounts can be typed in')
	exchange_rate = graphene.Field(
		ExchangeRateType,
		source=graphene.String(required=True, description='ISO code of the currency typed in'),
		target=graphene.String(description="ISO code; the user's base currency when empty"),
		on=graphene.Date(description='The day of the rate; the latest when empty'),
		description='A rate to suggest in a form; the user may change it before saving.')
	mfa_status = graphene.Field(MfaStatusType, required=True)
	login_events = graphene.Field(
		PaginatorLoginEventType,
		required=True,
		start=graphene.DateTime(),
		end=graphene.DateTime(),
		event=graphene.String(description="'success', 'failed', 'blocked' or 'mfa_failed'; all when empty"),
		source=graphene.String(description="'app' or 'admin'; both when empty"),
		search=graphene.String(description='Part of an email or IP address'),
		page_count=graphene.Int(),
		page_number=graphene.Int())
	login_activity_summary = graphene.Field(
		LoginActivitySummaryType, required=True, start=graphene.DateTime(), end=graphene.DateTime())

	@login_required
	@superuser_required
	def resolve_login_events(self, info, start=None, end=None, event=None, source=None, search=None, **kwargs):
		page_count = max(1, min(kwargs.get('page_count') or 25, 100))
		paginator = Paginator(login_activity.filter_events(start, end, event, source, search), page_count)
		page = paginator.get_page(kwargs.get('page_number') or 1)
		return {'page_data': page.object_list, 'num_pages': paginator.num_pages, 'total_count': paginator.count}

	@login_required
	@superuser_required
	def resolve_login_activity_summary(self, info, start=None, end=None, **kwargs):
		return login_activity.summarize(start, end)

	@login_required
	def resolve_mfa_status(self, info, **kwargs):
		return MfaStatusType(**get_mfa_status(info.context.user))

	@login_required
	def resolve_me(self, info, **kwargs):
		return info.context.user

	@login_required
	@superuser_required
	def resolve_users(self, info, search=None, status=None, **kwargs):
		# Regular users only: the administrator manages their own account in Settings
		page_count = kwargs.get('page_count', PAGINATION_DEFAULT['page_count'])
		page_number = kwargs.get('page_number', PAGINATION_DEFAULT['page_number'])
		return paginate_data(filter_managed_users(search, status), page_count, page_number)

	def resolve_welcome(self, info, **kwargs):
		message = 'Welcome to the D2DStore system'
		return {'message': message}

	@login_required
	def resolve_user_settings(self, info, **kwargs):
		# Users who never saved settings get the model defaults, the same values that
		# notifications use, so what the page shows is what happens.
		return UserSettings.for_user(info.context.user)

	@login_required
	def resolve_currencies(self, info, **kwargs):
		return Currency.objects.filter(is_active=True)

	@login_required
	def resolve_exchange_rate(self, info, source, target=None, on=None):
		target_code = target or user_base_currency(info.context.user.id).code
		try:
			found = get_rate(find_currency(source).code, find_currency(target_code).code, on)
		except (MoneyError, RateUnavailable) as error:
			raise GraphQLError(str(error)) from error
		return {'source': found.source, 'target': found.target, 'rate': found.rate, 'date': found.date}
