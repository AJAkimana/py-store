from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import (
	UserChangeForm as BaseUserChangeForm,
	UserCreationForm as BaseUserCreationForm)
from django.core.exceptions import ValidationError

from apps.users import login_activity
from .models import User, Currency, LoginSource


class LockoutAdminAuthenticationForm(AdminAuthenticationForm):
	"""Django admin sign-in with the same history and lockout as the app (login_activity.py)."""

	def clean(self):
		email = self.cleaned_data.get('username') or ''
		try:
			login_activity.ensure_allowed(self.request, email, source=LoginSource.ADMIN)
		except login_activity.LoginBlocked as error:
			raise ValidationError(str(error), code='blocked') from error

		try:
			cleaned_data = super().clean()
		except ValidationError:
			# A right password on a non-staff account is refused too
			reason = 'not_staff' if self.user_cache else login_activity.failure_reason(email)
			login_activity.record_failure(
				self.request, email, reason, user=self.user_cache, source=LoginSource.ADMIN)
			raise

		if self.user_cache:
			login_activity.record_success(self.request, self.user_cache, source=LoginSource.ADMIN)
		return cleaned_data


class UserCreationForm(BaseUserCreationForm):
	class Meta:
		model = User
		fields = ['first_name', 'last_name', 'middle_name', 'phone', 'user_name', 'email']
		error_class = "error"


class UserChangeForm(BaseUserChangeForm):
	class Meta:
		model = User
		fields = ['first_name', 'last_name', 'middle_name', 'phone', 'user_name', 'email']
		error_class = 'error'


class CurrencyCreationForm(BaseUserCreationForm):
	class Meta:
		model = Currency
		fields = ['name', 'code', 'symbol', 'minor_unit', 'is_active']
		error_class = "error"


class CurrencyChangeForm(BaseUserChangeForm):
	class Meta:
		model = Currency
		fields = ['name', 'code', 'symbol', 'minor_unit', 'is_active']
		error_class = 'error'
