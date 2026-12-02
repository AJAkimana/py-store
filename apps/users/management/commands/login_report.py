"""
Print app sign-in activity for a time range: totals, the IPs and emails with the most failures,
current lockouts and successful sign-ins. The Security page shows the same data; this is for the
server's security report (deploy/security-report.sh).

	python manage.py login_report                                   # last 24 hours
	python manage.py login_report --since "2026-12-01 00:00" --until "2026-12-02 00:00"
	python manage.py login_report --since 2026-12-01T00:00:00+00:00  # with a UTC offset

Times without an offset are in settings.TIME_ZONE.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.users import login_activity
from apps.users.models import LoginEventType

MAX_SUCCESSES = 50


def _parse(value: str, name: str):
	parsed = parse_datetime(value.strip().replace(' ', 'T', 1)) if value else None
	if value and parsed is None:
		raise CommandError(f'--{name}: expected "YYYY-MM-DD HH:MM[:SS][+HH:MM]", got "{value}"')
	if parsed and timezone.is_naive(parsed):
		parsed = timezone.make_aware(parsed)
	return parsed


class Command(BaseCommand):
	help = 'Print app sign-in activity (failures, lockouts, successful sign-ins) for a time range.'

	def add_arguments(self, parser):
		parser.add_argument('--since', default='', help='Start, eg: "2026-12-01 00:00". Default: 24 hours ago.')
		parser.add_argument('--until', default='', help='End. Default: now.')
		parser.add_argument('--top', type=int, default=10, help='How many IPs and emails to list.')

	def handle(self, *args, **options):
		until = _parse(options['until'], 'until') or timezone.now()
		since = _parse(options['since'], 'since') or until - timedelta(hours=24)
		if since >= until:
			raise CommandError('--since must be before --until')

		local = timezone.localtime
		fmt = '%Y-%m-%d %H:%M:%S'
		summary = login_activity.summarize(since, until, top=options['top'])
		out = self.stdout.write

		out(f'Period: {local(since).strftime(fmt)} to {local(until).strftime(fmt)} ({timezone.get_current_timezone_name()})')
		out(f"Signed in: {summary['succeeded']}   Failed: {summary['failed']}   Blocked: {summary['blocked']}   "
			f"Wrong 2FA codes: {summary['mfa_failed']}   IPs with failures: {summary['unique_ips']}")

		for title, rows in (('IP addresses with the most failures', summary['top_ips']),
							('Emails tried most', summary['top_emails'])):
			out(f'\n{title}:')
			for row in rows:
				out(f"  {row['count']:>6}  {row['value']}")
			if not rows:
				out('  none')

		out('\nLocked out right now:')
		for lockout in summary['locked_out']:
			out(f"  {lockout['kind']:<5}  {lockout['value']}  until {local(lockout['until']).strftime(fmt)}")
		if not summary['locked_out']:
			out('  none')

		successes = login_activity.filter_events(since, until, event=LoginEventType.SUCCESS)
		out(f"\nSuccessful sign-ins (newest {MAX_SUCCESSES}):")
		for event in successes[:MAX_SUCCESSES]:
			out(f'  {local(event.created_at).strftime(fmt)}  {event.email:<35} {event.ip or "unknown IP":<40} '
				f'{event.get_source_display()}')
		if not successes.exists():
			out('  none')
