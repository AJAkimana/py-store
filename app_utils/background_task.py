from django.core.management import call_command
from django.utils.timezone import localdate


def backup_filename():
	try:
		print({'message': 'Db backup starting...'})
		call_command('dbbackup')
		print({'message': 'Db backed up'})
	except Exception as error:  # pylint: disable=broad-exception-caught  # cron job
		print('Error backing up')
		print(error)


def send_summary(period: str, is_manual=False):
	"""Send the 'weekly', 'monthly' or 'yearly' summary. The cron job runs daily; the summary
	only goes out on the last day of its period (Sunday, month end, December 31st)."""
	# pylint: disable-next=import-outside-toplevel  # settings import this module before apps load
	from apps.stores.summary import is_period_end

	if not (is_manual or is_period_end(period, localdate())):
		return
	try:
		print({'message': f'Start sending {period} report...'})
		call_command('send_transaction_report', '-t', period)
		print({'message': f'{period.capitalize()} report sent'})
	except Exception as error:  # pylint: disable=broad-exception-caught  # cron job
		print(f'Error sending {period} summary')
		print(error)


def send_weekly_summary(is_manual=False):
	send_summary('weekly', is_manual)


def send_monthly_summary(is_manual=False):
	send_summary('monthly', is_manual)


def send_yearly_summary(is_manual=False):
	send_summary('yearly', is_manual)
