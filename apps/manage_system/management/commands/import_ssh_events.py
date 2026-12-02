"""
Import SSH login attempts from the journal into the Security page (apps/manage_system/ssh_events.py).

On the server deploy/ssh-events.timer runs this every 2 minutes, with journal access:

	python manage.py import_ssh_events                       # new `journalctl -u ssh` entries
	journalctl -u ssh -o json | python manage.py import_ssh_events --stdin   # from piped JSON

Safe to run any time: entries already imported are skipped.
"""
import sys

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.manage_system import ssh_events


class Command(BaseCommand):
	help = 'Import SSH login attempts from `journalctl -u ssh` for the Security page.'

	def add_arguments(self, parser):
		parser.add_argument('--stdin', action='store_true', help='Read `journalctl -o json` lines from stdin.')
		parser.add_argument('--unit', default='ssh', help='systemd unit to read (default: ssh).')

	def handle(self, *args, **options):
		try:
			if options['stdin']:
				added = ssh_events.save_entries(sys.stdin)
			else:
				added = ssh_events.import_from_journal(settings.SSH_EVENTS_CURSOR_FILE, unit=options['unit'])
		except ssh_events.SshImportError as error:
			raise CommandError(str(error)) from error
		ssh_events.mark_imported()
		self.stdout.write(f'Imported {added} new SSH events')
