from datetime import date
from itertools import islice

from django.test import SimpleTestCase

from apps.recurring.schedule import MONTHLY, YEARLY, Schedule, last_due, next_due, occurrences


def monthly(start, day=None, **options):
	return Schedule(MONTHLY, options.pop('interval', 1), day or start.day, None, start, **options)


def yearly(start, day=None, month=None, **options):
	return Schedule(YEARLY, options.pop('interval', 1), day or start.day, month or start.month,
		start, **options)


def first(schedule, count):
	return list(islice(occurrences(schedule), count))


class MonthlyTests(SimpleTestCase):
	def test_month_ends_clamp_without_drifting(self):
		self.assertEqual(first(monthly(date(2027, 1, 31)), 4),
			[date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)])

	def test_leap_february(self):
		self.assertEqual(first(monthly(date(2028, 1, 30)), 2), [date(2028, 1, 30), date(2028, 2, 29)])

	def test_anchor_before_the_start_day_begins_next_month(self):
		self.assertEqual(first(monthly(date(2026, 1, 20), day=5), 2),
			[date(2026, 2, 5), date(2026, 3, 5)])

	def test_anchor_after_the_start_day_begins_this_month(self):
		self.assertEqual(first(monthly(date(2026, 1, 20), day=25), 1), [date(2026, 1, 25)])

	def test_every_3_months_across_a_year(self):
		self.assertEqual(first(monthly(date(2026, 11, 15), interval=3), 3),
			[date(2026, 11, 15), date(2027, 2, 15), date(2027, 5, 15)])

	def test_end_is_included(self):
		schedule = monthly(date(2026, 1, 10), end=date(2026, 3, 10))
		self.assertEqual(list(occurrences(schedule)), [date(2026, 1, 10), date(2026, 2, 10), date(2026, 3, 10)])

	def test_count_limits_the_dates(self):
		self.assertEqual(len(list(occurrences(monthly(date(2026, 1, 1), count=12)))), 12)

	def test_until_and_after(self):
		schedule = monthly(date(2026, 1, 10))
		dates = occurrences(schedule, until=date(2026, 4, 10), after=date(2026, 2, 10))
		self.assertEqual(list(dates), [date(2026, 3, 10), date(2026, 4, 10)])

	def test_count_starts_from_the_first_date_even_with_after(self):
		schedule = monthly(date(2026, 1, 10), count=3)
		self.assertEqual(list(occurrences(schedule, after=date(2026, 1, 10))),
			[date(2026, 2, 10), date(2026, 3, 10)])


class YearlyTests(SimpleTestCase):
	def test_feb_29_falls_on_feb_28_in_other_years(self):
		self.assertEqual(first(yearly(date(2024, 2, 29)), 5),
			[date(2024, 2, 29), date(2025, 2, 28), date(2026, 2, 28), date(2027, 2, 28), date(2028, 2, 29)])

	def test_anchor_month_already_past_begins_next_year(self):
		self.assertEqual(first(yearly(date(2026, 6, 1), day=15, month=3), 2),
			[date(2027, 3, 15), date(2028, 3, 15)])

	def test_every_2_years(self):
		self.assertEqual(first(yearly(date(2026, 1, 5), interval=2), 3),
			[date(2026, 1, 5), date(2028, 1, 5), date(2030, 1, 5)])

	def test_months_per_period(self):
		self.assertEqual(yearly(date(2026, 1, 5), interval=2).months_per_period, 24)
		self.assertEqual(monthly(date(2026, 1, 5), interval=3).months_per_period, 3)


class NextAndLastTests(SimpleTestCase):
	def test_next_due(self):
		schedule = monthly(date(2026, 1, 31), end=date(2026, 3, 31))
		self.assertEqual(next_due(schedule), date(2026, 1, 31))
		self.assertEqual(next_due(schedule, after=date(2026, 1, 31)), date(2026, 2, 28))
		self.assertIsNone(next_due(schedule, after=date(2026, 3, 31)))

	def test_last_due(self):
		self.assertEqual(last_due(monthly(date(2026, 1, 31), count=2)), date(2026, 2, 28))
		self.assertIsNone(last_due(monthly(date(2026, 1, 31))))
