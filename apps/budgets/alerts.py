"""
Budget alerts: email the owner when spending in an active budget, or in one of its items,
reaches their alert threshold (Settings → Budget Alerts Threshold) or goes over the plan.

Each alert is sent once (see BudgetAlert). When spending drops back below a level, its row
is removed so the alert can fire again. Alerts follow the owner's settings: nothing is sent
while email notifications or budget alerts are off.

Call check_budget_alerts() after anything that changes how much of a budget is used:
saving an expense linked to it, changing its planned amounts, or activating it.
"""
from dataclasses import dataclass
from decimal import Decimal
from html import escape
from typing import Optional

from app_utils.emailing.background import send_after_commit
from app_utils.emailing.mailing import (
	NEGATIVE, POSITIVE, WARNING, email_bar, email_button, email_callout, email_heading,
	email_paragraph, email_stats, email_table, render_email, smtp_send_email,
)
from app_utils.emailing.notifications import (
	app_url, currency_code, format_money, format_period, settings_note, stat_label,
)
from apps.budgets.models import Budget, BudgetAlert, BudgetAlertLevel, BudgetItem, BudgetStatus
from apps.budgets.services import allocations_with_spending, budget_totals
from apps.users.models import UserSettings
from d2dstore.logger import logger

THRESHOLD = BudgetAlertLevel.THRESHOLD
EXCEEDED = BudgetAlertLevel.EXCEEDED


@dataclass
class Usage:
	"""How much of a plan is used: the whole budget (item None) or one item."""
	item: Optional[BudgetItem]
	planned: Decimal
	spent: Decimal

	@property
	def percent(self) -> Optional[float]:
		if self.planned <= 0:
			return None
		return float(self.spent / self.planned * 100)

	def levels(self, threshold: int) -> set:
		"""The alert levels this usage is at."""
		if self.planned <= 0:
			# Nothing planned: any spending is over the plan
			return {THRESHOLD, EXCEEDED} if self.spent > 0 else set()
		levels = set()
		if self.spent * 100 >= self.planned * threshold:
			levels.add(THRESHOLD)
		if self.spent > self.planned:
			levels.add(EXCEEDED)
		return levels


def check_budget_alerts(*budgets) -> None:
	"""Check budgets (Budget instances or ids; None and repeats ignored) and email any new
	alerts. Never raises: a failed alert must not break saving a transaction."""
	seen = set()
	for budget in budgets:
		key = budget.id if isinstance(budget, Budget) else budget
		if key is None or key in seen:
			continue
		seen.add(key)
		try:
			if not isinstance(budget, Budget):
				budget = Budget.objects.select_related('user').filter(id=budget).first()
			if budget is not None:
				_check(budget)
		except Exception as error:  # pylint: disable=broad-exception-caught
			logger.warning('Could not check budget alerts for %s: %s', budget, error)


def _check(budget: Budget) -> None:
	if not budget.user_id:
		return  # Household budgets: no recipient is defined yet
	settings = UserSettings.for_user(budget.user)
	threshold = settings.budget_alert_threshold
	active = budget.status == BudgetStatus.ACTIVE

	totals = budget_totals(budget)
	usages = [Usage(None, Decimal(totals['allocated']), Decimal(totals['spent']))] + [
		Usage(allocation.item, Decimal(allocation.amount), Decimal(allocation.spent))
		for allocation in allocations_with_spending(budget)
	]
	sent = {(alert.item_id, alert.level): alert for alert in BudgetAlert.objects.filter(budget=budget)}

	new_alerts = []  # (usage, highest new level)
	for usage in usages:
		item_id = usage.item.id if usage.item else None
		current = usage.levels(threshold) if active else set()
		# Re-arm alerts whose level no longer holds
		for level in (THRESHOLD, EXCEEDED):
			alert = sent.get((item_id, level))
			if alert and level not in current:
				alert.hard_delete()
		new = {level for level in current if (item_id, level) not in sent}
		if new and settings.wants_budget_alerts:
			for level in new:
				BudgetAlert.objects.create(budget=budget, item=usage.item, level=level)
			new_alerts.append((usage, EXCEEDED if EXCEEDED in new else THRESHOLD))

	if new_alerts:
		headline, html = build_budget_alert_email(budget, settings, usages[0], new_alerts)
		send_after_commit(
			smtp_send_email, [budget.user.email], f'Budget alert: {headline}', html,
			description='budget alert')


