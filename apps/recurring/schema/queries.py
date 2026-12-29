# pylint: disable=redefined-builtin  # 'id' is a GraphQL argument name
import graphene
from graphql import GraphQLError
from graphql_jwt.decorators import login_required

from apps.budgets.schema.types import viewer_base_currency
from apps.recurring.models import OccurrenceStatus, RecurringOccurrence
from apps.recurring.posting import scheduled_payments
from apps.recurring.schema.types import (
	MAX_UPCOMING, BackfillPreviewType, BackfillRowInput, LoanInput, RecurringOccurrenceType,
	RecurringTransactionType, ScheduledPaymentType)
from apps.recurring.services import (
	backfill_preview, build_schedule, get_owned_rule, loan_plan, owned_rules, to_decimal)
from apps.users.currencies import find_currency
from d2dstore.models import MoneyError

ATTENTION = [OccurrenceStatus.PENDING, OccurrenceStatus.FAILED]


class RecurringQuery(graphene.ObjectType):
	recurring_transactions = graphene.List(
		graphene.NonNull(RecurringTransactionType), required=True,
		status=graphene.String(description='active | paused | ended'),
		kind=graphene.String(description='subscription | loan | other'),
		description="The viewer's recurring transactions, next due first")
	recurring_transaction = graphene.Field(RecurringTransactionType, id=graphene.ID(required=True))
	recurring_occurrences = graphene.List(
		graphene.NonNull(RecurringOccurrenceType), required=True,
		statuses=graphene.List(graphene.NonNull(graphene.String)),
		rule_id=graphene.ID(),
		description='Due dates of the viewer\'s rules, oldest first. By default the ones that need '
		'the viewer: waiting for confirmation or failed.')
	recurring_schedule_preview = graphene.List(
		graphene.NonNull(ScheduledPaymentType), required=True,
		start_date=graphene.Date(required=True),
		end_date=graphene.Date(),
		frequency=graphene.String(default_value='monthly'),
		interval=graphene.Int(default_value=1),
		anchor_day=graphene.Int(),
		anchor_month=graphene.Int(),
		amount=graphene.Float(),
		currency=graphene.String(description='ISO code, for its decimals; the base currency when empty'),
		loan=graphene.Argument(LoanInput),
		count=graphene.Int(default_value=12, description='Due dates to show; a loan shows all of them'),
		description='The due dates and payments a rule would have, before saving it')

	recurring_backfill_preview = graphene.Field(
		BackfillPreviewType, required=True,
		rule_id=graphene.ID(required=True),
		rows=graphene.List(graphene.NonNull(BackfillRowInput), description='Unticked or changed dates'),
		description='What filling the past due dates of a rule would record. Fill with its token.')

	@login_required
	def resolve_recurring_backfill_preview(self, info, rule_id, rows=None):
		return backfill_preview(get_owned_rule(info.context.user, rule_id), rows)

	@login_required
	def resolve_recurring_transactions(self, info, status=None, kind=None):
		rules = owned_rules(info.context.user).select_related('currency', 'household', 'property')
		if status:
			rules = rules.filter(status=status)
		if kind:
			rules = rules.filter(kind=kind)
		return rules

	@login_required
	def resolve_recurring_transaction(self, info, id):
		return get_owned_rule(info.context.user, id)

	@login_required
	def resolve_recurring_occurrences(self, info, statuses=None, rule_id=None):
		found = RecurringOccurrence.objects.filter(
			rule__user=info.context.user, rule__deleted_at__isnull=True,
			status__in=statuses or ATTENTION,
		).select_related('rule', 'rule__currency', 'store').order_by('due_date')
		return found.filter(rule_id=rule_id) if rule_id else found

	@login_required
	def resolve_recurring_schedule_preview(self, info, count=12, loan=None, amount=None, currency=None,
			**schedule_fields):
		try:
			places = (find_currency(currency) if currency else viewer_base_currency(info)).minor_unit
		except MoneyError as error:
			raise GraphQLError(str(error)) from error
		count = min(count, MAX_UPCOMING)
		if loan:
			schedule = build_schedule(schedule_fields, loan.installments)
			plan = loan_plan(loan, schedule, places)
			return scheduled_payments(schedule, len(plan), plan=plan)
		if amount is None:
			raise GraphQLError('Enter an amount')
		return scheduled_payments(build_schedule(schedule_fields), count, amount=to_decimal(amount, 'amount'))
