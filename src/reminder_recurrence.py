from calendar import monthrange
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from json import dumps, loads
from re import fullmatch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateparser import parse


DEFAULT_TZ = "America/Detroit"
MIN_INTERVAL_SECONDS = 300
MAX_INTERVAL_SECONDS = (1 << 31) - 1
MAX_OCCURRENCES = (1 << 31) - 1
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
PATTERN_FIELDS = {
    "interval": {"interval_seconds"},
    "daily": {"local_time"},
    "weekly": {"local_time", "weekdays"},
    "monthly": {"local_time", "day_of_month", "last_day"},
    "annual": {"local_time", "month", "day_of_month"},
}


class RecurrenceError(ValueError):
    code = "INVALID_REMINDER_RECURRENCE"


def parse_schedule_time(when_text, tz_name):
    tz = ZoneInfo(tz_name)
    parsed = parse(when_text, settings={"RELATIVE_BASE": datetime.now(tz), "PREFER_DATES_FROM": "future",
                                       "RETURN_AS_TIMEZONE_AWARE": True, "TIMEZONE": tz_name})
    return parsed.astimezone(timezone.utc) if parsed is not None else None


def resolve_local(wall_time, zone):
    # The first fold also maps a nonexistent time forward by the size of the gap.
    return wall_time.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)


def recurrence_zone(options, previous, default):
    name = (options or {}).get("timezone") or (previous.timezone if previous else default)
    try:
        if isinstance(name, str) and 1 <= len(name) <= 64:
            return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        pass
    raise RecurrenceError("Choose a valid IANA timezone, such as America/Detroit.")


def local_clock(value):
    parts = fullmatch(r"([0-9]{1,2})(:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?)", value) if isinstance(value, str) else None
    if parts is None:
        raise RecurrenceError("Use a local time in HH:MM format.")
    try:
        return time.fromisoformat(parts[1].zfill(2) + parts[2]).isoformat()
    except ValueError:
        raise RecurrenceError("Use a valid local time.") from None


def local_anchor(stamp, zone, *, date_clock=None):
    specified = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if specified.tzinfo is not None:
        return specified.astimezone(timezone.utc), specified.astimezone(zone).time().isoformat()
    if len(stamp) == 10 and date_clock is not None:
        specified = datetime.combine(specified.date(), time.fromisoformat(local_clock(date_clock)))
    return resolve_local(specified, zone), specified.time().isoformat()


def checked_integer(value, low, high, description):
    if type(value) is not int or not low <= value <= high:
        raise RecurrenceError(f"{description} must be between {low} and {high}.")
    return value


def ending(options, previous):
    end = options.get("end")
    if end is None:
        return (previous.until, previous.remaining_count) if previous else (None, None)
    if not isinstance(end, dict) or end.keys() - {"until", "count"}:
        raise RecurrenceError("Choose an end date or a count of successful deliveries.")
    until, count = end.get("until"), end.get("count")
    if until is not None and count is not None:
        raise RecurrenceError("Choose either an end date or a delivery count.")
    if count is not None:
        checked_integer(count, 1, MAX_OCCURRENCES, "The delivery count")
    if until is not None:
        try:
            if not isinstance(until, str):
                raise ValueError
            if fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", until):
                until = date.fromisoformat(until).isoformat()
            else:
                stamp = datetime.fromisoformat(until.replace("Z", "+00:00"))
                if stamp.utcoffset() is None:
                    raise ValueError
                until = stamp.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            raise RecurrenceError("Use a local date or an ISO 8601 timestamp with an offset for the end.") from None
    return until, count


