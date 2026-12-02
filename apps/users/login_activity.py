"""
Sign-in history and lockout.

Every sign-in attempt (app or Django admin) is saved as a LoginEvent. After
settings.LOGIN_MAX_ATTEMPTS failures within LOGIN_LOCKOUT_MINUTES, either from one IP address
or for one email, further attempts are refused without checking the password, until the oldest
of those failures is LOGIN_LOCKOUT_MINUTES old. A successful sign-in clears the count for its
email and IP. The lock never says whether the email has an account: unknown emails count too.

When something gets locked out, settings.SECURITY_ALERT_EMAIL is emailed (if set).
"""
import ipaddress
import math
from datetime import datetime, timedelta
from typing import Optional

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

from app_utils.emailing.auth_email import send_login_lockout_alert
from app_utils.emailing.background import send_after_commit
from apps.users.models import LoginEvent, LoginEventType, LoginSource, User
from d2dstore.logger import logger


class LoginBlocked(Exception):
	def __init__(self, until: datetime):
		minutes = max(1, math.ceil((until - timezone.now()).total_seconds() / 60))
		unit = 'minute' if minutes == 1 else 'minutes'
		super().__init__(f'Too many failed sign-in attempts. Try again in {minutes} {unit}.')
		self.until = until


def _window() -> timedelta:
	return timedelta(minutes=settings.LOGIN_LOCKOUT_MINUTES)


def normalize_email(email) -> str:
	return (email or '').strip().lower()[:254]


def client_ip(request) -> Optional[str]:
	"""
	The caller's IP address. In production gunicorn listens on a unix socket, so REMOTE_ADDR is
	empty and the address comes from X-Real-IP, which nginx sets (replacing any value the
	client sent; see ui/deploy/nginx.conf).
	"""
	if request is None:
		return None
	for value in (request.META.get('HTTP_X_REAL_IP'), request.META.get('REMOTE_ADDR')):
		try:
			return str(ipaddress.ip_address((value or '').strip()))
		except ValueError:
			continue
	return None


def failure_reason(email: str) -> str:
	"""Why a password check failed, for the sign-in history only (never shown to the caller)."""
	user = User.objects.filter(email__iexact=normalize_email(email)).first()
	if user is None:
		return 'unknown_email'
	return 'bad_password' if user.is_active else 'inactive'


def _user_agent(request) -> str:
	return (request.META.get('HTTP_USER_AGENT', '') if request is not None else '')[:255]


def _recent_failures(field: str, value: str) -> list:
	"""Failure times for this email/IP inside the window and after its last success, oldest first."""
	since = timezone.now() - _window()
	last_success = LoginEvent.objects.filter(
		event=LoginEventType.SUCCESS, created_at__gte=since, **{field: value},
	).order_by('-created_at').values_list('created_at', flat=True).first()
	if last_success:
		since = last_success
	return list(LoginEvent.objects.filter(
		event=LoginEventType.FAILED, created_at__gt=since, **{field: value},
	).order_by('created_at').values_list('created_at', flat=True))


def _keys(email: str, ip: Optional[str]) -> list:
	keys = []
	if email:
		keys.append(('email', email))
	if ip:
		keys.append(('ip', ip))
	return keys


def blocked_until(email: str, ip: Optional[str]) -> Optional[datetime]:
	"""When sign-ins for this email or IP are allowed again, or None if they are allowed now."""
	limit = settings.LOGIN_MAX_ATTEMPTS
	until = None
	for field, value in _keys(normalize_email(email), ip):
		failures = _recent_failures(field, value)
		if len(failures) >= limit:
			# Allowed again once enough of these failures have left the window
			key_until = failures[len(failures) - limit] + _window()
			until = max(until, key_until) if until else key_until
	return until


def record(request, event: str, *, email: str = '', user: User = None, reason: str = '',
		   source: str = LoginSource.APP) -> LoginEvent:
	email = normalize_email(email or (user.email if user else ''))
	if user is None and email:
		user = User.objects.filter(email__iexact=email).first()
	ip = client_ip(request)
	entry = LoginEvent.objects.create(
		event=event, source=source, email=email, user=user, ip=ip,
		user_agent=_user_agent(request), reason=reason,
	)
	if event != LoginEventType.SUCCESS:
		logger.warning('[Login] %s source=%s email=%s ip=%s reason=%s', event, source, email, ip, reason)
	return entry


def ensure_allowed(request, email: str, source: str = LoginSource.APP):
	"""Raise LoginBlocked (and record it) if this email or the caller's IP is locked out."""
	until = blocked_until(email, client_ip(request))
	if until:
		record(request, LoginEventType.BLOCKED, email=email, reason='too_many_failures', source=source)
		raise LoginBlocked(until)


