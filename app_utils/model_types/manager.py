import graphene
from graphene_django import DjangoObjectType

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
