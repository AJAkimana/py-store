"""
Shared pieces of the notification emails (transaction summaries, budget alerts).

Who receives which notification is decided by UserSettings (see UserSettings.wants_summary
and UserSettings.wants_budget_alerts); security emails don't go through here.
"""
from html import escape

from app_utils.emailing.mailing import MUTED, email_paragraph
from d2dstore.settings import FRONTEND_URL

SETTINGS_PATH = '/dashboard/settings?tab=app'


def app_url(path: str) -> str:
	"""Absolute link into the web app, e.g. app_url('/dashboard/budgets')."""
	return f'{FRONTEND_URL}{path}'


def currency_code(settings) -> str:
	"""The user's base currency code (their household's), or '' when there is none."""
	currency = getattr(settings, 'base_currency', None)
	return currency.code if currency else ''


def format_money(value, currency: str = '') -> str:
	"""12000 -> '12,000', 12.5 -> '12.50', with the currency code in front when given."""
	value = float(value or 0)
	sign = '-' if value < 0 else ''
	value = abs(value)
	text = f'{value:,.0f}' if value.is_integer() else f'{value:,.2f}'
	return f'{sign}{currency} {text}' if currency else f'{sign}{text}'


def stat_label(label: str, currency: str = '') -> str:
	"""Stat tiles show the currency in the label ('Income · RWF') so figures fit on one line."""
	return f'{label} · {currency}' if currency else label


def format_period(start, end) -> str:
	"""'24 – 30 Nov 2026', '1 Nov – 30 Nov 2026' or '1 Jan – 31 Dec 2026'."""
	if start == end:
		return f'{end.day} {end:%b %Y}'
	if start.year != end.year:
		return f'{start.day} {start:%b %Y} – {end.day} {end:%b %Y}'
	if start.month == end.month:
		return f'{start.day} – {end.day} {end:%b %Y}'
	return f'{start.day} {start:%b} – {end.day} {end:%b %Y}'


def settings_note(reason: str) -> str:
	"""Footer line saying why the email was sent and where to turn it off.
	`reason` is HTML; escape anything user-provided."""
	link = (f'<a href="{escape(app_url(SETTINGS_PATH), quote=True)}" style="color:{MUTED}; '
		f'text-decoration:underline;">Manage email notifications</a>') if FRONTEND_URL \
		else 'You can turn this off under Settings → App Settings'
	return email_paragraph(f'{reason} {link}.', muted=True)