def record_failure(request, email: str, reason: str, *, user: User = None, source: str = LoginSource.APP):
	"""Record a failed sign-in; alert the administrator when it locks the email or IP out."""
	entry = record(request, LoginEventType.FAILED, email=email, user=user, reason=reason, source=source)
	for field, value in _keys(entry.email, entry.ip):
		# Alert once, on the failure that reaches the limit
		if len(_recent_failures(field, value)) == settings.LOGIN_MAX_ATTEMPTS:
			_alert(f'{"email" if field == "email" else "IP address"} {value}', field, value)


def record_success(request, user: User, source: str = LoginSource.APP):
	record(request, LoginEventType.SUCCESS, user=user, source=source)


def _alert(locked: str, field: str, value: str):
	to_email = settings.SECURITY_ALERT_EMAIL
	if not to_email:
		return
	local = timezone.localtime
	attempts = [
		(local(e.created_at).strftime('%Y-%m-%d %H:%M:%S'), e.email, e.ip, e.reason)
		for e in LoginEvent.objects.filter(
			event=LoginEventType.FAILED, created_at__gte=timezone.now() - _window(), **{field: value},
		)[:settings.LOGIN_MAX_ATTEMPTS]
	]
	send_after_commit(send_login_lockout_alert, to_email, locked, attempts, settings.LOGIN_LOCKOUT_MINUTES,
					  description='login lockout alert')


_ATTACK_EVENTS = (LoginEventType.FAILED, LoginEventType.BLOCKED)


def filter_events(start=None, end=None, event: str = None, source: str = None, search: str = None):
	"""Sign-in history for the Security page, newest first. 'search' matches the email or IP."""
	events = LoginEvent.objects.select_related('user')
	if start:
		events = events.filter(created_at__gte=start)
	if end:
		events = events.filter(created_at__lte=end)
	if event:
		events = events.filter(event=event)
	if source:
		events = events.filter(source=source)
	search = (search or '').strip()
	if search:
		events = events.filter(Q(email__icontains=search) | Q(ip__icontains=search))
	return events


def _present(events, field: str):
	"""Rows where 'field' is set. The IP field is NULL when unknown; email is '' when nothing was typed."""
	events = events.exclude(**{f'{field}__isnull': True})
	# Not on the IP field: Django turns '' into NULL there, which would match no row
	return events.exclude(email='') if field == 'email' else events


def _top(events, field: str, limit: int) -> list:
	return [
		{'value': row[field], 'count': row['count']}
		for row in _present(events, field)
		.values(field).annotate(count=Count('id')).order_by('-count', field)[:limit]
	]


def current_lockouts() -> list:
	"""Emails and IPs locked out right now: [{kind, value, until}], soonest to unlock last."""
	since = timezone.now() - _window()
	recent = LoginEvent.objects.filter(event=LoginEventType.FAILED, created_at__gte=since)
	lockouts = []
	for field in ('email', 'ip'):
		candidates = _present(recent, field).values(field).annotate(count=Count('id')).filter(count__gte=settings.LOGIN_MAX_ATTEMPTS)
		for row in candidates:
			until = blocked_until(row[field] if field == 'email' else '', row[field] if field == 'ip' else None)
			if until:
				lockouts.append({'kind': field, 'value': row[field], 'until': until})
	return sorted(lockouts, key=lambda lockout: lockout['until'], reverse=True)


def summarize(start=None, end=None, top: int = 10) -> dict:
	events = filter_events(start, end)
	counts = dict(events.values_list('event').annotate(count=Count('id')))
	attacks = events.filter(event__in=_ATTACK_EVENTS)
	return {
		'succeeded': counts.get(LoginEventType.SUCCESS, 0),
		'failed': counts.get(LoginEventType.FAILED, 0),
		'blocked': counts.get(LoginEventType.BLOCKED, 0),
		'mfa_failed': counts.get(LoginEventType.MFA_FAILED, 0),
		'unique_ips': attacks.exclude(ip__isnull=True).values('ip').distinct().count(),
		'top_ips': _top(attacks, 'ip', top),
		'top_emails': _top(attacks, 'email', top),
		'locked_out': current_lockouts(),
	}


def purge_old_events(days: int = None) -> int:
	"""Hard-delete sign-in history older than LOGIN_EVENT_RETENTION_DAYS. Returns how many rows."""
	days = settings.LOGIN_EVENT_RETENTION_DAYS if days is None else days
	cutoff = timezone.now() - timedelta(days=days)
	deleted, _ = LoginEvent.all_objects.filter(created_at__lt=cutoff).hard_delete()
	return deleted
