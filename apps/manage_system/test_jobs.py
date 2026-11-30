from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from django.core import mail
from django.test import TestCase
from django.utils import timezone

from app_utils import background_task
from apps.budgets.tests import make_user
from apps.manage_system import jobs
from apps.manage_system.models import JobRun, JobRunStatus, JobRunTrigger
from d2dstore.schema import schema

SCHEDULED_JOBS = 'query { scheduledJobs { key isRunning lastRun { status trigger triggeredByName onlyMe output } } }'
RUN_JOB = '''
mutation($job: String!, $onlyMe: Boolean) {
  runScheduledJob(job: $job, onlyMe: $onlyMe) { message run { id status } }
}'''
JOB_RUNS = 'query($job: String!) { jobRuns(job: $job) { status trigger } }'


def run_now(target, *args):
	"""jobs._spawn, but synchronous: a thread can't see a test's uncommitted rows."""
	target(*args)


@mock.patch('apps.manage_system.jobs._spawn', side_effect=run_now)
@mock.patch('apps.manage_system.jobs.close_old_connections')
class ScheduledJobApiTests(TestCase):
	def setUp(self):
		self.admin = make_user(is_superuser=True)
		self.user = make_user()

	def gql(self, query, user, **variables):
		return schema.execute(query, variable_values=variables,
			context_value=SimpleNamespace(user=user, META={}, COOKIES={}))

	def test_admin_runs_a_summary_for_everyone(self, *_):
		result = self.gql(RUN_JOB, self.admin, job='weekly_summary')
		self.assertIsNone(result.errors)
		self.assertEqual({tuple(m.to) for m in mail.outbox}, {(self.admin.email,), (self.user.email,)})
		data = self.gql(SCHEDULED_JOBS, self.admin).data['scheduledJobs']
		weekly = next(job for job in data if job['key'] == 'weekly_summary')
		self.assertEqual(weekly['lastRun']['status'], 'succeeded')
		self.assertEqual(weekly['lastRun']['trigger'], 'manual')
		self.assertEqual(weekly['lastRun']['triggeredByName'], str(self.admin))
		self.assertIn('2 sent', weekly['lastRun']['output'])
		self.assertFalse(weekly['isRunning'])

	def test_only_me_sends_just_to_the_admin(self, *_):
		self.assertIsNone(self.gql(RUN_JOB, self.admin, job='monthly_summary', onlyMe=True).errors)
		self.assertEqual([m.to for m in mail.outbox], [[self.admin.email]])
		run = JobRun.objects.get()
		self.assertEqual(run.options, {'email': self.admin.email})

	def test_regular_users_cannot_see_or_run_jobs(self, *_):
		self.assertTrue(self.gql(RUN_JOB, self.user, job='weekly_summary').errors)
		self.assertTrue(self.gql(SCHEDULED_JOBS, self.user).errors)
		self.assertTrue(self.gql(JOB_RUNS, self.user, job='weekly_summary').errors)
		self.assertTrue(self.gql('query { dbBackup { message } }', self.user).errors)
		self.assertFalse(JobRun.objects.exists())

	def test_unknown_and_already_running_jobs(self, *_):
		self.assertIn('Unknown job', str(self.gql(RUN_JOB, self.admin, job='nope').errors[0]))
		JobRun.objects.create(job='weekly_summary', trigger=JobRunTrigger.SCHEDULE, started_at=timezone.now())
		self.assertIn('already running', str(self.gql(RUN_JOB, self.admin, job='weekly_summary').errors[0]))

	def test_stale_running_run_does_not_block(self, *_):
		JobRun.objects.create(job='weekly_summary', trigger=JobRunTrigger.SCHEDULE,
			started_at=timezone.now() - timedelta(hours=2))
		self.assertIsNone(self.gql(RUN_JOB, self.admin, job='weekly_summary').errors)

	def test_failures_are_recorded(self, *_):
		with mock.patch.dict(jobs.JOBS, {'db_backup': jobs.Job(
				'db_backup', 'Backup', '', '', mock.Mock(side_effect=RuntimeError('disk full')))}):
			self.assertIsNone(self.gql(RUN_JOB, self.admin, job='db_backup').errors)
		run = JobRun.objects.get()
		self.assertEqual(run.status, JobRunStatus.FAILED)
		self.assertIn('disk full', run.output)
		self.assertEqual(self.gql(JOB_RUNS, self.admin, job='db_backup').data['jobRuns'],
			[{'status': 'failed', 'trigger': 'manual'}])


class CronEntryPointTests(TestCase):
	def test_summary_only_sends_on_the_last_day_of_its_period(self):
		make_user()
		with mock.patch('app_utils.background_task.localdate', return_value=date(2026, 11, 29)):
			background_task.send_monthly_summary()
			self.assertFalse(JobRun.objects.exists())
		with mock.patch('app_utils.background_task.localdate', return_value=date(2026, 11, 30)):
			background_task.send_monthly_summary()
		run = JobRun.objects.get()
		self.assertEqual((run.job, run.trigger, run.status), ('monthly_summary', 'schedule', 'succeeded'))
		self.assertEqual(len(mail.outbox), 1)
