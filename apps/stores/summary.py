"""
Weekly, monthly and yearly transaction summary emails.

A summary covers a calendar period (Monday–Sunday week, month, year) up to the day it is
sent, and compares spending with the previous period. Sent by the send_transaction_report
command; who gets it is decided by UserSettings.wants_summary.
"""
import calendar
import random
from datetime import date, timedelta
from html import escape

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncMonth

from app_utils.constants import EMAIL_MSGS
from app_utils.emailing.mailing import (
	MUTED, NEGATIVE, POSITIVE, email_bar, email_button, email_callout, email_heading, email_paragraph,
	email_stats, email_table, render_email,
)
from app_utils.emailing.notifications import (
	app_url, currency_code, format_money, format_period, settings_note, stat_label,
)
from apps.stores.models import Store

PERIODS = ('weekly', 'monthly', 'yearly')
PERIOD_NOUN = {'weekly': 'week', 'monthly': 'month', 'yearly': 'year'}
TOP_CATEGORIES = 5
TOP_TRANSACTIONS = 8


def period_range(period: str, on: date):
	"""The calendar period containing `on`, cut off at `on`: (start, end)."""
	if period == 'weekly':
		start = on - timedelta(days=on.weekday())
	elif period == 'monthly':
		start = on.replace(day=1)
	elif period == 'yearly':
		start = date(on.year, 1, 1)
	else:
		raise ValueError(f'Unknown summary period: {period}')
	return start, on


def previous_range(period: str, start: date):
	"""The whole period before the one starting on `start`."""
	end = start - timedelta(days=1)
	if period == 'weekly':
		return end - timedelta(days=6), end
	if period == 'monthly':
		return end.replace(day=1), end
	return date(end.year, 1, 1), end


def is_period_end(period: str, on: date) -> bool:
	"""Whether `on` is the last day of its week/month/year, when the cron job sends."""
	if period == 'weekly':
		return on.weekday() == 6
	if period == 'monthly':
		return on.day == calendar.monthrange(on.year, on.month)[1]
	return on.month == 12 and on.day == 31


def _transactions(user, start, end):
	return Store.objects.filter(user=user, record_type='use', action_date__range=(start, end))


def _totals(queryset) -> dict:
	totals = queryset.aggregate(
		income=Sum('amount', filter=Q(is_inflow=True)),
		expenses=Sum('amount', filter=Q(is_inflow=False)),
		count=Count('id'),
	)
	return {
		'income': totals['income'] or 0,
		'expenses': totals['expenses'] or 0,
		'count': totals['count'] or 0,
	}


def build_summary_email(user, settings, period: str, on: date):
	"""Returns (email subject, html) for `user`'s summary of the period ending `on`."""
	noun = PERIOD_NOUN[period]
	start, end = period_range(period, on)
	dates = format_period(start, end)
	currency = currency_code(settings)

	def money(value):
		return format_money(value, currency)

	transactions = _transactions(user, start, end)
	totals = _totals(transactions)
	title = f'Your {period} summary'
	subject = f'{title}: {dates}'
	full_names = f'{user.first_name} {user.last_name}'.strip()
	note = settings_note(f'You get this email because {period} summaries are turned on.')

	if not totals['count']:
		body = (
			email_paragraph(f'Here is your summary for <strong>{dates}</strong>.')
			+ email_callout(escape(random.choice(EMAIL_MSGS).replace('[type]', noun)))
			+ email_button('Record a transaction', app_url('/dashboard/transactions'))
			+ note
		)
		preheader = f'No transactions recorded this {noun}.'
		return subject, render_email(title, full_names, body, email=user.email, preheader=preheader)

	net = totals['income'] - totals['expenses']
	preheader = (f"You spent {money(totals['expenses'])} and earned {money(totals['income'])} "
		f"this {noun}.")
	body = (
		email_paragraph(f"Here's how your {noun} went, <strong>{dates}</strong>. "
			f"You recorded <strong>{totals['count']:,}</strong> "
			f"transaction{'s' if totals['count'] != 1 else ''}.")
		+ email_stats([
			(stat_label('Income', currency), format_money(totals['income']), POSITIVE),
			(stat_label('Expenses', currency), format_money(totals['expenses'])),
			(stat_label('Net', currency), ('+' if net > 0 else '') + format_money(net),
				POSITIVE if net >= 0 else NEGATIVE),
		])
		+ _comparison(user, period, start, totals['expenses'], money)
		+ _categories(transactions, totals['expenses'], money)
	)
	if period == 'yearly':
		body += _months(transactions, money)
	body += (
		_transactions_table(transactions, period, money)
		+ email_button('View transactions', app_url('/dashboard/transactions'))
		+ note
	)
	return subject, render_email(title, full_names, body, email=user.email, preheader=preheader)


