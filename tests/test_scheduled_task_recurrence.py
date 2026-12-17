from datetime import datetime, timedelta, timezone
from unittest import TestCase

from src.reminder_recurrence import RecurrenceError
from src.scheduled_task_recurrence import MIN_TASK_INTERVAL_SECONDS, next_occurrence, parse_task_schedule


def utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


class ScheduledRecurrenceTests(TestCase):
    def parse(self, text, now="2027-01-01T00:00", **options):
        minimum = options.pop("minimum", MIN_TASK_INTERVAL_SECONDS)
        return parse_task_schedule(text, utc(now), minimum, **options)

    def test_each_command_pattern_uses_the_shared_calendar(self):
        cases = [
            ("every 6h", "2027-01-01T06:00", "2027-01-01T12:00"),
            ("daily at 08:00", "2027-01-01T08:00", "2027-01-02T08:00"),
            ("weekly friday at 15:00", "2027-01-01T15:00", "2027-01-08T15:00"),
            ("weekly monday,wednesday,friday at 15:00", "2027-01-01T15:00", "2027-01-04T15:00"),
            ("monthly 31 at 09:00", "2027-01-31T09:00", "2027-03-31T09:00"),
            ("monthly last at 18:00", "2027-01-31T18:00", "2027-02-28T18:00"),
            ("annual 12-15 at 09:00", "2027-12-15T09:00", "2028-12-15T09:00"),
        ]
        for schedule, first, second in cases:
            with self.subTest(schedule=schedule):
                first_at, anchor, rule = self.parse(f"{schedule} ; tz UTC")
                self.assertEqual(first_at, utc(first))
                self.assertEqual(anchor, first_at)
                self.assertIsNone(rule.remaining_count)
                self.assertEqual(next_occurrence(rule, anchor, first_at + timedelta(minutes=3)), utc(second))
                self.assertEqual(rule.latest_at_or_before(utc(second) + timedelta(minutes=3), scheduled=anchor), utc(second))

    def test_explicit_anchors_and_fixed_intervals_preserve_alignment(self):
        first, anchor, fixed = self.parse("every 1d ; start 2027-03-13T08:00", now="2027-03-13T12:00")
        self.assertEqual(first, utc("2027-03-13T13:00"))
        self.assertEqual(fixed.latest_at_or_before(utc("2027-03-15T15:00"), scheduled=anchor), utc("2027-03-15T13:00"))
        self.assertEqual(next_occurrence(fixed, anchor, utc("2027-03-15T15:00")), utc("2027-03-16T13:00"))
        edited, retained, rule = self.parse("every 1d ; count 3", now="2027-03-15T15:00", previous=fixed, anchor=anchor)
        self.assertEqual((edited, retained, rule.remaining_count), (utc("2027-03-16T13:00"), anchor, 3))

    def test_wall_clock_dst_gap_and_fold_and_leap_year(self):
        spring, _, rule = self.parse("daily at 02:30 ; start 2027-03-14", now="2027-03-13T23:00")
        self.assertEqual(spring, utc("2027-03-14T07:30"))
        self.assertEqual(rule.latest_at_or_before(utc("2027-03-14T08:00"), scheduled=spring), spring)
        self.assertEqual(rule.next_after(spring), utc("2027-03-15T06:30"))
        fall, _, rule = self.parse("daily at 01:30 ; start 2027-11-07", now="2027-11-06T23:00")
        self.assertEqual(fall, utc("2027-11-07T05:30"))
        self.assertEqual(rule.latest_at_or_before(utc("2027-11-07T06:50"), scheduled=fall), fall)
        self.assertEqual(rule.next_after(fall), utc("2027-11-08T06:30"))
        leap, _, rule = self.parse("annual 02-29 at 10:00 ; tz UTC ; start 2096-02-29", now="2096-01-01T00:00")
        self.assertEqual(rule.next_after(leap), utc("2104-02-29T10:00"))
        self.assertEqual(rule.latest_at_or_before(utc("2103-12-01T10:00"), scheduled=leap), leap)

    def test_attempt_and_date_limits_can_be_combined_preserved_and_cleared(self):
        _, anchor, previous = self.parse("daily at 08:00 ; count 4 ; until 2027-03-14")
        self.assertEqual(previous.deadline(), utc("2027-03-15T04:00") - timedelta(microseconds=1))
        self.assertEqual(previous.remaining_count, 4)
        _, next_anchor, rule = self.parse("weekly friday at 09:00", previous=previous, anchor=anchor)
        self.assertEqual((rule.timezone, rule.until, rule.remaining_count), (previous.timezone, previous.until, 4))
        self.assertNotEqual(next_anchor, anchor)
        _, _, rule = self.parse("daily at 08:00 ; count none ; until none", previous=previous, anchor=anchor)
        self.assertIsNone(rule.deadline())
        self.assertIsNone(rule.remaining_count)
        first, _, exact = self.parse("daily at 08:00 ; tz UTC ; until 2027-01-01T03:00:00-05:00")
        self.assertEqual(first, exact.deadline())
        self.assertIsNone(exact.next_after(first))

    def test_invalid_commands_and_conflicting_first_slots(self):
        invalid = ["daily at 25:00", "every 299s", "every 5m ; start invalid", "daily at 08:00 ; freq monthly",
                   "weekly friday,friday at 10:00", "weekly blursday at 10:00", "monthly 32 at 09:00",
                   "annual 04-31 at 09:00", "daily at 08:00 ; tz Over/There", "daily at 08:00 ; count 0",
                   "daily at 08:00 ; count 5 ; count 2", "daily at 08:00 ; until 2027-01-02T12:00",
                   "daily at 08:00 ; tz UTC ; until 2027-01-01T07:59Z", "daily at 08:00 ; start 2027-01-02T09:00",
                   "weekly friday at 10:00 ; start 2027-01-02", "monthly last at 09:00 ; start 2027-02-27",
                   "tomorrow at 9am ; count 2"]
        for schedule in invalid:
            with self.subTest(schedule=schedule), self.assertRaises(RecurrenceError):
                self.parse(schedule)
        first, anchor, rule = self.parse("every 20s ; tz UTC", minimum=15)
        self.assertEqual((first, anchor, rule.interval_seconds), (utc("2027-01-01T00:00:20"), first, 20))
