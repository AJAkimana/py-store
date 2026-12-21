import graphene


class MoneyFields:
	"""
	Mixed into the DjangoObjectType of a model with d2dstore.models.MoneyMixin. graphene-django
	turns DecimalFields into the Decimal scalar, sent as a string; money is sent as Float,
	which is what the UI expects. The type still declares its own money field (amount, price)
	as a Float. orig_currency, entry_base and rate_date come from the model as they are.
	"""
	orig_amount = graphene.Float(required=True, description='The amount as typed, in origCurrency.')
	entry_rate = graphene.Float(
		required=True, description='Units of entryBase per 1 origCurrency, as saved.')
	rate = graphene.Float(
		required=True, description='Units of the current base currency per 1 origCurrency.')
