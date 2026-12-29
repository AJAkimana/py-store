"""
Fill the past due dates of a recurring transaction, the way "Review and fill" does it.

    manage.py fill_recurring_past <rule id> --dry-run
    manage.py fill_recurring_past <rule id> --skip 2025-01-31,2025-02-28 --rate 2024-01-31=1290.5

Without --dry-run the decision is final for those dates, like in the app. Every date is recorded
before the command ends (no background job).
"""
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError

from apps.recurring import backfill
from apps.recurring.models import RecurringTransaction


def _dates(text: str) -> list[date]:
	try:
		return [date.fromisoformat(part.strip()) for part in text.split(',') if part.strip()]
	except ValueError as error:
		raise CommandError(f'Invalid date in --skip: {error}') from error


def _rates(values: list[str]) -> dict[date, Decimal]:
	rates = {}
	for value in values:
		try:
			day, rate = value.split('=')
			rates[date.fromisoformat(day.strip())] = Decimal(rate.strip())
		except (ValueError, InvalidOperation) as error:
			raise CommandError(f'Use --rate YYYY-MM-DD=RATE, not {value!r}') from error
	return rates


def _choices(skip: list[date], rates: dict[date, Decimal]) -> dict[date, backfill.RowChoice]:
	choices = {day: backfill.RowChoice(include=False) for day in skip}
	for day, rate in rates.items():
		if day not in choices:
			choices[day] = backfill.RowChoice(rate=rate)
	return choices


def _money(value) -> str:
	return '-' if value is None else f'{value:,}'


class Command(BaseCommand):
	help = 'Fill the past due dates of a recurring transaction (once per date, like in the app)'

	def add_arguments(self, parser):
		parser.add_argument('rule_id', help='The recurring transaction id')
		parser.add_argument('--dry-run', action='store_true', help='Only show what would be recorded')
		parser.add_argument('--skip', default='', help='Dates to mark skipped, comma separated')
		parser.add_argument('--rate', action='append', default=[],
			help='YYYY-MM-DD=RATE: the rate for a day (repeatable)')

	def handle(self, *args, **options):
		rule = RecurringTransaction.objects.filter(id=options['rule_id']).select_related('currency').first()
		if rule is None:
			raise CommandError('Recurring transaction not found')
		choices = _choices(_dates(options['skip']), _rates(options['rate']))
		try:
			preview = backfill.preview(rule, choices)
		except backfill.BackfillError as error:
			raise CommandError(str(error)) from error
		if not preview.rows:
			self.stdout.write('There are no past due dates to fill.')
			return

		self.stdout.write(f'{rule.description}: {len(preview.rows)} past due dates')
		for row in preview.rows:
			self.stdout.write(
				f'  {row.due_date}  {row.status:<9} {_money(row.amount):>14} {preview.currency.code}'
				f'  rate {_money(row.rate):>16}  = {_money(row.base_amount):>14} {preview.base.code}'
				f'  {row.budget_name}')
		self.stdout.write(
			f'Total: {preview.total:,} {preview.currency.code} = {preview.base_total:,} {preview.base.code}'
			f' over {len(preview.included)} dates')
		if options['dry_run']:
			self.stdout.write('Dry run: nothing was recorded.')
			return

		try:
			result = backfill.fill(rule, preview.token, choices, run_now=True)
		except backfill.BackfillError as error:
			raise CommandError(str(error)) from error
		failed = rule.occurrences.filter(is_backfill=True, status='failed').count()
		self.stdout.write(self.style.SUCCESS(
			f'Recorded {result.queued - failed}, skipped {result.skipped}, failed {failed}'))
