import graphene
from graphql_jwt.decorators import login_required, \
	superuser_required
from app_utils.model_types.user import UserType, \
	PaginatorManagedUserType, WelcomeType, UserSettingsType, CurrencyType, MfaStatusType
from app_utils.helpers import PAGINATION_DEFAULT, paginate_data
from apps.users.mfa import get_mfa_status
from apps.users.user_management import filter_managed_users
from apps.users.models import Currency, UserSettings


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
	currencies = graphene.List(CurrencyType)
	mfa_status = graphene.Field(MfaStatusType, required=True)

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
		return Currency.objects.all()
