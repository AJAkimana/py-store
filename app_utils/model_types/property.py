# pylint: disable=no-member  # resolvers get the model instance, not self
import graphene
from graphene_django import DjangoObjectType
from apps.properties.models import Property, PropDetail
from app_utils.model_types.money import MoneyFields


class DetailType(MoneyFields, DjangoObjectType):
	amount = graphene.Float(required=True)

	class Meta:
		model = PropDetail
		fields = '__all__'


class PropertyType(MoneyFields, DjangoObjectType):
	price = graphene.Float(required=True)
	details_counts = graphene.Int()
	details_ins = graphene.Float()
	details_outs = graphene.Float()

	class Meta:
		model = Property
		fields = '__all__'

	def resolve_details_counts(self, info, **kwargs):
		return self.stores.count()

	def resolve_details_ins(self, info, **kwargs):
		total = sum([prop.amount for prop in self.stores.filter(is_inflow=True)])
		return total

	def resolve_details_outs(self, info, **kwargs):
		total = sum([prop.amount for prop in self.stores.filter(is_inflow=False)])
		return total


class PropertyDetailType(graphene.ObjectType):
	count = graphene.Int()
	total_amount = graphene.Float()


class PropPaginatorType(graphene.ObjectType):
	page_data = graphene.List(PropertyType)
	num_pages = graphene.Int()
	total_count = graphene.Int()


class MsgSerializer(graphene.types.scalars.Scalar):
	@staticmethod
	def serialize(dt):
		return dt
