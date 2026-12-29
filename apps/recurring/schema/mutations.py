# pylint: disable=redefined-builtin  # 'id'/'input' are GraphQL argument names
import graphene
from graphql_jwt.decorators import login_required

from apps.recurring import services
from apps.recurring.schema.types import (
	BackfillRowInput, RecurringOccurrenceType, RecurringTransactionInput, RecurringTransactionType)


class CreateRecurringTransaction(graphene.Mutation):
	"""Create a recurring transaction. It acts from today on: past due dates are not posted."""
	message = graphene.String()
	rule = graphene.Field(RecurringTransactionType)

	class Arguments:
		input = RecurringTransactionInput(required=True)

	@login_required
	def mutate(self, info, input):
		rule = services.save_rule(info.context.user, dict(input))
		return CreateRecurringTransaction(message='Recurring transaction saved', rule=rule)


class UpdateRecurringTransaction(graphene.Mutation):
	"""Change a recurring transaction. Applies to the due dates still to come; posted
	transactions stay as they are."""
	message = graphene.String()
	rule = graphene.Field(RecurringTransactionType)

	class Arguments:
		id = graphene.ID(required=True)
		input = RecurringTransactionInput(required=True)

	@login_required
	def mutate(self, info, id, input):
		user = info.context.user
		rule = services.save_rule(user, dict(input), services.get_owned_rule(user, id))
		return UpdateRecurringTransaction(message='Recurring transaction updated', rule=rule)


class PauseRecurringTransaction(graphene.Mutation):
	rule = graphene.Field(RecurringTransactionType)

	class Arguments:
		id = graphene.ID(required=True)

	@login_required
	def mutate(self, info, id):
		rule = services.pause_rule(services.get_owned_rule(info.context.user, id))
		return PauseRecurringTransaction(rule=rule)


class ResumeRecurringTransaction(graphene.Mutation):
	"""Start a paused recurring transaction again from today; due dates missed while paused
	are not posted."""
	rule = graphene.Field(RecurringTransactionType)

	class Arguments:
		id = graphene.ID(required=True)

	@login_required
	def mutate(self, info, id):
		rule = services.resume_rule(services.get_owned_rule(info.context.user, id))
		return ResumeRecurringTransaction(rule=rule)


class DeleteRecurringTransaction(graphene.Mutation):
	message = graphene.String()
	deleted_transactions = graphene.Int(description='Posted transactions deleted with it')

	class Arguments:
		id = graphene.ID(required=True)
		delete_transactions = graphene.Boolean(
			default_value=False, description='Also delete the transactions it posted')

	@login_required
	def mutate(self, info, id, delete_transactions=False):
		rule = services.get_owned_rule(info.context.user, id)
		deleted = services.delete_rule(rule, delete_transactions)
		return DeleteRecurringTransaction(message='Recurring transaction deleted', deleted_transactions=deleted)


class ConfirmRecurringOccurrence(graphene.Mutation):
	"""Post a due date waiting for confirmation, or retry a failed one, optionally changing
	the amount (in the rule's currency), the day, the exchange rate or the title. A changed
	title is the transaction's only: the recurring transaction keeps its own."""
	message = graphene.String()
	occurrence = graphene.Field(RecurringOccurrenceType)

	class Arguments:
		id = graphene.ID(required=True)
		amount = graphene.Float()
		action_date = graphene.Date()
		rate = graphene.Float(description='Units of the base currency per 1 of the rule\'s currency')
		description = graphene.String(description="The transaction's title; the rule's when empty")

	@login_required
	def mutate(self, info, id, amount=None, action_date=None, rate=None, description=None):
		occurrence = services.get_owned_occurrence(info.context.user, id)
		occurrence = services.confirm_occurrence(occurrence, amount, action_date, rate, description)
		return ConfirmRecurringOccurrence(message='Transaction recorded', occurrence=occurrence)


class SkipRecurringOccurrence(graphene.Mutation):
	"""Mark a due date as not happening; nothing is recorded for it."""
	occurrence = graphene.Field(RecurringOccurrenceType)

	class Arguments:
		id = graphene.ID(required=True)

	@login_required
	def mutate(self, info, id):
		occurrence = services.skip(services.get_owned_occurrence(info.context.user, id))
		return SkipRecurringOccurrence(occurrence=occurrence)


class FillRecurringPast(graphene.Mutation):
	"""Record the past due dates of a rule as previewed, once: unticked dates are marked
	skipped. A few are recorded at once, more in the background."""
	message = graphene.String()
	rule = graphene.Field(RecurringTransactionType)
	queued = graphene.Int(description='Dates being recorded')
	skipped = graphene.Int()
	in_background = graphene.Boolean()

	class Arguments:
		rule_id = graphene.ID(required=True)
		token = graphene.String(required=True)
		rows = graphene.List(graphene.NonNull(BackfillRowInput))

	@login_required
	def mutate(self, info, rule_id, token, rows=None):
		user = info.context.user
		rule = services.get_owned_rule(user, rule_id)
		result = services.fill_past(user, rule, token, rows)
		message = (f'Recording {result.queued} past transactions in the background'
			if result.in_background else f'Recorded {result.queued} past transactions')
		return FillRecurringPast(message=message, rule=rule, queued=result.queued,
			skipped=result.skipped, in_background=result.in_background)


class DeclineRecurringPast(graphene.Mutation):
	"""Don't fill the past due dates of a rule: they are marked skipped, once."""
	message = graphene.String()
	rule = graphene.Field(RecurringTransactionType)

	class Arguments:
		rule_id = graphene.ID(required=True)

	@login_required
	def mutate(self, info, rule_id):
		rule = services.get_owned_rule(info.context.user, rule_id)
		count = services.decline_past(rule)
		return DeclineRecurringPast(message=f'{count} past due dates marked skipped', rule=rule)


class RecurringMutations(graphene.ObjectType):
	create_recurring_transaction = CreateRecurringTransaction.Field()
	update_recurring_transaction = UpdateRecurringTransaction.Field()
	pause_recurring_transaction = PauseRecurringTransaction.Field()
	resume_recurring_transaction = ResumeRecurringTransaction.Field()
	delete_recurring_transaction = DeleteRecurringTransaction.Field()
	confirm_recurring_occurrence = ConfirmRecurringOccurrence.Field()
	skip_recurring_occurrence = SkipRecurringOccurrence.Field()
	fill_recurring_past = FillRecurringPast.Field()
	decline_recurring_past = DeclineRecurringPast.Field()
