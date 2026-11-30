import os
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from app_utils.emailing.mailing import smtp_send_email
from apps.stores.summary import PERIODS, build_summary_email
from apps.users.models import User, UserSettings


class Command(BaseCommand):
	help = ('Emails the weekly, monthly or yearly transaction summary to every active user who '
		'has that summary turned on in their settings')

	def add_arguments(self, parser):
		parser.add_argument('-t', '--type', choices=PERIODS, default='weekly', help='Which summary to send')
		parser.add_argument(
			'-d', '--date', type=date.fromisoformat, default=None,
			help='Summarise the period up to this day (YYYY-MM-DD); today by default')
		parser.add_argument('-e', '--email', help='Only this user')
		parser.add_argument(
			'--preview', metavar='DIR',
			help="Write each email to DIR as HTML instead of sending it")

	def handle(self, *args, **options):
		period = options['type']
		on = options['date'] or date.today()
		preview_dir = options['preview']
		if preview_dir:
			os.makedirs(preview_dir, exist_ok=True)

		users = User.objects.filter(is_active=True, is_verified=True).select_related(
			'settings', 'settings__default_currency').order_by('email')
		if options['email']:
			users = users.filter(email__iexact=options['email'])
			if not users.exists():
				raise CommandError(f"No active user with email {options['email']}")

		self.stdout.write(self.style.HTTP_INFO(f'Sending the {period} summary up to {on}'))
		sent = skipped = failed = 0
		for user in users:
			settings = UserSettings.for_user(user)
			if not settings.wants_summary(period):
				skipped += 1
				continue
			subject, html = build_summary_email(user, settings, period, on)
			if preview_dir:
				path = os.path.join(preview_dir, f'{period}-{user.email}.html')
				with open(path, 'w', encoding='utf-8') as file:
					file.write(html)
				self.stdout.write(f'Wrote {path}')
				sent += 1
				continue
			response = smtp_send_email([user.email], subject, html)
			if response['has_error']:
				failed += 1
				self.stdout.write(self.style.ERROR(f"Could not email {user.email}: {response['message']}"))
			else:
				sent += 1
				self.stdout.write(self.style.SUCCESS(f'Emailed {user.email}'))

		self.stdout.write(f'{sent} sent, {skipped} turned off in settings, {failed} failed')
