from dataclasses import replace
from re import fullmatch

from src.reminder_recurrence import DEFAULT_TZ, MAX_INTERVAL_SECONDS, MAX_OCCURRENCES, RecurrenceError, build_recurrence, checked_integer, \
                                    command_recurrence, local_anchor, parse_schedule_time, recurrence_zone


MIN_TASK_INTERVAL_SECONDS = 300
OPTIONS = {"tz", "start", "count", "until"}


def recurrence_pattern(value):
    pattern = command_recurrence(value, allow_seconds=True)
    if pattern is not None:
        return pattern
    if weekly := fullmatch(r"weekly ([a-z,\s]+) at (\S+)", value):
        weekdays, clock = weekly.groups()
        return {"frequency": "weekly", "weekdays": [day.strip() for day in weekdays.split(",")], "local_time": clock}
    if monthly := fullmatch(r"monthly (last|[0-9]{1,2}) at (\S+)", value):
        day, clock = monthly.groups()
        fields = {"last_day": True} if day == "last" else {"day_of_month": int(day)}
        return {"frequency": "monthly", "local_time": clock, **fields}
    if annual := fullmatch(r"annual ([0-9]{1,2})-([0-9]{1,2}) at (\S+)", value):
        month, day, clock = annual.groups()
        return {"frequency": "annual", "local_time": clock, "month": int(month), "day_of_month": int(day)}
    return None


def next_occurrence(rule, anchor, now):
    if anchor > now:
        return anchor if rule.permits(anchor) else None
    return rule.next_after(now, scheduled=anchor)


def validate_interval(rule, minimum_interval):
    if rule.frequency == "interval":
        checked_integer(rule.interval_seconds, minimum_interval, MAX_INTERVAL_SECONDS, "The interval in seconds")


def parse_task_schedule(text, now, minimum_interval, *, previous=None, anchor=None):
    if not text or len(text) > 300:
        raise RecurrenceError("Supply a scheduled time or recurrence of up to 300 characters.")
    when, *clauses = (piece.strip() for piece in text.split(";"))
    pattern = recurrence_pattern(when.lower())
    if pattern is None:
        if clauses or when.lower().startswith(("every ", "daily ", "weekly ", "monthly ", "annual ")):
            raise RecurrenceError("Use a recurrence such as `every 6h`, `daily at 08:00`, or `weekly friday at 15:00`.")
        if fullmatch(r"[0-9]{1,2}:[0-9]{2}", when):
            when = f"today {when}"
        scheduled = parse_schedule_time(when, DEFAULT_TZ)
        if scheduled is None or scheduled <= now:
            raise RecurrenceError("Choose a future time, such as tomorrow at 9am.")
        return scheduled, None, None

    options = {}
    for clause in clauses:
        name, _, value = clause.partition(" ")
        name, value = name.lower(), value.strip()
        if name not in OPTIONS or not value or name in options:
            raise RecurrenceError("Give `tz`, `start`, `count`, and `until` at most once each.")
        options[name] = value

    zone = recurrence_zone({"timezone": options.get("tz")}, previous, DEFAULT_TZ)
    until = options.get("until", previous.until if previous else None)
    pattern["end"] = {"until": None if until and until.lower() == "none" else until}
    count = previous.remaining_count if previous else None
    if (value := options.get("count")) is not None:
        count = None if value.lower() == "none" else checked_integer(
            int(value) if fullmatch(r"[0-9]{1,10}", value) else None, 1, MAX_OCCURRENCES, "The execution count")
    rule = build_recurrence(pattern, zone, minimum_interval=minimum_interval)
    if "start" in options:
        try:
            first, _ = local_anchor(options["start"], zone, date_clock=rule.local_time)
        except (ValueError, OverflowError):
            raise RecurrenceError("Use an ISO 8601 date or date and time for `start`.") from None
    elif previous and anchor and previous.same_schedule(rule):
        first = next_occurrence(rule, anchor, now)
    else:
        first = rule.next_after(now)
        anchor = None
    if first is None or first <= now or not rule.permits(first):
        raise RecurrenceError("Choose a future occurrence within the recurrence's end date.")
    if not rule.matches(first):
        raise RecurrenceError("The first occurrence must match the local time and calendar rule.")
    if "start" in options or anchor is None:
        anchor = first
    return first, anchor, replace(rule, remaining_count=count)


def recurrence_description(rule):
    if rule.frequency == "interval":
        for unit, seconds in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
            if rule.interval_seconds % seconds == 0:
                return f"Every {rule.interval_seconds // seconds}{unit} (elapsed time)"
    clock = rule.local_time.removesuffix(":00") if len(rule.local_time) == 8 else rule.local_time
    if rule.frequency == "daily":
        return f"Daily at {clock}"
    if rule.frequency == "weekly":
        return f"Weekly on {', '.join(day.title() for day in rule.weekdays)} at {clock}"
    if rule.frequency == "monthly":
        day = "the last day" if rule.last_day else f"day {rule.day_of_month}"
        return f"Monthly on {day} at {clock}"
    return f"Annually on {rule.month:02d}-{rule.day_of_month:02d} at {clock}"
