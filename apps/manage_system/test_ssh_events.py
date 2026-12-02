"""SSH login history imported from the journal (apps/manage_system/ssh_events.py)."""
import io
import json
import os
import tempfile
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from graphql_jwt.shortcuts import get_token
from graphql_jwt.settings import jwt_settings

from apps.budgets.tests import make_user
from apps.manage_system import ssh_events
from apps.manage_system.models import SshEvent, SshEventType

T0 = 1764662400_000000  # 2025-12-02 08:00:00 UTC, in microseconds like the journal


def entry(n, message, seconds=0):
	return json.dumps({
		'__CURSOR': f's=abc;i={n:x}', '__REALTIME_TIMESTAMP': str(T0 + seconds * 1_000_000),
		'_SYSTEMD_UNIT': 'ssh.service', 'SYSLOG_IDENTIFIER': 'sshd', 'MESSAGE': message,
	})


JOURNAL = [
	entry(1, 'Server listening on 0.0.0.0 port 22.'),
	entry(2, 'Accepted publickey for deploy from 203.0.113.9 port 51234 ssh2: ED25519 SHA256:AbCdEf123'),
	entry(3, 'pam_unix(sshd:session): session opened for user deploy(uid=1000) by deploy(uid=0)'),
	entry(4, 'Invalid user admin from 198.51.100.7 port 40022', 60),
	entry(5, 'Connection closed by invalid user admin 198.51.100.7 port 40022 [preauth]', 61),
	entry(6, 'Invalid user oracle from 198.51.100.7 port 40030', 62),
	entry(7, 'Invalid user  from 198.51.100.8 port 40031', 63),
	entry(8, 'Connection closed by authenticating user root 198.51.100.7 port 40040 [preauth]', 64),
	entry(9, 'Disconnected from authenticating user root 2001:db8::1 port 40041 [preauth]', 65),
	entry(10, 'banner exchange: Connection from 192.0.2.5 port 6000: invalid format', 66),
	entry(11, 'Unable to negotiate with 192.0.2.6 port 6001: no matching key exchange method found.', 67),
	entry(12, 'Failed password for invalid user admin from 198.51.100.7 port 40022 ssh2', 68),
	'not json',
]

SUMMARY = '''{ sshActivitySummary {
  succeeded invalidUser failed scanner uniqueIps
  topIps { value count } topUsernames { value count } targetedAccounts { value count } lastImportedAt
} }'''
EVENTS = 'query($search: String) { sshEvents(search: $search) { totalCount pageData { event username ip } } }'


