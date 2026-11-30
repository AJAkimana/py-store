from django.db import models

# Create your models here.
from app_utils.constants import SALARY_TYPES
from d2dstore.models import BaseModel


class Salary(BaseModel):
	pension = models.FloatField()
	maternity = models.FloatField()
	tax = models.FloatField()
	net_salary = models.FloatField()
	gross_salary = models.FloatField()
	net_pay = models.FloatField()
	client_ip = models.CharField(max_length=20, default='')
	city = models.CharField(max_length=20, default='')
	country = models.CharField(max_length=20, default='')
	lat = models.CharField(max_length=20, default='')
	long = models.CharField(max_length=20, default='')

	class Meta:
		db_table = 'salaries'
		ordering = ['-created_at']


class Facility(BaseModel):
	is_constant = models.FloatField()
	amount = models.FloatField()
	percent_amount = models.FloatField()
	percent_field = models.FloatField()
	percent_field_type = models.CharField(max_length=20, choices=SALARY_TYPES, default='gs')
	salary = models.ForeignKey(Salary, related_name='facilities', on_delete=models.PROTECT, null=True)

	class Meta:
		db_table = 'facilities'
		ordering = ['-created_at']


class JobRunStatus(models.TextChoices):
	RUNNING = 'running', 'Running'
	SUCCEEDED = 'succeeded', 'Succeeded'
	FAILED = 'failed', 'Failed'


class JobRunTrigger(models.TextChoices):
	SCHEDULE = 'schedule', 'Schedule'
	MANUAL = 'manual', 'Manual'


class JobRun(BaseModel):
	"""One run of a scheduled job (apps/manage_system/jobs.py), from cron or started by an
	administrator, with what it printed. Lets administrators check the jobs really run."""
	job = models.CharField(max_length=50)
	status = models.CharField(max_length=10, choices=JobRunStatus.choices, default=JobRunStatus.RUNNING)
	trigger = models.CharField(max_length=10, choices=JobRunTrigger.choices)
	triggered_by = models.ForeignKey(
		'users.User', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
	options = models.JSONField(default=dict, blank=True)
	started_at = models.DateTimeField()
	finished_at = models.DateTimeField(null=True, blank=True)
	output = models.TextField(blank=True, default='')

	class Meta:
		db_table = 'job_runs'
		ordering = ['-started_at']
		indexes = [models.Index(fields=['job', '-started_at'], name='job_run_latest')]

	def __str__(self):
		return f'{self.job} {self.status} at {self.started_at:%Y-%m-%d %H:%M}'
