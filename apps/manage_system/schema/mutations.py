import graphene
from graphql import GraphQLError
from graphql_jwt.decorators import superuser_required
from ipware import get_client_ip
from django.contrib.gis.geoip2 import GeoIP2

from app_utils.helpers import calculate_percent, calculate_tax, calculate_gross_salary
from app_utils.model_types.manager import JobRunType
from app_utils.model_types.store import SalaryType, FacilityType
from apps.manage_system.jobs import start_job
from apps.manage_system.models import Salary


class CalculateSalary(graphene.Mutation):
	message = graphene.String()
	salary = graphene.Field(SalaryType)

	class Arguments:
		gross_salary = graphene.Float()
		net_salary = graphene.Float()
		net_pay = graphene.Float()
		pension_percent = graphene.Float()
		maternity_percent = graphene.Float()
		facilities = graphene.List(FacilityType)

	def mutate(self, info, **kwargs):
		gross_salary = kwargs.get('gross_salary', 0)
		net_salary = kwargs.get('net_salary', 0)
		net_pay = kwargs.get('net_pay', 0)
		pension_percent = kwargs.get('pension_percent', 3)
		maternity_percent = kwargs.get('maternity_percent', 0.3)
		facilities = kwargs.get('facilities', [])

		if gross_salary == 0 and net_salary == 0:
			raise GraphQLError('Either net or gross salary has not to be zero')
		if gross_salary == 0 and net_salary > 0:
			gross_salary = calculate_gross_salary(net_salary)

		pension = calculate_percent(gross_salary, pension_percent)
		maternity = calculate_percent(gross_salary, maternity_percent)
		tax = calculate_tax(gross_salary)
		net_salary = gross_salary - (pension + maternity + tax)
		net_pay = gross_salary

		client_ip, is_routable = get_client_ip(info.context)
		city = 'For system'
		country = 'System Home',
		lat, long = '', ''
		if client_ip and client_ip != '127.0.0.1':
			geoip = GeoIP2()
			city_info = geoip.city(client_ip)
			# city = city_info['city']
			country = city_info['country_name']
			lat = city_info['latitude']
			long = city_info['longitude']

		salary = Salary(
			pension=round(pension, 2), maternity=round(maternity, 2), tax=round(tax, 2),
			net_pay=round(net_pay, 2), net_salary=round(net_salary, 2),
			gross_salary=round(gross_salary, 2), client_ip=client_ip,
			country=country, city=city, lat=lat, long=long
		)
		salary.save()

		return CalculateSalary(message='Successful', salary=salary)


class RunScheduledJob(graphene.Mutation):
	"""Start a scheduled job now (administrators). It runs in the background; poll
	scheduledJobs or jobRuns for the result."""
	message = graphene.String()
	run = graphene.Field(JobRunType)

	class Arguments:
		job = graphene.String(required=True)
		only_me = graphene.Boolean(
			default_value=False, description='Summaries: email only the administrator, as a test')

	@superuser_required
	def mutate(self, info, job, only_me=False):
		try:
			run = start_job(job, info.context.user, only_me=only_me)
		except ValueError as error:
			raise GraphQLError(str(error)) from error
		return RunScheduledJob(message='Job started', run=run)


class ManageSystemMutations(graphene.ObjectType):
	calculate_salary = CalculateSalary.Field()
	run_scheduled_job = RunScheduledJob.Field()