class SshEventTests(TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
		self.addCleanup(self.tmp.cleanup)
		override = override_settings(SSH_EVENTS_CURSOR_FILE=os.path.join(self.tmp.name, 'cursor'))
		override.enable()
		self.addCleanup(override.disable)

	def gql(self, query, user, **variables):
		response = self.client.post(
			'/api/d2dstore/', json.dumps({'query': query, 'variables': variables}), content_type='application/json',
			HTTP_AUTHORIZATION=f'{jwt_settings.JWT_AUTH_HEADER_PREFIX} {get_token(user)}')
		return response.json()

	def test_parses_each_connection_once(self):
		self.assertEqual(ssh_events.save_entries(JOURNAL), 8)

		rows = {(e.event, e.username, e.ip) for e in SshEvent.objects.all()}
		self.assertEqual(rows, {
			(SshEventType.SUCCESS, 'deploy', '203.0.113.9'),
			(SshEventType.INVALID_USER, 'admin', '198.51.100.7'),
			(SshEventType.INVALID_USER, 'oracle', '198.51.100.7'),
			(SshEventType.INVALID_USER, '', '198.51.100.8'),
			(SshEventType.FAILED, 'root', '198.51.100.7'),
			(SshEventType.FAILED, 'root', '2001:db8::1'),
			(SshEventType.SCANNER, '', '192.0.2.5'),
			(SshEventType.SCANNER, '', '192.0.2.6'),
		})
		success = SshEvent.objects.get(event=SshEventType.SUCCESS)
		self.assertEqual((success.method, success.key, success.port), ('publickey', 'ED25519 SHA256:AbCdEf123', 51234))
		self.assertEqual(success.occurred_at.isoformat(), '2025-12-02T08:00:00+00:00')

	def test_importing_again_adds_nothing(self):
		ssh_events.save_entries(JOURNAL)
		self.assertEqual(ssh_events.save_entries(JOURNAL), 0)
		self.assertEqual(SshEvent.objects.count(), 8)

	def test_non_utf8_message_is_decoded(self):
		raw = json.dumps({'__CURSOR': 'x', '__REALTIME_TIMESTAMP': str(T0),
						  'MESSAGE': list(b'Invalid user \xff\xfe from 198.51.100.9 port 1')})
		self.assertEqual(ssh_events.save_entries([raw]), 1)
		self.assertEqual(SshEvent.objects.get().ip, '198.51.100.9')

	def fake_journalctl(self, lines, exit_code=0, stderr='', sleep=0):
		"""Put a `journalctl` on PATH that prints lines, records its arguments, then optionally sleeps."""
		bin_dir = os.path.join(self.tmp.name, 'bin')
		os.makedirs(bin_dir, exist_ok=True)
		with open(os.path.join(self.tmp.name, 'journal.txt'), 'w', encoding='utf-8') as file:
			file.write('\n'.join(lines) + '\n')
		script = os.path.join(bin_dir, 'journalctl')
		with open(script, 'w', encoding='utf-8') as file:
			file.write(
				f'#!/bin/sh\necho "$@" >> "{self.tmp.name}/args.txt"\ncat "{self.tmp.name}/journal.txt"\n'
				f'echo "{stderr}" >&2\n'
				# exec, so the watchdog's kill reaches sleep (one process, like the real journalctl)
				+ (f'exec sleep {sleep}\n' if sleep else f'exit {exit_code}\n'))
		os.chmod(script, 0o755)
		patcher = mock.patch.dict(os.environ, {'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'})
		patcher.start()
		self.addCleanup(patcher.stop)

	def calls(self):
		with open(os.path.join(self.tmp.name, 'args.txt'), encoding='utf-8') as file:
			return file.read().splitlines()

	def cursor(self):
		with open(os.path.join(self.tmp.name, 'cursor'), encoding='utf-8') as file:
			return file.read()

	@override_settings(LOGIN_EVENT_RETENTION_DAYS=90)
	def test_command_reads_the_retention_period_first_then_continues_after_the_cursor(self):
		self.fake_journalctl(JOURNAL)
		out = io.StringIO()
		call_command('import_ssh_events', stdout=out)

		self.assertIn('Imported 8 new SSH events', out.getvalue())
		self.assertIsNotNone(ssh_events.last_import_time())
		self.assertEqual(self.cursor(), 's=abc;i=c')

		call_command('import_ssh_events', stdout=io.StringIO())
		first, second = self.calls()
		self.assertTrue(first.startswith('-u ssh -o json'))
		self.assertIn('--since=-90d', first)
		self.assertIn('--after-cursor=s=abc;i=c', second)
		self.assertEqual(SshEvent.objects.count(), 8)

	def test_a_slow_journal_keeps_what_was_read_and_the_next_run_carries_on(self):
		self.fake_journalctl(JOURNAL, sleep=30)
		added = ssh_events.import_from_journal(os.path.join(self.tmp.name, 'cursor'), time_limit=1, batch_size=3)

		self.assertEqual(added, 8)
		self.assertEqual(self.cursor(), 's=abc;i=c')

	def test_command_reports_missing_journal_access(self):
		self.fake_journalctl([], exit_code=1, stderr='No journal files were opened due to insufficient permissions.')
		with self.assertRaisesMessage(Exception, 'insufficient permissions'):
			call_command('import_ssh_events', stdout=io.StringIO())
		self.assertIsNone(ssh_events.last_import_time())

	def test_summary_and_events_queries_are_superuser_only(self):
		ssh_events.save_entries(JOURNAL)
		ssh_events.mark_imported()
		self.assertIn('errors', self.gql(SUMMARY, make_user()))

		admin = make_user(is_superuser=True, is_staff=True)
		body = self.gql(SUMMARY, admin)
		self.assertNotIn('errors', body, body)
		summary = body['data']['sshActivitySummary']
		self.assertEqual(
			(summary['succeeded'], summary['invalidUser'], summary['failed'], summary['scanner'], summary['uniqueIps']),
			(1, 3, 2, 2, 3))
		self.assertEqual(summary['topIps'][0], {'value': '198.51.100.7', 'count': 3})
		self.assertEqual(summary['topUsernames'][0], {'value': 'root', 'count': 2})
		self.assertEqual(summary['targetedAccounts'], [{'value': 'root', 'count': 2}])
		self.assertTrue(summary['lastImportedAt'])

		body = self.gql(EVENTS, admin, search='198.51.100.7')
		self.assertEqual(body['data']['sshEvents']['totalCount'], 3)

	@override_settings(LOGIN_EVENT_RETENTION_DAYS=90)
	def test_purge_deletes_only_old_events(self):
		ssh_events.save_entries(JOURNAL)
		SshEvent.objects.filter(event=SshEventType.SCANNER).update(occurred_at=timezone.now() - timedelta(days=91))
		SshEvent.objects.exclude(event=SshEventType.SCANNER).update(occurred_at=timezone.now())

		self.assertEqual(ssh_events.purge_old_events(), 2)
		self.assertEqual(SshEvent.all_objects.count(), 6)
