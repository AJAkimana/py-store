# pylint: disable=redefined-builtin  # 'id' is a GraphQL argument name
from decimal import Decimal

import graphene
from graphql import GraphQLError
from graphql_jwt.decorators import login_required
from apps.properties.models import Property, PropDetail
from apps.users.currencies import apply_money
from apps.users.models import User
from apps.properties.serializers import PropertySerializer, PropDetailSerializer
from app_utils.model_types.property import PropertyType, DetailType, MsgSerializer
from app_utils.helpers import get_errors
from app_utils.database import get_model_object


class CreateProperty(graphene.Mutation):
	message = MsgSerializer()
	property = graphene.Field(PropertyType)

	class Arguments:
		name = graphene.String(required=True)
		price = graphene.Float(required=True, description='The price as typed, in `currency`')
		currency = graphene.String(
			description='ISO code of the currency the amount is in; the base currency when empty')
		rate = graphene.Float(
			description='Units of the base currency per 1 `currency`, as the user confirmed it. '
			'Looked up for today when empty; send it back on edits to keep the rate the '
			'record was saved with.')
		description = graphene.String(required=True)
		cover_image = graphene.String()
		is_active = graphene.Boolean()

	@login_required
	def mutate(self, info, **kwargs):
		user = info.context.user
		user_properties = User.get_user_properties(user)
		has_saved = user_properties.filter(name=kwargs['name'])
		if has_saved:
			raise GraphQLError('The property already created')

		currency, rate = kwargs.pop('currency', None), kwargs.pop('rate', None)
		if not kwargs.get('cover_image'):
			kwargs.pop('cover_image', None)
		serializer = PropertySerializer(data=kwargs)
		if not serializer.is_valid():
			raise GraphQLError(get_errors(serializer.errors))
		new_property = Property(**serializer.validated_data, owner=user)
		apply_money(new_property, new_property.price, currency, rate)
		new_property.save()
		message = "The property created"

		return CreateProperty(message=message, property=new_property)


def kept_rate_date(record, currency, rate):
	"""The record's rate date when an edit sends back the same currency and rate, so
	keeping the rate does not forget which day it was for."""
	if rate is None or record.rate is None or not record.orig_currency_id:
		return None
	if currency != record.orig_currency.code or Decimal(str(rate)) != record.rate:
		return None
	return record.rate_date


class UpdateProperty(graphene.Mutation):
	message = MsgSerializer()
	property = graphene.Field(PropertyType)

	class Arguments:
		id = graphene.String(required=True)
		name = graphene.String(required=True)
		price = graphene.Float(required=True, description='The price as typed, in `currency`')
		currency = graphene.String(
			description='ISO code of the currency the amount is in; the base currency when empty')
		rate = graphene.Float(
			description='Units of the base currency per 1 `currency`, as the user confirmed it. '
			'Looked up for today when empty; send it back to keep the rate the record was '
			'saved with.')
		description = graphene.String(required=True)
		cover_image = graphene.String(description='Blank clears it')
		is_active = graphene.Boolean()

	@login_required
	def mutate(self, info, id, **kwargs):
		user = info.context.user
		the_property = get_model_object(Property, 'id', id, manager_query=user.properties)
		if user.properties.filter(name=kwargs['name']).exclude(id=the_property.id).exists():
			raise GraphQLError('Another asset already has this name')

		currency, rate = kwargs.pop('currency', None), kwargs.pop('rate', None)
		serializer = PropertySerializer(the_property, data=kwargs, partial=True)
		if not serializer.is_valid():
			raise GraphQLError(get_errors(serializer.errors))
		on = kept_rate_date(the_property, currency, rate)
		for field, value in serializer.validated_data.items():
			setattr(the_property, field, value)
		apply_money(the_property, the_property.price, currency, rate, on)
		the_property.save()

		return UpdateProperty(message='The asset was updated', property=the_property)


class AddPropDetail(graphene.Mutation):
	message = MsgSerializer()
	new_detail = graphene.Field(DetailType)

	class Arguments:
		title = graphene.String(required=True)
		is_inflow = graphene.Boolean(required=True)
		amount = graphene.Float(required=True, description='The amount as typed, in `currency`')
		currency = graphene.String(
			description='ISO code of the currency the amount is in; the base currency when empty')
		rate = graphene.Float(
			description='Units of the base currency per 1 `currency`, as the user confirmed it. '
			'Looked up for today when empty; send it back on edits to keep the rate the '
			'record was saved with.')
		property_id = graphene.UUID(required=True)

	@login_required
	def mutate(self, info, property_id, **kwargs):
		the_property = get_model_object(Property, 'id', property_id, manager_query=info.context.user.properties)

		kwargs['type'] = 'in' if kwargs['is_inflow'] else 'out'
		currency, rate = kwargs.pop('currency', None), kwargs.pop('rate', None)
		serializer = PropDetailSerializer(data=kwargs)

		if not serializer.is_valid():
			message = get_errors(serializer.errors)
			raise GraphQLError(message)
		new_detail = PropDetail(**serializer.validated_data, property=the_property)
		apply_money(new_detail, new_detail.amount, currency, rate)
		new_detail.save()
		message = 'The prop detail has successfully added'

		return AddPropDetail(message=message, new_detail=new_detail)


class UpdatePropDetail(graphene.Mutation):
	message = MsgSerializer()
	new_detail = graphene.Field(DetailType)

	class Arguments:
		prop_detail_id = graphene.UUID(required=True)
		property_id = graphene.UUID(required=True)
		title = graphene.String(required=True)
		is_inflow = graphene.Boolean(required=True)
		amount = graphene.Float(required=True, description='The amount as typed, in `currency`')
		currency = graphene.String(
			description='ISO code of the currency the amount is in; the base currency when empty')
		rate = graphene.Float(
			description='Units of the base currency per 1 `currency`, as the user confirmed it. '
			'Looked up for today when empty; send it back on edits to keep the rate the '
			'record was saved with.')

	@login_required
	def mutate(self, info, prop_detail_id, **kwargs):
		the_property = get_model_object(
			Property, 'id', kwargs["property_id"], manager_query=info.context.user.properties)
		the_detail = get_model_object(PropDetail, 'id', prop_detail_id, manager_query=the_property.prop_details)

		kwargs['type'] = 'in' if kwargs['is_inflow'] else 'out'
		currency, rate = kwargs.pop('currency', None), kwargs.pop('rate', None)
		serializer = PropDetailSerializer(the_detail, data=kwargs)

		if not serializer.is_valid():
			message = get_errors(serializer.errors)
			raise GraphQLError(message)
		for field, value in serializer.validated_data.items():
			setattr(the_detail, field, value)
		the_detail.property = the_property
		apply_money(the_detail, the_detail.amount, currency, rate)
		the_detail.save()
		message = 'The prop detail has successfully update'

		return UpdatePropDetail(message=message, new_detail=the_detail)


class PropertyMutations(graphene.ObjectType):
	create_property = CreateProperty.Field()
	update_property = UpdateProperty.Field()
	add_prop_detail = AddPropDetail.Field()
	update_prop_detail = UpdatePropDetail.Field()
