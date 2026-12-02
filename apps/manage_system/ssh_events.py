"""
SSH login attempts on the server, for the Security page.

The web app can't read the system journal. Instead, a systemd timer (deploy/ssh-events.timer) runs
`manage.py import_ssh_events` every few minutes with read access to the journal for that one
process only. The command reads `journalctl -u ssh -o json` from where it last stopped (a journal
cursor file) and saves the lines that matter as SshEvent rows. Rows are kept for
settings.LOGIN_EVENT_RETENTION_DAYS, like the app's sign-in history.

Each connection is counted once:
	"Accepted publickey for deploy from 203.0.113.9 port 51234 ssh2: ED25519 SHA256:abc"  success
	"Invalid user admin from 198.51.100.7 port 40022"                                       invalid_user
	"Connection closed by authenticating user root 198.51.100.7 port 40022 [preauth]"       failed
	"Disconnected from authenticating user root 198.51.100.7 port 40022 [preauth]"          failed
	"banner exchange: Connection from 192.0.2.5 port 6000: invalid format"                  scanner
	"Unable to negotiate with 192.0.2.5 port 6000: no matching key exchange method found."  scanner
"Failed password ..." lines are skipped: the lines above already count those connections.
"""
import ipaddress
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Iterable, Optional

from django.conf import settings
from django.db.models import Count, Q
from django.utils import timezone

from apps.manage_system.models import SshEvent, SshEventType

_PATTERNS = (
	(SshEventType.SUCCESS, re.compile(
		r'^Accepted (?P<method>\S+) for (?P<user>\S+) from (?P<ip>\S+) port (?P<port>\d+)(?: \S+?)?(?:: (?P<key>.*))?$')),
	(SshEventType.INVALID_USER, re.compile(
		r'^Invalid user (?P<user>.*?) from (?P<ip>\S+) port (?P<port>\d+)')),
	(SshEventType.FAILED, re.compile(
		r'^(?:Connection closed by|Disconnected from) authenticating user (?P<user>\S+) (?P<ip>\S+) port (?P<port>\d+)')),
	(SshEventType.SCANNER, re.compile(
		r'^(?:banner exchange: Connection from|Unable to negotiate with) (?P<ip>\S+) port (?P<port>\d+)')),
)

ATTACK_EVENTS = (SshEventType.INVALID_USER, SshEventType.FAILED)


class SshImportError(Exception):
	pass


def _ip(value: str) -> Optional[str]:
	try:
		return str(ipaddress.ip_address(value))
	except ValueError:
		return None


def _message(entry: dict) -> str:
	message = entry.get('MESSAGE') or ''
	# journalctl writes non-UTF-8 messages as a list of byte values
	if isinstance(message, list):
		message = bytes(message).decode('utf-8', errors='replace')
	return str(message).strip()


def parse_entry(entry: dict) -> Optional[SshEvent]:
	"""A journal entry (one line of `journalctl -o json`) as an unsaved SshEvent, or None if it doesn't matter."""
	message = _message(entry)
	for event, pattern in _PATTERNS:
		match = pattern.match(message)
		if not match:
			continue
		groups = match.groupdict()
		micros = int(entry.get('__REALTIME_TIMESTAMP') or 0)
		return SshEvent(
			cursor=entry['__CURSOR'][:255],
			occurred_at=datetime.fromtimestamp(micros / 1_000_000, tz=dt_timezone.utc),
			event=event,
			username=(groups.get('user') or '')[:100],
			ip=_ip(groups.get('ip') or ''),
			port=int(groups['port']) if groups.get('port') else None,
			method=(groups.get('method') or '')[:40],
			key=(groups.get('key') or '')[:120],
			message=message[:500],
		)
	return None


def _save_batch(lines: Iterable[str]) -> tuple:
	"""Save the SSH events in journal JSON lines. Returns (how many were new, cursor of the last entry or None)."""
	events, cursor = [], None
	for line in lines:
		line = line.strip()
		if not line:
			continue
		try:
			entry = json.loads(line)
		except json.JSONDecodeError:
			continue
		if '__CURSOR' in entry:
			cursor = entry['__CURSOR']
			event = parse_entry(entry)
			if event:
				events.append(event)
	if not events:
		return 0, cursor
	before = SshEvent.all_objects.count()
	SshEvent.objects.bulk_create(events, batch_size=500, ignore_conflicts=True)
	return SshEvent.all_objects.count() - before, cursor


def save_entries(lines: Iterable[str]) -> int:
	"""Save the SSH events in journal JSON lines. Lines already imported are skipped. Returns how many were new."""
	return _save_batch(lines)[0]


def _read_cursor(cursor_file: str) -> Optional[str]:
	try:
		with open(cursor_file, encoding='utf-8') as file:
			return file.read().strip() or None
	except OSError:
		return None