def _comparison(user, period, start, expenses, money) -> str:
	"""How spending compares with the previous period."""
	noun = PERIOD_NOUN[period]
	previous = _totals(_transactions(user, *previous_range(period, start)).filter(is_inflow=False))['expenses']
	if not previous:
		return ''
	change = (expenses - previous) / previous * 100
	if abs(change) < 1:
		return email_callout(f'You spent about the same as last {noun} ({money(previous)}).')
	if change < 0:
		return email_callout(
			f'Nice! You spent <strong>{abs(change):.0f}% less</strong> than last {noun} '
			f'({money(previous)}).', tone='success')
	return email_callout(
		f'You spent <strong>{change:.0f}% more</strong> than last {noun} ({money(previous)}).',
		tone='warning')


def _categories(transactions, total_expenses, money) -> str:
	"""Where the money went: expenses by budget item, the biggest first."""
	if not total_expenses:
		return ''
	groups = list(
		transactions.filter(is_inflow=False)
		.values('item__name')
		.annotate(total=Sum('amount'))
		.order_by('-total'))
	top, rest = groups[:TOP_CATEGORIES], groups[TOP_CATEGORIES:]
	rows = [(group['item__name'] or 'Not categorised', group['total']) for group in top]
	if rest:
		rows.append(('Everything else', sum(group['total'] for group in rest)))
	table_rows = []
	for name, amount in rows:
		share = amount / total_expenses * 100
		table_rows.append([
			f'<div style="margin-bottom:6px;">{escape(name)}</div>{email_bar(share)}',
			f'{money(amount)}<div style="font-size:12px; color:{MUTED};">{share:.0f}%</div>',
		])
	return (
		email_heading('Where your money went')
		+ email_table(['Category', 'Spent'], table_rows, align=['left', 'right'])
	)


def _months(transactions, money) -> str:
	"""Yearly summaries: income and expenses month by month."""
	months = (
		transactions.annotate(month=TruncMonth('action_date'))
		.values('month')
		.annotate(
			income=Sum('amount', filter=Q(is_inflow=True)),
			expenses=Sum('amount', filter=Q(is_inflow=False)))
		.order_by('month'))
	rows = []
	for month in months:
		income, expenses = month['income'] or 0, month['expenses'] or 0
		net = income - expenses
		rows.append([
			f"{month['month']:%B}",
			money(income),
			money(expenses),
			f'<span style="color:{POSITIVE if net >= 0 else NEGATIVE}; font-weight:600;">'
			f'{"+" if net > 0 else ""}{money(net)}</span>',
		])
	return (
		email_heading('Month by month')
		+ email_table(['Month', 'Income', 'Expenses', 'Net'], rows, align=['left', 'right', 'right', 'right'])
	)


def _transactions_table(transactions, period, money) -> str:
	"""Weekly: the latest transactions. Monthly and yearly: the largest expenses."""
	if period == 'weekly':
		heading = 'Latest transactions'
		records = transactions.order_by('-action_date', '-created_at')[:TOP_TRANSACTIONS]
	else:
		heading = 'Largest expenses'
		records = transactions.filter(is_inflow=False).order_by('-amount')[:TOP_TRANSACTIONS]
	rows = [[
		f'{record.action_date:%b %d}',
		escape(record.description),
		f'<span style="color:{POSITIVE if record.is_inflow else "inherit"}; font-weight:600;">'
		f'{"+" if record.is_inflow else ""}{money(record.amount)}</span>',
	] for record in records]
	if not rows:
		return ''
	return email_heading(heading) + email_table(
		['Date', 'Description', 'Amount'], rows, align=['left', 'left', 'right'])