@dataclass(frozen=True)
class Recurrence:
    frequency: str
    timezone: str
    local_time: str | None = None
    interval_seconds: int | None = None
    weekdays: tuple[str, ...] = ()
    day_of_month: int | None = None
    last_day: bool = False
    month: int | None = None
    until: str | None = None
    remaining_count: int | None = None

    def data(self):
        return {name: list(value) if name == "weekdays" else value for name, value in asdict(self).items()
                if value is not None and value is not False and value != ()}

    def serialize(self):
        return dumps(self.data(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_storage(cls, value, *, minimum_interval=MIN_INTERVAL_SECONDS):
        try:
            fields = loads(value)
            if not isinstance(fields, dict):
                raise ValueError
            fields["end"] = {"until": fields.pop("until", None), "count": fields.pop("remaining_count", None)}
            return build_recurrence(fields, recurrence_zone(fields, None, "UTC"), minimum_interval=minimum_interval)
        except (TypeError, ValueError):
            raise RecurrenceError("The saved recurrence is invalid.") from None

    def same_schedule(self, other):
        return (self.frequency == other.frequency
                and (self.frequency == "interval" or self.timezone == other.timezone)
                and all(getattr(self, key) == getattr(other, key) for key in PATTERN_FIELDS[self.frequency]))

    def deadline(self):
        if self.until is None:
            return None
        if len(self.until) == 10:
            next_date = date.fromisoformat(self.until) + timedelta(days=1)
            return resolve_local(datetime.combine(next_date, time.min), ZoneInfo(self.timezone)) - timedelta(microseconds=1)
        return datetime.fromisoformat(self.until)

    def permits(self, stamp):
        deadline = self.deadline()
        return self.remaining_count != 0 and (deadline is None or stamp <= deadline)

    def calendar_dates(self, start, *, direction=1):
        if self.frequency in ("daily", "weekly"):
            for offset in range(0, 9 * direction, direction):
                day = start + timedelta(days=offset)
                if self.frequency == "daily" or WEEKDAYS[day.weekday()] in self.weekdays:
                    yield day
        elif self.frequency == "monthly":
            for offset in range(0, 4 * direction, direction):
                year, month_index = divmod(start.year * 12 + start.month - 1 + offset, 12)
                month = month_index + 1
                last = monthrange(year, month)[1]
                day = last if self.last_day else self.day_of_month
                if day <= last:
                    yield date(year, month, day)
        else:
            # A century that is not a leap year can make the wait to February 29 eight years.
            for year in range(start.year, start.year + 10 * direction, direction):
                if not date.min.year <= year <= date.max.year:
                    break
                if self.day_of_month <= monthrange(year, self.month)[1]:
                    yield date(year, self.month, self.day_of_month)

    def matches(self, stamp):
        if self.frequency == "interval":
            return True
        zone = ZoneInfo(self.timezone)
        day = stamp.astimezone(zone).date()
        clock = time.fromisoformat(self.local_time)
        for candidate in self.calendar_dates(day - timedelta(days=1)):
            if candidate > day:
                break
            if resolve_local(datetime.combine(candidate, clock), zone) == stamp:
                return True
        return False

    def next_after(self, cutoff, *, scheduled=None):
        deadline = self.deadline()
        if self.remaining_count == 0 or (deadline is not None and cutoff >= deadline):
            return None
        try:
            if self.frequency == "interval":
                interval = timedelta(seconds=self.interval_seconds)
                next_at = cutoff + interval if scheduled is None else scheduled + interval * max(1, (cutoff - scheduled) // interval + 1)
                return next_at if deadline is None or next_at <= deadline else None

            zone = ZoneInfo(self.timezone)
            start = cutoff.astimezone(zone).date() - timedelta(days=1)
            clock = time.fromisoformat(self.local_time)
            for day in self.calendar_dates(start):
                next_at = resolve_local(datetime.combine(day, clock), zone)
                if next_at > cutoff:
                    return next_at if deadline is None or next_at <= deadline else None
        except (OverflowError, ValueError):
            return None
        return None


    def latest_at_or_before(self, cutoff, *, scheduled):
        deadline = self.deadline()
        if deadline is not None:
            cutoff = min(cutoff, deadline)
        if self.remaining_count == 0 or cutoff < scheduled:
            return None
        if self.frequency == "interval":
            interval = timedelta(seconds=self.interval_seconds)
            return scheduled + interval * ((cutoff - scheduled) // interval)

        zone = ZoneInfo(self.timezone)
        clock = time.fromisoformat(self.local_time)
        try:
            start = cutoff.astimezone(zone).date()
            # A clock change can repeat part of the following local date.
            if start < date.max:
                start += timedelta(days=1)
            for day in self.calendar_dates(start, direction=-1):
                occurrence = resolve_local(datetime.combine(day, clock), zone)
                if occurrence <= cutoff:
                    return occurrence if occurrence >= scheduled else None
        except (OverflowError, ValueError):
            return None
        return None


def build_recurrence(options, zone, *, previous=None, anchor=None, clock=None, minimum_interval=MIN_INTERVAL_SECONDS):
    if options is None and previous is None:
        return None
    options = options or {}
    frequency = options.get("frequency") or (previous.frequency if previous else None)
    extra = {key for key, value in options.items() if value is not None} - {"frequency"}
    if frequency == "once":
        if extra or previous is None:
            raise RecurrenceError("Use 'once' by itself to stop an existing series from repeating.")
        return None
    if not isinstance(frequency, str) or frequency not in PATTERN_FIELDS:
        raise RecurrenceError("Choose an interval, daily, weekly, monthly, or annual recurrence.")
    unused = extra - PATTERN_FIELDS[frequency] - {"timezone", "end"}
    if unused:
        raise RecurrenceError(f"Set {', '.join(sorted(unused))} to null for {frequency} reminders.")

    until, count = ending(options, previous)
    parameters = {"until": until, "remaining_count": count}
    if frequency == "interval":
        seconds = options.get("interval_seconds")
        if seconds is None and previous and previous.frequency == frequency:
            seconds = previous.interval_seconds
        parameters["interval_seconds"] = checked_integer(seconds, minimum_interval, MAX_INTERVAL_SECONDS, "The interval in seconds")
    else:
        clock = options.get("local_time") or clock or (previous.local_time if previous else None)
        if clock is None and anchor is not None:
            clock = anchor.astimezone(zone).time().isoformat()
        parameters["local_time"] = local_clock(clock)
        if frequency == "weekly":
            days = options.get("weekdays")
            if days is None and previous and previous.frequency == frequency:
                days = previous.weekdays
            if (not isinstance(days, (list, tuple)) or not days or any(day not in WEEKDAYS for day in days)
                    or len(set(days)) != len(days)):
                raise RecurrenceError("Choose one or more distinct weekdays for a weekly reminder.")
            parameters["weekdays"] = tuple(day for day in WEEKDAYS if day in days)
        elif frequency in ("monthly", "annual"):
            day, last_day = options.get("day_of_month"), options.get("last_day")
            if day is not None and last_day:
                raise RecurrenceError("Choose either a day of the month or the last day.")
            if last_day is None and day is None and frequency == "monthly" and previous:
                last_day = previous.last_day
            if last_day:
                parameters["last_day"] = True
            else:
                if day is None and previous:
                    day = previous.day_of_month
                limit = 31
                if frequency == "annual":
                    month = options.get("month")
                    if month is None and previous and previous.frequency == frequency:
                        month = previous.month
                    parameters["month"] = checked_integer(month, 1, 12, "The month")
                    limit = monthrange(2000, month)[1]
                parameters["day_of_month"] = checked_integer(day, 1, limit, "The day of the month")
    rule = Recurrence(frequency, zone.key, **parameters)
    try:
        rule.deadline()
    except (ValueError, OverflowError):
        raise RecurrenceError("The recurrence ends outside the supported date range.") from None
    return rule


def command_recurrence(value, *, allow_seconds=False):
    units = "smhd" if allow_seconds else "mhd"
    interval = fullmatch(rf"every ([0-9]{{1,10}})\s*([{units}])", value)
    if interval:
        amount, unit = interval.groups()
        return {"frequency": "interval", "interval_seconds": int(amount) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]}
    daily = fullmatch(r"daily at (\S+)", value)
    if daily:
        return {"frequency": "daily", "local_time": daily[1]}
    return None
