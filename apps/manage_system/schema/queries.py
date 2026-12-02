import graphene
from django.core.paginator import Paginator
from django.core.management import call_command, CommandError
from graphql import GraphQLError
from graphql_jwt.decorators import login_required, superuser_required

from app_utils.helpers import paginate_data, PAGINATION_DEFAULT
from app_utils.model_types.manager import ConvertedCurrencyType, DbBackupType, JobRunType, ScheduledJobType, \
    PaginatorSshEventType, SshActivitySummaryType
from app_utils.model_types.store import SalaryPaginatorType
from apps.manage_system import ssh_events as ssh_activity
from apps.manage_system.jobs import JOBS, running_run
from apps.manage_system.models import JobRun, Salary
from apps.stores.models import Store


class ManageSystemQuery(graphene.ObjectType):
    db_backup = graphene.Field(DbBackupType)
    salaries = graphene.Field(
        SalaryPaginatorType,
        created_at=graphene.Date(),
        page_count=graphene.Int(),
        page_number=graphene.Int(),
    )
    rate_currencies = graphene.List(
        ConvertedCurrencyType,
        amount=graphene.Float(),
        base=graphene.String(),
        targets=graphene.List(graphene.String),
        period=graphene.String()
    )
    scheduled_jobs = graphene.List(graphene.NonNull(ScheduledJobType), required=True)
    job_runs = graphene.List(
        graphene.NonNull(JobRunType), required=True, job=graphene.String(required=True),
        limit=graphene.Int(default_value=20))
    ssh_events = graphene.Field(
        PaginatorSshEventType,
        required=True,
        start=graphene.DateTime(),
        end=graphene.DateTime(),
        event=graphene.String(description="'success', 'invalid_user', 'failed' or 'scanner'; all when empty"),
        search=graphene.String(description='Part of a username or IP address'),
        page_count=graphene.Int(),
        page_number=graphene.Int())
    ssh_activity_summary = graphene.Field(
        SshActivitySummaryType, required=True, start=graphene.DateTime(), end=graphene.DateTime())

    @superuser_required
    def resolve_ssh_events(self, info, start=None, end=None, event=None, search=None, **kwargs):
        page_count = max(1, min(kwargs.get('page_count') or 25, 100))
        paginator = Paginator(ssh_activity.filter_events(start, end, event, search), page_count)
        page = paginator.get_page(kwargs.get('page_number') or 1)
        return {'page_data': page.object_list, 'num_pages': paginator.num_pages, 'total_count': paginator.count}

    @superuser_required
    def resolve_ssh_activity_summary(self, info, start=None, end=None, **kwargs):
        return ssh_activity.summarize(start, end)

    @superuser_required
    def resolve_scheduled_jobs(self, info, **kwargs):
        jobs = []
        for job in JOBS.values():
            jobs.append(ScheduledJobType(
                key=job.key, label=job.label, description=job.description, schedule=job.schedule,
                sends_email=job.sends_email,
                last_run=JobRun.objects.filter(job=job.key).select_related('triggered_by').first(),
                is_running=running_run(job.key) is not None,
            ))
        return jobs

    @superuser_required
    def resolve_job_runs(self, info, job, limit=20, **kwargs):
        return JobRun.objects.filter(job=job).select_related('triggered_by')[:max(1, min(limit, 100))]

    @superuser_required
    def resolve_db_backup(self, info, **kwargs):
        try:
            call_command('dbbackup')
            # print('Db backed up')
            res = {'message': 'Db backed up'}
            return res
        except Exception as error:
            print(error)
            raise GraphQLError('Error while backup')

    @superuser_required
    def resolve_salaries(self, info, created_at=None, **kwargs):
        page_count = kwargs.get('page_count', PAGINATION_DEFAULT['page_count'])
        page_number = kwargs.get(
            'page_number', PAGINATION_DEFAULT['page_number'])
        salaries = Salary.objects.all()
        paginated_result = paginate_data(salaries, page_count, page_number)

        return paginated_result

    def resolve_rate_currencies(self, info, amount=1, base='usd', targets=['usd'], period='latest', **kwargs):
        from app_utils.poxies.currency_proxy import exchange_currencies
        return exchange_currencies(amount, base, targets, period)
