# pylint: disable=no-self-argument  # resolvers get the model instance, not self
import graphene
from graphene_django import DjangoObjectType

from app_utils.model_types.user import LoginCountType
from apps.manage_system.models import JobRun


class DbBackupType(graphene.ObjectType):
	message = graphene.String()


class ConvertedCurrencyType(graphene.ObjectType):
	amount = graphene.Float()
	base = graphene.String()
	converted_amount = graphene.Float()
	date = graphene.String()
	rate = graphene.Float()
	target = graphene.String()


class JobRunType(DjangoObjectType):
	class Meta:
		model = JobRun
		fields = ('id', 'job', 'status', 'trigger', 'started_at', 'finished_at', 'output')
		# Plain strings ('running', 'manual', ...) instead of generated enums
		convert_choices_to_enum = False

	triggered_by_name = graphene.String()
	only_me = graphene.Boolean(description='Emails went only to the administrator who started it')

	def resolve_triggered_by_name(self, info):  # pylint: disable=no-member
		user = self.triggered_by
		return (f'{user.first_name} {user.last_name}'.strip() or user.email) if user else None

	def resolve_only_me(self, info):
		return bool(self.options.get('email'))  # pylint: disable=no-member


class ScheduledJobType(graphene.ObjectType):
	key = graphene.String(required=True)
	label = graphene.String(required=True)
	description = graphene.String(required=True)
	schedule = graphene.String(required=True)
	sends_email = graphene.Boolean(required=True)
	last_run = graphene.Field(JobRunType)
	is_running = graphene.Boolean(required=True)


class SshEventType(graphene.ObjectType):
	"""One SSH login attempt on the server (apps.manage_system.models.SshEvent)."""
	id = graphene.ID(required=True)
	occurred_at = graphene.DateTime(required=True)
	event = graphene.String(required=True, description="'success', 'invalid_user', 'failed' or 'scanner'")
	event_label = graphene.String(required=True)
	username = graphene.String(required=True)
	ip = graphene.String()
	port = graphene.Int()
	method = graphene.String(required=True)
	key = graphene.String(required=True)
	message = graphene.String(required=True)

	def resolve_event_label(event, info):
		return event.get_event_display()


class PaginatorSshEventType(graphene.ObjectType):
	page_data = graphene.List(graphene.NonNull(SshEventType), required=True)
	num_pages = graphene.Int(required=True)
	total_count = graphene.Int(required=True)


class SshActivitySummaryType(graphene.ObjectType):
	succeeded = graphene.Int(required=True)
	invalid_user = graphene.Int(required=True, description='Attempts with usernames that do not exist')
	failed = graphene.Int(required=True, description='Failed attempts on real accounts')
	scanner = graphene.Int(required=True)
	unique_ips = graphene.Int(required=True)
	top_ips = graphene.List(graphene.NonNull(LoginCountType), required=True)
	top_usernames = graphene.List(graphene.NonNull(LoginCountType), required=True)
	targeted_accounts = graphene.List(graphene.NonNull(LoginCountType), required=True,
		description='Real accounts with failed attempts')
	last_imported_at = graphene.DateTime(description='When the import timer last ran; empty if never')
