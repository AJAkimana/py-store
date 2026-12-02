from django.contrib import admin

from apps.manage_system.models import SshEvent


@admin.register(SshEvent)
class SshEventAdmin(admin.ModelAdmin):
	"""Read-only SSH login history, imported from the journal (ssh_events.py)."""
	list_display = ['occurred_at', 'event', 'username', 'ip', 'method']
	list_filter = ['event', 'occurred_at']
	search_fields = ['username', 'ip']
	date_hierarchy = 'occurred_at'

	def has_add_permission(self, request):
		return False

	def has_change_permission(self, request, obj=None):
		return False

	def has_delete_permission(self, request, obj=None):
		return False
