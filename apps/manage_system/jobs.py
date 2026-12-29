"""
Scheduled jobs: what cron runs (settings.CRONJOBS → app_utils/background_task.py) and what
administrators can start by hand from the Scheduled jobs page. Every run is recorded as a
JobRun with its output, whoever started it.

Adding a job: add it to JOBS, add a function for it in background_task.py and a line in
settings.CRONJOBS. Deploys run `manage.py crontab add`, which registers the new schedule.
"""
import threading
from dataclasses import dataclass
from datetime import timedelta
from io import StringIO
from typing import Callable, Optional

from django.conf import settings
from django.core.management import call_command
from django.db import close_old_connections
from django.utils import timezone

from apps.manage_system.models import JobRun, JobRunStatus, JobRunTrigger
from d2dstore.logger import logger

# A run still marked as running after this long died with its process (eg: a restart)
STALE_AFTER = timedelta(hours=1)
MAX_OUTPUT = 20000


@dataclass(frozen=True)
class Job:
	key: str
	label: str
	description: str
	schedule: str  # Human-readable; the real schedule is settings.CRONJOBS
	run: Callable[[StringIO, dict], None]
	sends_email: bool = False


def _summary(period: str):
	def run(out: StringIO, options: dict):
		args = ['send_transaction_report', '-t', period]
		if options.get('email'):
			args += ['-e', options['email']]
		if options.get('date'):
			args += ['-d', options['date']]
		call_command(*args, stdout=out, stderr=out)
	return run


def _backup(out: StringIO, _options: dict):
	call_command('dbbackup', stdout=out, stderr=out)
	out.write('Database backed up\n')


def _purge_login_events(out: StringIO, _options: dict):
	# pylint: disable=import-outside-toplevel
	from apps.manage_system import ssh_events
	from apps.users import login_activity

	days = settings.LOGIN_EVENT_RETENTION_DAYS
	out.write(f'Deleted {login_activity.purge_old_events()} app sign-in records older than {days} days\n')
	out.write(f'Deleted {ssh_events.purge_old_events()} SSH login records older than {days} days\n')


def _write_backfill(out: StringIO, summary) -> None:
	out.write(f'Filled {summary.posted} past due dates, failed {summary.failed}\n')
	for error in summary.errors:
		out.write(f'Failed: {error}\n')


def _recurring_backfill(out: StringIO, _options: dict):
	from apps.recurring.backfill import fill_queued  # pylint: disable=import-outside-toplevel

	_write_backfill(out, fill_queued())


def _recurring_transactions(out: StringIO, _options: dict):
	# pylint: disable=import-outside-toplevel
	from apps.recurring.backfill import fill_queued, retry_failed
	from apps.recurring.posting import post_due_rules

	# Past dates first, so a loan's later payments see their balance
	retried = retry_failed()
	if retried:
		out.write(f'Retrying {retried} past due dates that failed\n')
	_write_backfill(out, fill_queued())
	summary = post_due_rules()
	out.write(f'Posted {summary.posted}, waiting for confirmation {summary.pending}, '
		f'failed {summary.failed}, ended {summary.ended}\n')
	for error in summary.errors:
		out.write(f'Failed: {error}\n')


JOBS = {job.key: job for job in (
	Job('weekly_summary', 'Weekly summary',
		'Emails each user who has it turned on a summary of their week.',
		'Sundays at 20:00', _summary('weekly'), sends_email=True),
	Job('monthly_summary', 'Monthly summary',
		'Emails each user who has it turned on a summary of their month.',
		'Last day of each month at 21:00', _summary('monthly'), sends_email=True),
	Job('yearly_summary', 'Yearly review',
		'Emails each user who has it turned on a review of their year.',
		'December 31st at 21:30', _summary('yearly'), sends_email=True),
	Job('db_backup', 'Database backup',
		'Backs the database up to the configured backup storage.',
		'Sundays at 21:30', _backup),
	Job('purge_login_events', 'Clean up sign-in history',
		'Deletes app sign-in and SSH login history older than the retention period (LOGIN_EVENT_RETENTION_DAYS).',
		'Daily at 03:00', _purge_login_events),
	Job('recurring_transactions', 'Recurring transactions',
		'Records the transactions of subscriptions, loans and other recurring charges that are due, '
		'or queues them for confirmation. Missed days are caught up; failed ones retry on the next run.',
		'Daily at 01:00', _recurring_transactions),
	Job('recurring_backfill', 'Fill past recurring transactions',
		'Records the past due dates someone chose to fill. Started when they confirm; dates that '
		'fail are retried by the daily Recurring transactions job.',
		'When someone fills past due dates', _recurring_backfill),
)}


def get_job(key: str) -> Job:
	if key not in JOBS:
		raise ValueError(f'Unknown job: {key}')
	return JOBS[key]


def running_run(key: str) -> Optional[JobRun]:
	"""The run of this job still in progress, if any (stale ones are ignored)."""
	return JobRun.objects.filter(
		job=key, status=JobRunStatus.RUNNING, started_at__gte=timezone.now() - STALE_AFTER,
	).first()


def _create_run(key, trigger, user=None, options=None) -> JobRun:
	return JobRun.objects.create(
		job=key, trigger=trigger, triggered_by=user, options=options or {}, started_at=timezone.now())


def _execute(run: JobRun) -> JobRun:
	out = StringIO()
	try:
		get_job(run.job).run(out, run.options)
		run.status = JobRunStatus.SUCCEEDED
	except Exception as error:  # pylint: disable=broad-exception-caught  # recorded on the run
		logger.exception('Job %s failed', run.job)
		out.write(f'\nFailed: {error}\n')
		run.status = JobRunStatus.FAILED
	output = out.getvalue()
	run.output = output if len(output) <= MAX_OUTPUT else '…' + output[-MAX_OUTPUT:]
	run.finished_at = timezone.now()
	run.save(update_fields=['status', 'output', 'finished_at', 'updated_at'])
	return run


def run_job(key: str, **options) -> JobRun:
	"""Run a job now, in this process (cron)."""
	get_job(key)
	return _execute(_create_run(key, JobRunTrigger.SCHEDULE, options=options))


def _spawn(target, *args):
	"""Run in a background thread so the request returns at once. Tests replace this."""
	threading.Thread(target=target, args=args, daemon=True).start()


def _execute_in_thread(run_id):
	try:
		_execute(JobRun.objects.get(id=run_id))
	finally:
		close_old_connections()


def start_job(key: str, user, only_me: bool = False) -> JobRun:
	"""Start a job for an administrator in the background. `only_me` limits emails to them.
	Raises ValueError when the job is unknown or already running."""
	job = get_job(key)
	if running_run(key):
		raise ValueError(f'{job.label} is already running')
	options = {'email': user.email} if only_me and job.sends_email else {}
	run = _create_run(key, JobRunTrigger.MANUAL, user=user, options=options)
	_spawn(_execute_in_thread, run.id)
	return run
