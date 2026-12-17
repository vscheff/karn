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


def command_schedule(text):
    if not text or len(text) > 300:
        raise RecurrenceError("Supply a scheduled time or recurrence of up to 300 characters.")
    when, *clauses = (piece.strip() for piece in text.split(";"))
    pattern = recurrence_pattern(when.lower())
    if pattern is None:
        if clauses or when.lower().startswith(("every ", "daily ", "weekly ", "monthly ", "annual ")):
            raise RecurrenceError("Use a recurrence such as `every 6h`, `daily at 08:00`, or `weekly friday at 15:00`.")
        return when, None

    options = {}
    for clause in clauses:
        name, _, value = clause.partition(" ")
        name, value = name.lower(), value.strip()
        if name not in OPTIONS or not value or name in options:
            raise RecurrenceError("Give `tz`, `start`, `count`, and `until` at most once each.")
        options[name] = value

    end = {}
    if (value := options.get("until")) is not None:
        if value.lower() == "none":
            end["clear_until"] = True
        else:
            end["until"] = value
    if (value := options.get("count")) is not None:
        if value.lower() == "none":
            end["clear_count"] = True
        else:
            end["count"] = int(value) if fullmatch(r"[0-9]{1,10}", value) else 0
    return options.get("start"), {**pattern, "timezone": options.get("tz"), "end": end}


def parse_task_schedule(text, now, minimum_interval, *, previous=None, anchor=None):
    when, recurrence = command_schedule(text)
    return build_task_schedule(when, recurrence, now, minimum_interval, previous=previous, anchor=anchor)


def build_task_schedule(when, recurrence, now, minimum_interval, *, previous=None, anchor=None, pending_at=None):
    if recurrence is None or recurrence.get("frequency") == "once":
        if recurrence is not None:
            build_recurrence(recurrence, recurrence_zone(None, previous, DEFAULT_TZ), previous=previous)
        if not when:
            raise RecurrenceError("Supply a future time for a one-time task.")
        if fullmatch(r"[0-9]{1,2}:[0-9]{2}", when):
            when = f"today {when}"
        try:
            scheduled = parse_schedule_time(when, DEFAULT_TZ)
        except (OverflowError, ValueError):
            scheduled = None
        if scheduled is None or scheduled <= now:
            raise RecurrenceError("Choose a future time, such as tomorrow at 9am.")
        return scheduled, None, None

    zone = recurrence_zone(recurrence, previous, DEFAULT_TZ)
    end = recurrence.get("end") or {}
    until = previous.until if previous else None
    count = previous.remaining_count if previous else None
    if end.get("until") is not None:
        if end.get("clear_until"):
            raise RecurrenceError("Either supply an end date or clear it.")
        until = end["until"]
    elif end.get("clear_until"):
        until = None
    if end.get("count") is not None:
        if end.get("clear_count"):
            raise RecurrenceError("Either supply a remaining execution count or clear it.")
        count = checked_integer(end["count"], 1, MAX_OCCURRENCES, "The execution count")
    elif end.get("clear_count"):
        count = None

    # Reminders count successful deliveries. Tasks independently limit attempts and the last eligible date.
    pattern = {**recurrence, "end": {"until": until}}
    rule = build_recurrence(pattern, zone, previous=previous, minimum_interval=minimum_interval)
    if when is not None:
        try:
            first, _ = local_anchor(when, zone, date_clock=rule.local_time)
        except (ValueError, OverflowError):
            raise RecurrenceError("Use an ISO 8601 date or date and time for the first occurrence.") from None
    elif previous and anchor and previous.same_schedule(rule):
        # An owner may have resumed the series at a later aligned slot.
        first = pending_at if pending_at and pending_at > now else next_occurrence(rule, anchor, now)
    else:
        first = rule.next_after(now)
        anchor = None
    if first is None or first <= now or not rule.permits(first):
        raise RecurrenceError("Choose a future occurrence within the recurrence's end date.")
    if not rule.matches(first):
        raise RecurrenceError("The first occurrence must match the local time and calendar rule.")
    if when is not None or anchor is None:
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
