from datetime import date
from io import StringIO

from django.core import mail
from django.core.management import call_command
from django.test import TestCase

from apps.budgets.tests import item_by_name, make_store, make_user
from apps.stores.summary import is_period_end, period_range, previous_range
from apps.users.models import Currency, UserSettings

SUNDAY = date(2026, 11, 29)


def run(period='weekly', on=SUNDAY, **options):
	out = StringIO()
	call_command('send_transaction_report', type=period, date=on, stdout=out, **options)
	return out.getvalue()


class PeriodTests(TestCase):
	def test_ranges(self):
		self.assertEqual(period_range('weekly', SUNDAY), (date(2026, 11, 23), SUNDAY))
		self.assertEqual(period_range('monthly', date(2026, 11, 30)), (date(2026, 11, 1), date(2026, 11, 30)))
		self.assertEqual(period_range('yearly', date(2026, 12, 31)), (date(2026, 1, 1), date(2026, 12, 31)))
		self.assertEqual(previous_range('weekly', date(2026, 11, 23)), (date(2026, 11, 16), date(2026, 11, 22)))
		self.assertEqual(previous_range('monthly', date(2026, 3, 1)), (date(2026, 2, 1), date(2026, 2, 28)))
		self.assertEqual(previous_range('yearly', date(2026, 1, 1)), (date(2025, 1, 1), date(2025, 12, 31)))

	def test_period_end(self):
		self.assertTrue(is_period_end('weekly', SUNDAY))
		self.assertFalse(is_period_end('weekly', date(2026, 11, 28)))
		self.assertTrue(is_period_end('monthly', date(2026, 2, 28)))
		self.assertFalse(is_period_end('monthly', date(2026, 11, 29)))
		self.assertTrue(is_period_end('yearly', date(2026, 12, 31)))
		self.assertFalse(is_period_end('yearly', date(2026, 11, 30)))


class SummaryCommandTests(TestCase):
	def setUp(self):
		self.user = make_user()

	def test_sends_summary_with_totals_and_categories(self):
		food = item_by_name(self.user, 'food')
		make_store(self.user, 3000, date(2026, 11, 24), item=food)
		make_store(self.user, 1000, date(2026, 11, 25))
		make_store(self.user, 10000, date(2026, 11, 26), is_inflow=True)
		make_store(self.user, 2000, date(2026, 11, 17))  # last week
		make_store(self.user, 99999, date(2026, 11, 30))  # after the summary date
		run()
		self.assertEqual(len(mail.outbox), 1)
		message = mail.outbox[0]
		self.assertEqual(message.subject, 'Your weekly summary: 23 – 29 Nov 2026')
		html = message.alternatives[0][0]
		for text in ('10,000', '4,000', '+6,000', 'Food', 'Not categorised', 'Where your money went',
				'Latest transactions', 'weekly summaries are turned on'):
			self.assertIn(text, html)
		self.assertNotIn('99,999', html)
		self.assertIn('more</strong> than last week', html)

	def test_empty_period(self):
		run()
		self.assertEqual(len(mail.outbox), 1)
		self.assertIn('Record a transaction', mail.outbox[0].alternatives[0][0])

	def test_currency_code(self):
		currency = Currency.objects.create(code='RWF', name='Rwandan Franc')
		UserSettings.objects.create(user=self.user, default_currency=currency)
		make_store(self.user, 1500, SUNDAY)
		run()
		html = mail.outbox[0].alternatives[0][0]
		self.assertIn('RWF 1,500', html)
		self.assertIn('Expenses · RWF', html)

	def test_yearly_has_month_breakdown(self):
		make_store(self.user, 500, date(2026, 3, 4))
		make_store(self.user, 700, date(2026, 10, 4))
		run('yearly', date(2026, 12, 31))
		html = mail.outbox[0].alternatives[0][0]
		self.assertIn('Month by month', html)
		self.assertIn('March', html)
		self.assertIn('Largest expenses', html)

	def test_respects_each_summary_setting(self):
		UserSettings.objects.create(user=self.user, weekly_summary=False)
		run('weekly')
		self.assertEqual(len(mail.outbox), 0)
		run('monthly', date(2026, 11, 30))
		self.assertEqual(len(mail.outbox), 1)

	def test_email_notifications_off_stops_all_summaries(self):
		UserSettings.objects.create(user=self.user, email_notifications=False)
		for period, on in (('weekly', SUNDAY), ('monthly', date(2026, 11, 30)), ('yearly', date(2026, 12, 31))):
			run(period, on)
		self.assertEqual(len(mail.outbox), 0)

	def test_skips_disabled_and_invited_users(self):
		make_user(is_active=False)
		make_user(is_verified=False)
		run()
		self.assertEqual([m.to for m in mail.outbox], [[self.user.email]])

	def test_only_one_user(self):
		other = make_user()
		run(email=other.email)
		self.assertEqual([m.to for m in mail.outbox], [[other.email]])


class NotificationSettingsTests(TestCase):
	def test_defaults_before_saving(self):
		settings = UserSettings.for_user(make_user())
		self.assertIsNone(UserSettings.objects.filter(user=settings.user).first())
		self.assertTrue(settings.wants_budget_alerts)
		self.assertTrue(all(settings.wants_summary(period) for period in ('weekly', 'monthly', 'yearly')))

	def test_saving_one_toggle_keeps_the_others_on(self):
		user = make_user()
		UserSettings.objects.create(user=user, weekly_summary=False)
		settings = UserSettings.for_user(user)
		self.assertFalse(settings.wants_summary('weekly'))
		self.assertTrue(settings.wants_summary('monthly'))
		self.assertTrue(settings.wants_budget_alerts)
