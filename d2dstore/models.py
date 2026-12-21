import uuid
from decimal import Decimal, InvalidOperation

from django.db import models
from django.utils import timezone

# from app_utils.error_handler import errors
# from apps.users.models import User
from d2dstore.manager import BaseManager


class BaseModel(models.Model):
	"""
	General model to implement common fields and soft delete

	Attributes:
	created_at: Holds date/time for when an object was created.
	updated_at: Holds date/time for last update on an object.
	deleted_at: Holds date/time for soft-deleted objects.
	deleted_by: Holds users who soft-deleted an objects.
	objects: Return objects that have not been soft-deleted.
	all_objects: Return all objects(soft-deleted inclusive)
	"""
	id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
	created_at = models.DateTimeField(default=timezone.now, null=True)
	updated_at = models.DateTimeField(default=timezone.now, null=True)
	deleted_at = models.DateTimeField(blank=True, null=True)
	# deleted_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True)

	objects = BaseManager()
	all_objects = BaseManager(alive_only=False)

	class Meta:
		abstract = True

	def delete(self):
		self.deleted_at = timezone.now()
		self.save()

	def hard_delete(self):
		super(BaseModel, self).delete()


# Money columns. 4 places leave room for 3-decimal currencies (BHD, KWD) plus rounding;
# amounts are rounded to their currency's decimals when converted and shown.
MONEY_MAX_DIGITS = 18
MONEY_DECIMAL_PLACES = 4
# Same as apps.users.models.RATE_MAX_DIGITS / RATE_DECIMAL_PLACES
RATE_MAX_DIGITS = 28
RATE_DECIMAL_PLACES = 12

MONEY_DETAIL_FIELDS = (
	'orig_amount', 'orig_currency', 'entry_base', 'entry_rate', 'rate', 'rate_date')
_RATE_STEP = Decimal(1).scaleb(-RATE_DECIMAL_PLACES)


class MoneyError(ValueError):
	"""Money that can't be saved; the message is meant for the user."""


def _decimal(value, label) -> Decimal:
	try:
		number = Decimal(str(value))
	except (InvalidOperation, ValueError, TypeError) as error:
		raise MoneyError(f'Invalid {label}') from error
	if not number.is_finite():
		raise MoneyError(f'Invalid {label}')
	return number


class MoneyMixin(models.Model):
	"""
	Currency details of a money record. Its money field (MONEY_FIELD: 'amount' unless the
	model says otherwise) is always in the owner's base currency (apps/users/currencies.py),
	so sums and reports read it directly. Alongside it:
	- orig_amount, orig_currency: what was typed. A base currency change never touches them.
	- entry_base, entry_rate: the base currency when the record was saved and the rate used
	  then (base per 1 original). Also never changed, so changing back to that base restores
	  the amount exactly.
	- rate: base per 1 original now, so amount == orig_amount × rate, rounded to the base
	  currency's decimals. Rewritten by a base currency change.
	- rate_date: the day of the rate used; empty when none was needed.

	A record saved without currency details is in its owner's base currency at rate 1.
	"""
	MONEY_FIELD = 'amount'

	orig_amount = models.DecimalField(
		max_digits=MONEY_MAX_DIGITS, decimal_places=MONEY_DECIMAL_PLACES,
		help_text='The amount as typed, in orig_currency.')
	orig_currency = models.ForeignKey(
		'users.Currency', on_delete=models.PROTECT, related_name='+',
		help_text='The currency the amount was typed in.')
	entry_base = models.ForeignKey(
		'users.Currency', on_delete=models.PROTECT, related_name='+',
		help_text="The owner's base currency when the record was saved.")
	entry_rate = models.DecimalField(
		max_digits=RATE_MAX_DIGITS, decimal_places=RATE_DECIMAL_PLACES, default=1,
		help_text='Units of entry_base per 1 orig_currency, as saved.')
	rate = models.DecimalField(
		max_digits=RATE_MAX_DIGITS, decimal_places=RATE_DECIMAL_PLACES, default=1,
		help_text='Units of the current base currency per 1 orig_currency.')
	rate_date = models.DateField(
		null=True, blank=True, help_text='The day of the rate used; empty when none was needed.')

	class Meta:
		abstract = True

	def money_base_currency(self):
		"""The owner's base currency (a Currency)."""
		raise NotImplementedError

	def fill_money_details(self):
		"""Fill the currency details of a record saved without them: it is in its owner's base
		currency. While no conversion applies (rate 1), the original amount follows the amount."""
		if self.orig_currency_id is None:
			base = self.money_base_currency()
			self.orig_currency = base
			self.entry_base = base
			self.entry_rate = self.rate = Decimal(1)
		if self.entry_base_id is None:
			self.entry_base_id = self.orig_currency_id
		if self.orig_amount is None or self.rate == 1:
			self.orig_amount = getattr(self, self.MONEY_FIELD)

	def set_money(self, amount, currency=None, rate=None, on=None):
		"""
		Set the money from what the user typed: `amount` in `currency` (a Currency; the base
		currency when None). Another currency is converted at `rate` (base per 1 `currency`),
		the rate the user confirmed, or else the rate for the day `on` (latest when None).
		Each call is a new entry, so entry_base and entry_rate are set too. Raises MoneyError.
		"""
		# pylint: disable-next=import-outside-toplevel  # apps.users imports this module
		from apps.users.exchange_rates import RateUnavailable, get_rate
		from app_utils.poxies.currency_proxy import round_money  # pylint: disable=import-outside-toplevel

		amount = _decimal(amount, 'amount')
		base = self.money_base_currency()
		currency = currency or base
		rate_date = None
		if currency.pk == base.pk:
			# Kept as typed: no conversion, so nothing to round
			rate, converted = Decimal(1), amount
		else:
			if rate is None:
				try:
					found = get_rate(currency.code, base.code, on)
				except (RateUnavailable, ValueError) as error:
					raise MoneyError(
						f"No exchange rate from {currency.code} to {base.code} is available right now. "
						'Enter the rate yourself.') from error
				rate, rate_date = found.rate, found.date
			else:
				rate, rate_date = _decimal(rate, 'rate').quantize(_RATE_STEP), on
				if rate <= 0:
					raise MoneyError('The exchange rate must be more than 0')
			converted = round_money(amount * rate, base.minor_unit)

		setattr(self, self.MONEY_FIELD, converted)
		self.orig_amount, self.orig_currency = amount, currency
		self.entry_base, self.entry_rate = base, rate
		self.rate, self.rate_date = rate, rate_date

	def save(self, *args, **kwargs):
		self.fill_money_details()
		update_fields = kwargs.get('update_fields')
		if update_fields is not None and self.MONEY_FIELD in update_fields:
			kwargs['update_fields'] = set(update_fields) | set(MONEY_DETAIL_FIELDS)
		super().save(*args, **kwargs)
