"""
Sign-in history and lockout (apps/users/login_activity.py), through the real GraphQL endpoint
and the Django admin login page.
"""
import json
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone
from graphql_jwt.settings import jwt_settings

from apps.budgets.tests import make_user
from apps.users import login_activity
from apps.users.models import LoginEvent, LoginEventType, LoginSource

URL = '/api/d2dstore/'
PASSWORD = 'Correct-Horse-42'
IP = '203.0.113.9'

LOGIN = '''
mutation($email: String!, $password: String!) {
  loginUser(email: $email, password: $password) { token }
}'''
CHANGE_PASSWORD = '''
mutation($email: String!, $old: String!, $new: String!) {
  resetPassword(email: $email, oldPassword: $old, newPassword: $new) { message }
}'''
EVENTS = '''
query($event: String, $search: String) {
  loginEvents(event: $event, search: $search) {
    totalCount pageData { event email ip reason userName source }
  }
}'''
SUMMARY = '''
{ loginActivitySummary {
    succeeded failed blocked uniqueIps
    topIps { value count } topEmails { value count } lockedOut { kind value until }
} }'''
LOCKED_MESSAGE = 'Too many failed sign-in attempts'


@override_settings(LOGIN_MAX_ATTEMPTS=3, LOGIN_LOCKOUT_MINUTES=15, SECURITY_ALERT_EMAIL='')
class LoginActivityTests(TestCase):
	def setUp(self):
		self.user = make_user()
		self.user.set_password(PASSWORD)
		self.user.save()

	def gql(self, query, ip=IP, auth=None, **variables):
		headers = {'HTTP_X_REAL_IP': ip, 'HTTP_USER_AGENT': 'test-agent'}
		if auth:
			headers['HTTP_AUTHORIZATION'] = f'{jwt_settings.JWT_AUTH_HEADER_PREFIX} {auth}'
		response = self.client.post(
			URL, json.dumps({'query': query, 'variables': variables}),
			content_type='application/json', **headers)
		return response.json()

	def login(self, email=None, password=PASSWORD, ip=IP):
		return self.gql(LOGIN, ip=ip, email=email or self.user.email, password=password)

	def error(self, body):
		self.assertIn('errors', body, body)
		return body['errors'][0]['message']

	def fail_logins(self, times, email=None, ip=IP):
		for _ in range(times):
			self.assertEqual(self.error(self.login(email=email, password='wrong', ip=ip)), 'Invalid credentials')

	def admin_token(self):
		admin = make_user(is_superuser=True, is_staff=True)
		admin.set_password(PASSWORD)
		admin.save()
		body = self.login(email=admin.email, ip='198.51.100.1')
		self.assertNotIn('errors', body, body)
		return body['data']['loginUser']['token']

	# Recording

	def test_failed_sign_in_is_recorded_with_ip_and_reason(self):
		self.fail_logins(1)
		self.fail_logins(1, email='Nobody@Example.com')

		events = list(LoginEvent.objects.order_by('created_at'))
		self.assertEqual([e.event for e in events], [LoginEventType.FAILED] * 2)
		self.assertEqual((events[0].user, events[0].reason, events[0].ip), (self.user, 'bad_password', IP))
		self.assertEqual((events[1].user, events[1].email, events[1].reason), (None, 'nobody@example.com', 'unknown_email'))
		self.assertEqual(events[0].user_agent, 'test-agent')

	def test_successful_sign_in_is_recorded(self):
		self.assertNotIn('errors', self.login())
		event = LoginEvent.objects.get()
		self.assertEqual((event.event, event.user, event.ip), (LoginEventType.SUCCESS, self.user, IP))

	def test_disabled_account_is_recorded_as_inactive(self):
		self.user.is_active = False
		self.user.save()
		self.fail_logins(1, ip=IP)
		self.assertEqual(LoginEvent.objects.get().reason, 'inactive')

	# Lockout

	def test_email_is_locked_after_max_failures_even_with_the_right_password(self):
		self.fail_logins(3, ip='192.0.2.1')

		# A different IP doesn't help: the email itself is locked
		self.assertIn(LOCKED_MESSAGE, self.error(self.login(ip='192.0.2.2')))
		self.assertTrue(LoginEvent.objects.filter(event=LoginEventType.BLOCKED, ip='192.0.2.2').exists())

	def test_ip_is_locked_after_max_failures_across_different_emails(self):
		for n in range(3):
			self.fail_logins(1, email=f'guess{n}@example.com')

		self.assertIn(LOCKED_MESSAGE, self.error(self.login()))
		# Another IP can still sign in to the same account
		self.assertNotIn('errors', self.login(ip='192.0.2.50'))

	def test_lock_ends_once_failures_leave_the_window(self):
		self.fail_logins(3)
		LoginEvent.objects.update(created_at=timezone.now() - timedelta(minutes=16))

		self.assertNotIn('errors', self.login())

	def test_success_clears_the_failure_count(self):
		self.fail_logins(2)
		self.assertNotIn('errors', self.login())
		self.fail_logins(2)

		self.assertNotIn('errors', self.login())

	def test_blocked_attempts_dont_extend_the_lock(self):
		self.fail_logins(3)
		self.login()  # blocked
		LoginEvent.objects.filter(event=LoginEventType.FAILED) \
			.update(created_at=timezone.now() - timedelta(minutes=16))

		self.assertNotIn('errors', self.login())

	def test_change_password_shares_the_lockout(self):
		token = self.login()['data']['loginUser']['token']
		for _ in range(3):
			body = self.gql(CHANGE_PASSWORD, auth=token, email=self.user.email, old='wrong', new='Another-Horse-43')
			self.assertEqual(self.error(body), 'Your current password is incorrect')

		body = self.gql(CHANGE_PASSWORD, auth=token, email=self.user.email, old=PASSWORD, new='Another-Horse-43')
		self.assertIn(LOCKED_MESSAGE, self.error(body))
		self.user.refresh_from_db()
		self.assertTrue(self.user.check_password(PASSWORD))

	# Alerts

	@override_settings(SECURITY_ALERT_EMAIL='admin@example.com')
	def test_alerts_once_when_the_limit_is_reached(self):
		with mock.patch.object(login_activity, 'send_after_commit') as send:
			self.fail_logins(2)
			send.assert_not_called()
			self.fail_logins(1)
			self.login()  # blocked: no new alert

		# One alert for the email and one for the IP, both reaching the limit together
		self.assertEqual(send.call_count, 2)
		recipients = {call.args[1] for call in send.call_args_list}
		locked = {call.args[2] for call in send.call_args_list}
		self.assertEqual(recipients, {'admin@example.com'})
		self.assertEqual(locked, {f'email {self.user.email}', f'IP address {IP}'})
		self.assertEqual(len(send.call_args_list[0].args[3]), 3)

	def test_no_alert_without_an_alert_email(self):
		with mock.patch.object(login_activity, 'send_after_commit') as send:
			self.fail_logins(3)
		send.assert_not_called()

	# Security page queries

	def test_login_events_query_is_superuser_only(self):
		user_token = self.login()['data']['loginUser']['token']
		self.assertIn('errors', self.gql(EVENTS, auth=user_token))

	def test_login_events_query_filters_and_shows_accounts(self):
		token = self.admin_token()
		self.fail_logins(1)
		self.fail_logins(1, email='root@example.com', ip='192.0.2.7')

		body = self.gql(EVENTS, auth=token, event='failed')
		self.assertNotIn('errors', body, body)
		data = body['data']['loginEvents']
		self.assertEqual(data['totalCount'], 2)
		first = data['pageData'][0]
		self.assertEqual((first['email'], first['ip'], first['reason'], first['userName']),
						 ('root@example.com', '192.0.2.7', 'unknown_email', None))
		self.assertEqual(data['pageData'][1]['userName'], str(self.user))

		data = self.gql(EVENTS, auth=token, search='192.0.2')['data']['loginEvents']
		self.assertEqual(data['totalCount'], 1)

	def test_summary_counts_top_attackers_and_lockouts(self):
		token = self.admin_token()
		for name in ('admin', 'root', 'admin'):
			self.fail_logins(1, email=f'{name}@example.com')

		body = self.gql(SUMMARY, auth=token)
		self.assertNotIn('errors', body, body)
		summary = body['data']['loginActivitySummary']
		self.assertEqual((summary['succeeded'], summary['failed'], summary['uniqueIps']), (1, 3, 1))
		self.assertEqual(summary['topIps'], [{'value': IP, 'count': 3}])
		self.assertEqual(summary['topEmails'][0], {'value': 'admin@example.com', 'count': 2})
		self.assertEqual([(l['kind'], l['value']) for l in summary['lockedOut']], [('ip', IP)])

	# Django admin and retention

	def test_admin_sign_in_is_recorded_and_locked(self):
		admin = make_user(is_superuser=True, is_staff=True)
		admin.set_password(PASSWORD)
		admin.save()

		def admin_login(password):
			return self.client.post('/api/admin/login/', {'username': admin.email, 'password': password},
									HTTP_X_REAL_IP=IP)

		for _ in range(3):
			self.assertEqual(admin_login('wrong').status_code, 200)  # the form again, with an error
		response = admin_login(PASSWORD)
		self.assertContains(response, LOCKED_MESSAGE)

		events = LoginEvent.objects.filter(source=LoginSource.ADMIN)
		self.assertEqual(events.filter(event=LoginEventType.FAILED).count(), 3)
		self.assertEqual(events.filter(event=LoginEventType.BLOCKED).count(), 1)

	def test_admin_sign_in_success_is_recorded(self):
		admin = make_user(is_superuser=True, is_staff=True)
		admin.set_password(PASSWORD)
		admin.save()

		response = self.client.post('/api/admin/login/', {'username': admin.email, 'password': PASSWORD})
		self.assertEqual(response.status_code, 302)
		self.assertTrue(LoginEvent.objects.filter(
			event=LoginEventType.SUCCESS, source=LoginSource.ADMIN, user=admin).exists())

	@override_settings(LOGIN_EVENT_RETENTION_DAYS=90)
	def test_purge_deletes_only_old_events(self):
		self.fail_logins(2)
		LoginEvent.objects.filter(pk=LoginEvent.objects.first().pk) \
			.update(created_at=timezone.now() - timedelta(days=91))

		self.assertEqual(login_activity.purge_old_events(), 1)
		self.assertEqual(LoginEvent.all_objects.count(), 1)
