# pylint: disable=no-self-argument,no-member  # resolvers get the model instance, not self
import graphene
from graphene_django import DjangoObjectType
from apps.users.models import User, UserSettings, Currency


class UserType(DjangoObjectType):
	class Meta:
		model = User
		exclude = (
			'password', 'previous_passwords', 'password_changed_at',
			'invited_at', 'temp_password_expires_at', 'deactivated_at', 'deactivated_by',
		)


class WelcomeType(graphene.ObjectType):
	class Meta:
		description = 'Test'
	message = graphene.String()
	fields = 'message'


class PaginatorUserType(graphene.ObjectType):
	page_data = graphene.List(UserType)
	num_pages = graphene.Int()
	total_count = graphene.Int()


class UserSettingsType(DjangoObjectType):
	class Meta:
		model = UserSettings
		fields = '__all__'
		# Expose theme_mode as a plain 'light' | 'dark' string instead of a generated enum
		convert_choices_to_enum = False

	email_notifications_help_text = graphene.String()
	weekly_summary_help_text = graphene.String()
	monthly_summary_help_text = graphene.String()
	yearly_summary_help_text = graphene.String()
	push_notifications_help_text = graphene.String()
	budget_alerts_enabled_help_text = graphene.String()
	budget_alert_threshold_help_text = graphene.String()

	def resolve_email_notifications_help_text(self, info):
		return UserSettings._meta.get_field("email_notifications").help_text

	def resolve_weekly_summary_help_text(self, info):
		return UserSettings._meta.get_field("weekly_summary").help_text

	def resolve_monthly_summary_help_text(self, info):
		return UserSettings._meta.get_field("monthly_summary").help_text

	def resolve_yearly_summary_help_text(self, info):
		return UserSettings._meta.get_field("yearly_summary").help_text

	def resolve_push_notifications_help_text(self, info):
		return UserSettings._meta.get_field("push_notifications").help_text

	def resolve_budget_alerts_enabled_help_text(self, info):
		return UserSettings._meta.get_field("budget_alerts_enabled").help_text

	def resolve_budget_alert_threshold_help_text(self, info):
		return UserSettings._meta.get_field("budget_alert_threshold").help_text


class CurrencyType(DjangoObjectType):
	class Meta:
		model = Currency
		fields = '__all__'


class ExchangeRateType(graphene.ObjectType):
	source = graphene.String(required=True)
	target = graphene.String(required=True)
	rate = graphene.Float(required=True, description='Units of target per 1 source')
	date = graphene.Date(required=True, description='The day of the rate: may be the latest rate '
		'when the API has none for the day asked')


class MfaStatusType(graphene.ObjectType):
	"""The user's two-factor status. Never carries secrets."""
	enabled = graphene.Boolean(required=True)
	totp_enabled = graphene.Boolean(required=True)
	email_enabled = graphene.Boolean(required=True)
	methods = graphene.List(graphene.NonNull(graphene.String), required=True)
	preferred_method = graphene.String()
	recovery_codes_remaining = graphene.Int(required=True)


class TotpSetupType(graphene.ObjectType):
	"""Shown once while adding an authenticator app."""
	secret = graphene.String(required=True)
	otpauth_uri = graphene.String(required=True)
	qr_svg = graphene.String(required=True, description='QR code as an SVG data URI')


class ManagedUserType(graphene.ObjectType):
	"""A user as the administrator sees them in user management."""
	id = graphene.ID(required=True)
	first_name = graphene.String()
	last_name = graphene.String()
	user_name = graphene.String()
	email = graphene.String()
	phone = graphene.String()
	is_active = graphene.Boolean(required=True)
	invite_pending = graphene.Boolean(required=True, description="Hasn't replaced the temporary password yet")
	invite_expired = graphene.Boolean(required=True)
	invited_at = graphene.DateTime()
	temp_password_expires_at = graphene.DateTime()
	last_login = graphene.DateTime()
	created_at = graphene.DateTime()
	deactivated_at = graphene.DateTime()
	deactivated_by_name = graphene.String()
	mfa_enabled = graphene.Boolean(required=True)

	def resolve_invite_pending(user, info):
		return not user.is_verified

	def resolve_invite_expired(user, info):
		from apps.users.user_management import temp_password_expired
		return not user.is_verified and temp_password_expired(user)

	def resolve_deactivated_by_name(user, info):
		by = user.deactivated_by
		return (f'{by.first_name} {by.last_name}'.strip() or by.email) if by else None

	def resolve_mfa_enabled(user, info):
		mfa = getattr(user, 'mfa', None)
		return bool(mfa and mfa.is_enabled)


class PaginatorManagedUserType(graphene.ObjectType):
	page_data = graphene.List(graphene.NonNull(ManagedUserType), required=True)
	num_pages = graphene.Int(required=True)
	total_count = graphene.Int(required=True)


class LoginEventType(graphene.ObjectType):
	"""One sign-in attempt (apps.users.models.LoginEvent)."""
	id = graphene.ID(required=True)
	created_at = graphene.DateTime(required=True)
	event = graphene.String(required=True, description="'success', 'failed', 'blocked' or 'mfa_failed'")
	event_label = graphene.String(required=True)
	source = graphene.String(required=True, description="'app' or 'admin'")
	email = graphene.String(required=True, description='What was typed, even when no account uses it')
	user_name = graphene.String(description="The matching account's name, if any")
	ip = graphene.String()
	user_agent = graphene.String(required=True)
	reason = graphene.String(required=True)

	def resolve_event_label(event, info):
		return event.get_event_display()

	def resolve_user_name(event, info):
		return str(event.user) if event.user else None


class PaginatorLoginEventType(graphene.ObjectType):
	page_data = graphene.List(graphene.NonNull(LoginEventType), required=True)
	num_pages = graphene.Int(required=True)
	total_count = graphene.Int(required=True)


class LoginCountType(graphene.ObjectType):
	value = graphene.String(required=True)
	count = graphene.Int(required=True)


class LockoutType(graphene.ObjectType):
	kind = graphene.String(required=True, description="'email' or 'ip'")
	value = graphene.String(required=True)
	until = graphene.DateTime(required=True)


class LoginActivitySummaryType(graphene.ObjectType):
	succeeded = graphene.Int(required=True)
	failed = graphene.Int(required=True)
	blocked = graphene.Int(required=True)
	mfa_failed = graphene.Int(required=True)
	unique_ips = graphene.Int(required=True, description='IP addresses with a failed or blocked attempt')
	top_ips = graphene.List(graphene.NonNull(LoginCountType), required=True,
		description='IP addresses with the most failed or blocked attempts')
	top_emails = graphene.List(graphene.NonNull(LoginCountType), required=True,
		description='Emails (user names) tried most in failed or blocked attempts')
	locked_out = graphene.List(graphene.NonNull(LockoutType), required=True,
		description='Emails and IP addresses locked out right now, whatever the date range')
