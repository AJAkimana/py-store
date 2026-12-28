from django.contrib import admin

from apps.recurring.models import LoanTerms, RecurringOccurrence, RecurringTransaction


class LoanTermsInline(admin.StackedInline):
	model = LoanTerms
	extra = 0


@admin.register(RecurringTransaction)
class RecurringTransactionAdmin(admin.ModelAdmin):
	list_display = ['description', 'kind', 'amount', 'currency', 'frequency', 'next_due', 'status', 'user']
	list_filter = ['kind', 'frequency', 'status', 'requires_confirmation']
	search_fields = ['description', 'user__email']
	raw_id_fields = ['user', 'household', 'created_by', 'item', 'property']
	inlines = [LoanTermsInline]


@admin.register(RecurringOccurrence)
class RecurringOccurrenceAdmin(admin.ModelAdmin):
	list_display = ['rule', 'due_date', 'status', 'amount', 'store']
	list_filter = ['status']
	search_fields = ['rule__description']
	raw_id_fields = ['rule', 'store']
