from datetime import datetime, timedelta, timezone
from unittest import TestCase
from zoneinfo import ZoneInfo

from src.reminder_recurrence import Recurrence, RecurrenceError, build_recurrence


def utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


def rule(frequency, *, zone="UTC", **options):
    return build_recurrence({"frequency": frequency, **options}, ZoneInfo(zone))


class RecurrenceTests(TestCase):
    def test_fixed_intervals_keep_elapsed_time_and_alignment_after_downtime(self):
        start = utc("2001-01-01T00:03:27")
        late = utc("2027-03-13T07:05:26")
        fixed = rule("interval", interval_seconds=1800, zone="America/Detroit")
        self.assertEqual(fixed.next_after(late, scheduled=start), utc("2027-03-13T07:33:27"))
        start = utc("2027-03-13T13:00")
        self.assertEqual(rule("interval", interval_seconds=86400).next_after(start, scheduled=start), utc("2027-03-14T13:00"))
        self.assertEqual(rule("interval", interval_seconds=172800).next_after(start, scheduled=start), utc("2027-03-15T13:00"))
        self.assertEqual(rule("interval", interval_seconds=21600).next_after(start), utc("2027-03-13T19:00"))

    def test_calendar_time_survives_changes_in_utc_offset_and_late_delivery(self):
        daily = rule("daily", local_time="08:00", zone="America/Detroit")
        self.assertEqual(daily.next_after(utc("2027-03-13T13:05")), utc("2027-03-14T12:00"))
        self.assertEqual(daily.next_after(utc("2027-11-06T12:45")), utc("2027-11-07T13:00"))
        self.assertEqual(daily.next_after(utc("2048-11-09T15:15")), utc("2048-11-10T13:00"))

    def test_dst_gap_advances_by_the_gap_and_fold_occurs_once(self):
        spring = rule("daily", local_time="02:30", zone="America/Detroit")
        adjusted = spring.next_after(utc("2027-03-14T05:00"))
        self.assertEqual(adjusted, utc("2027-03-14T07:30"))
        self.assertTrue(spring.matches(adjusted))
        self.assertEqual(spring.next_after(adjusted), utc("2027-03-15T06:30"))

        fall = rule("daily", local_time="01:30", zone="America/Detroit")
        first = fall.next_after(utc("2027-11-07T04:00"))
        self.assertEqual(first, utc("2027-11-07T05:30"))
        self.assertFalse(fall.matches(utc("2027-11-07T06:30")))
        self.assertEqual(fall.next_after(first), utc("2027-11-08T06:30"))

    def test_weekly_handles_one_or_more_days_and_sorts_the_rule(self):
        monday = rule("weekly", local_time="07:00", weekdays=["monday"])
        self.assertEqual(monday.next_after(utc("2027-03-15T07:01")), utc("2027-03-22T07:00"))
        weekdays = rule("weekly", local_time="18:00", weekdays=["friday", "monday", "wednesday"])
        self.assertEqual(weekdays.weekdays, ("monday", "wednesday", "friday"))
        self.assertEqual(weekdays.next_after(utc("2027-03-15T18:05")), utc("2027-03-17T18:00"))
        self.assertEqual(weekdays.next_after(utc("2027-03-19T18:00")), utc("2027-03-22T18:00"))
        weekend = rule("weekly", local_time="10:00", weekdays=["saturday", "sunday"])
        self.assertEqual(weekend.next_after(utc("2027-03-20T10:00")), utc("2027-03-21T10:00"))

    def test_monthly_skips_missing_dates_and_last_day_tracks_actual_month_end(self):
        thirty_first = rule("monthly", local_time="09:00", day_of_month=31)
        self.assertEqual(thirty_first.next_after(utc("2027-01-31T09:00")), utc("2027-03-31T09:00"))
        self.assertFalse(thirty_first.matches(utc("2027-04-30T09:00")))
        self.assertEqual(thirty_first.next_after(utc("2027-03-31T09:00")), utc("2027-05-31T09:00"))
        last = rule("monthly", local_time="09:00", last_day=True)
        self.assertEqual(last.next_after(utc("2027-01-31T09:00")), utc("2027-02-28T09:00"))
        self.assertEqual(last.next_after(utc("2028-01-31T09:00")), utc("2028-02-29T09:00"))
        self.assertEqual(last.next_after(utc("2028-03-31T09:00")), utc("2028-04-30T09:00"))

    def test_annual_schedule_skips_nonleap_years_including_century_boundaries(self):
        leap = rule("annual", local_time="10:00", month=2, day_of_month=29)
        self.assertEqual(leap.next_after(utc("2028-02-29T10:00")), utc("2032-02-29T10:00"))
        self.assertEqual(leap.next_after(utc("2096-02-29T10:00")), utc("2104-02-29T10:00"))
        annual = rule("annual", local_time="10:00", month=12, day_of_month=15)
        self.assertEqual(annual.next_after(utc("2027-12-15T10:01")), utc("2028-12-15T10:00"))

    def test_termination_boundaries_and_storage_round_trip(self):
        daily = rule("daily", local_time="08:00", zone="America/Detroit", end={"until": "2027-03-14"})
        self.assertEqual(daily.deadline(), utc("2027-03-15T04:00") - timedelta(microseconds=1))
        self.assertTrue(daily.permits(daily.deadline()))
        self.assertFalse(daily.permits(utc("2027-03-15T04:00")))
        self.assertEqual(daily.next_after(utc("2027-03-13T13:00")), utc("2027-03-14T12:00"))
        self.assertIsNone(daily.next_after(utc("2027-03-14T12:00")))
        self.assertEqual(Recurrence.from_storage(daily.serialize()), daily)

        exact = rule("daily", local_time="10:00", end={"until": "2027-03-14T06:00:00-04:00"})
        self.assertEqual(exact.next_after(utc("2027-03-14T01:00")), utc("2027-03-14T10:00"))
        self.assertIsNone(exact.next_after(utc("2027-03-14T10:00")))

    def test_validation_rejects_incompatible_or_invalid_rules(self):
        invalid = [
            ("interval", {"interval_seconds": 299}),
            ("interval", {"interval_seconds": 3600, "local_time": "08:00"}),
            ("daily", {"local_time": "25:00"}),
            ("daily", {}),
            ("weekly", {"local_time": "08:00", "weekdays": ["friday", "friday"]}),
            ("weekly", {"local_time": "08:00", "weekdays": []}),
            ("monthly", {"local_time": "09:00", "last_day": True, "day_of_month": 31}),
            ("monthly", {"local_time": "09:00", "day_of_month": 32}),
            ("annual", {"local_time": "08:00", "month": 4, "day_of_month": 31}),
            ("daily", {"local_time": "08:00", "end": {"count": 0}}),
            ("daily", {"local_time": "08:00", "end": {"count": -1}}),
            ("daily", {"local_time": "08:00", "end": {"count": 6, "until": "2027-04-01"}}),
            ("daily", {"local_time": "08:00", "end": {"until": "2027-04-01T12:00"}}),
        ]
        for frequency, options in invalid:
            with self.subTest(frequency=frequency, options=options), self.assertRaises(RecurrenceError):
                rule(frequency, **options)
