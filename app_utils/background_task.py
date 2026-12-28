"""
Entry points for cron (settings.CRONJOBS). The jobs themselves, and their run history, live in
apps/manage_system/jobs.py; administrators can also start them from the Scheduled jobs page.
Imports are inside the functions because settings import this module before apps load.
"""
# pylint: disable=import-outside-toplevel
from django.utils.timezone import localdate


def backup_filename():
	"""Weekly database backup (the name is kept so the registered crontab line stays valid)."""
	from apps.manage_system.jobs import run_job

	run_job('db_backup')


def send_summary(period: str):
	"""The cron job runs daily for monthly summaries; a summary only goes out on the last day
	of its period (Sunday, month end, December 31st)."""
	from apps.manage_system.jobs import run_job
	from apps.stores.summary import is_period_end

	today = localdate()
	if is_period_end(period, today):
		run_job(f'{period}_summary', date=today.isoformat())


def send_weekly_summary():
	send_summary('weekly')


def send_monthly_summary():
	send_summary('monthly')


def send_yearly_summary():
	send_summary('yearly')


def purge_login_events():
	from apps.manage_system.jobs import run_job

	run_job('purge_login_events')


def post_recurring_transactions():
	from apps.manage_system.jobs import run_job

	run_job('recurring_transactions')