def _write_cursor(cursor_file: str, cursor: str):
	temp = f'{cursor_file}.tmp'
	with open(temp, 'w', encoding='utf-8') as file:
		file.write(cursor)
	os.replace(temp, cursor_file)


def import_from_journal(cursor_file: str, unit: str = 'ssh', time_limit: int = 240, batch_size: int = 5000) -> int:
	"""
	Read new `journalctl -u <unit>` entries after the cursor in cursor_file and save them.

	Entries are streamed and saved in batches, and the cursor is written after each batch, so a big
	backlog never has to fit in one run: after time_limit seconds journalctl is stopped and the next run
	carries on from the last saved batch. Without a cursor (first run) only the retention period is read,
	since older rows would be purged anyway.
	"""
	command = ['journalctl', '-u', unit, '-o', 'json', '--no-pager', '-q']
	cursor = _read_cursor(cursor_file)
	command.append(f'--after-cursor={cursor}' if cursor else f'--since=-{settings.LOGIN_EVENT_RETENTION_DAYS}d')

	with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as stderr:
		try:
			process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=stderr, text=True, errors='replace')
		except FileNotFoundError as error:
			raise SshImportError('journalctl not found: run this on the server') from error
		watchdog = threading.Timer(time_limit, process.kill)
		watchdog.start()
		added, batch = 0, []
		try:
			for line in process.stdout:
				batch.append(line)
				if len(batch) >= batch_size:
					added += _save_and_move_cursor(cursor_file, batch)
					batch = []
			process.wait()
		finally:
			watchdog.cancel()
			if process.poll() is None:
				process.kill()
				process.wait()
		stopped_early = process.returncode == -signal.SIGKILL  # only the watchdog kills it here
		# Whatever was read before journalctl was stopped is complete JSON lines, so keep it too
		added += _save_and_move_cursor(cursor_file, batch)
		if process.returncode != 0 and not stopped_early:
			stderr.seek(0)
			raise SshImportError(f'journalctl failed ({process.returncode}): {stderr.read().strip()[:500]} '
								 '(does this user have journal access? see deploy/ssh-events.service)')
	return added


def _save_and_move_cursor(cursor_file: str, lines: list) -> int:
	added, cursor = _save_batch(lines)
	if cursor:
		_write_cursor(cursor_file, cursor)
	return added


def filter_events(start=None, end=None, event: str = None, search: str = None):
	"""SSH events for the Security page, newest first. 'search' matches the username or IP."""
	events = SshEvent.objects.all()
	if start:
		events = events.filter(occurred_at__gte=start)
	if end:
		events = events.filter(occurred_at__lte=end)
	if event:
		events = events.filter(event=event)
	search = (search or '').strip()
	if search:
		events = events.filter(Q(username__icontains=search) | Q(ip__icontains=search))
	return events


def _top(events, field: str, limit: int) -> list:
	events = events.exclude(ip__isnull=True) if field == 'ip' else events.exclude(**{field: ''})
	return [
		{'value': row[field], 'count': row['count']}
		for row in events.values(field).annotate(count=Count('id')).order_by('-count', field)[:limit]
	]


def summarize(start=None, end=None, top: int = 10) -> dict:
	events = filter_events(start, end)
	counts = dict(events.values_list('event').annotate(count=Count('id')))
	attacks = events.filter(event__in=ATTACK_EVENTS)
	return {
		'succeeded': counts.get(SshEventType.SUCCESS, 0),
		'invalid_user': counts.get(SshEventType.INVALID_USER, 0),
		'failed': counts.get(SshEventType.FAILED, 0),
		'scanner': counts.get(SshEventType.SCANNER, 0),
		'unique_ips': attacks.exclude(ip__isnull=True).values('ip').distinct().count(),
		'top_ips': _top(attacks, 'ip', top),
		'top_usernames': _top(attacks, 'username', top),
		# Real accounts being guessed matter more than random names
		'targeted_accounts': _top(events.filter(event=SshEventType.FAILED), 'username', top),
		'last_imported_at': last_import_time(),
	}


def _stamp_file() -> str:
	return f'{settings.SSH_EVENTS_CURSOR_FILE}.last-run'


def mark_imported():
	"""Note that an import just ran, even if it found nothing new (see last_import_time)."""
	with open(_stamp_file(), 'w', encoding='utf-8') as stamp:
		stamp.write(timezone.now().isoformat())


def last_import_time() -> Optional[datetime]:
	"""When the import last ran, so the page can warn when the timer isn't running."""
	try:
		return datetime.fromtimestamp(os.path.getmtime(_stamp_file()), tz=dt_timezone.utc)
	except OSError:
		return None


def purge_old_events(days: int = None) -> int:
	days = settings.LOGIN_EVENT_RETENTION_DAYS if days is None else days
	cutoff = timezone.now() - timedelta(days=days)
	deleted, _ = SshEvent.all_objects.filter(occurred_at__lt=cutoff).hard_delete()
	return deleted