def _percent_text(usage: Usage) -> str:
	return 'Not planned' if usage.percent is None else f'{usage.percent:.0f}%'


def _level_color(level) -> str:
	return NEGATIVE if level == EXCEEDED else WARNING


def _headline(budget: Budget, new_alerts: list) -> str:
	"""Plain text (render_email escapes it)."""
	total = next(((usage, level) for usage, level in new_alerts if usage.item is None), None)
	if total:
		usage, level = total
		if level == EXCEEDED:
			return f'{budget.name} is over budget'
		return f'{budget.name} has used {_percent_text(usage)} of its budget'
	if len(new_alerts) == 1:
		usage, level = new_alerts[0]
		if level == EXCEEDED:
			return f'{usage.item.name} is over budget'
		return f'{usage.item.name} has used {_percent_text(usage)} of its budget'
	return f'{len(new_alerts)} items in {budget.name} need attention'


def build_budget_alert_email(budget: Budget, settings: UserSettings, total: Usage, new_alerts: list):
	"""Returns (headline, html) for the alert email."""
	currency = currency_code(settings)

	def money(value):
		return format_money(value, currency)

	name = escape(budget.name)
	threshold = settings.budget_alert_threshold
	headline = _headline(budget, new_alerts)
	over = any(level == EXCEEDED for _, level in new_alerts)
	left = total.planned - total.spent

	intro = (f'Spending in your <strong>{name}</strong> budget '
		f'({format_period(budget.start_date, budget.end_date)}) '
		+ ('has gone over what you planned.' if over else f'has reached your {threshold}% alert threshold.'))

	body = (
		email_paragraph(intro)
		+ email_stats([
			(stat_label('Planned', currency), format_money(total.planned)),
			(stat_label('Spent', currency), format_money(total.spent)),
			(stat_label('Left', currency), format_money(left), POSITIVE) if left >= 0
			else (stat_label('Over', currency), format_money(-left), NEGATIVE),
		])
	)
	if total.percent is not None:
		used_color = NEGATIVE if total.spent > total.planned else (
			WARNING if total.percent >= threshold else POSITIVE)
		body += (
			email_bar(total.percent, used_color)
			+ email_paragraph(f'{_percent_text(total)} of the budget used', muted=True)
		)

	items = [(usage, level) for usage, level in new_alerts if usage.item is not None]
	if items:
		rows = [[
			escape(usage.item.name),
			money(usage.planned),
			money(usage.spent),
			f'<span style="color:{_level_color(level)}; font-weight:700;">{_percent_text(usage)}</span>',
		] for usage, level in items]
		body += (
			email_heading('Items that need attention')
			+ email_table(['Item', 'Planned', 'Spent', 'Used'], rows, align=['left', 'right', 'right', 'right'])
		)

	tip = ('Review what was spent, or plan a bigger amount if the budget was too tight.' if over
		else 'You still have room, but keep an eye on the next expenses.')
	body += (
		email_callout(tip, tone='danger' if over else 'warning')
		+ email_button('Review budget', app_url('/dashboard/budgets'))
		+ settings_note(f'You get budget alerts when a budget or item reaches {threshold}% of its plan.')
	)
	full_names = f'{budget.user.first_name} {budget.user.last_name}'.strip()
	html = render_email(headline, full_names, body, email=budget.user.email, preheader=headline)
	return headline, html
