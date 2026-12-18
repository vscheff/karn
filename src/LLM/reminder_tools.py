from functools import partial
from json import dumps
from logging import getLogger
from zoneinfo import ZoneInfo

from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError
from src.LLM.discord_tools import integer, text
from src.LLM.tools import MAX_REMINDER_MESSAGE, Tool, recurrence_schema, reminder_properties
from src.reminder_recurrence import RecurrenceError


PAGE_SIZE = 100  # Bound the database read. The Discord result budget limits the returned page.
MAX_OFFSET = 1_000
logger = getLogger("discord.karn.reminders")


def reminder_details(row, tz=None, *, message_chars=0):
    from src.Cogs.Reminder import DEFAULT_TZ, as_utc

    scheduled = as_utc(row.remind_at_utc)
    rule = row.recurrence
    tz = ZoneInfo(rule.timezone) if rule else tz or ZoneInfo(DEFAULT_TZ)
    data = {"reminder_id": str(row.id), "channel_id": str(row.channel_id),
            "guild_id": str(row.guild_id) if row.guild_id else None, "timezone": tz.key,
            "scheduled_at_utc": scheduled.isoformat(), "scheduled_at_local": scheduled.astimezone(tz).isoformat(),
            "recurrence": rule.data() if rule else None}
    for field in ("created_at_utc", "updated_at_utc"):
        stamp = as_utc(getattr(row, field))
        data[field] = stamp.isoformat() if stamp else None
    if message_chars:
        data.update(message=row.message[:message_chars], message_truncated=len(row.message) > message_chars)
    return data


def list_pending(cog, scope, destination, tz, *, offset):
    offset = offset or 0
    rows = cog.fetch_upcoming_for_user(*destination, limit=PAGE_SIZE + 1, offset=offset)
    data = scope.page("reminders", [reminder_details(row, tz, message_chars=350) for row in rows], PAGE_SIZE)
    next_offset = offset + data["returned_count"]
    data.update(timezone=tz.key, next_offset=next_offset if data["truncated"] and next_offset <= MAX_OFFSET else None)
    return data


async def run_lifecycle(session, execution, *, can_continue, operation, reminder_id=None, recurrence=None, **options):
    from src.Cogs.Reminder import ReminderOperationError, reminder_id as parse_id

    result = execution.result
    scope = session.discord
    identifier = None
    try:
        # Dispatch already counted this call. Recheck origin and private thread membership before reaching storage.
        if reminder_properties(session, {}, check_budget=False, operation=operation) is None:
            raise ReminderOperationError("REMINDER_ACCESS_DENIED", "Reminders are unavailable in this conversation.")
        await scope.verify_origin()
        cog = scope.bot.get_cog("Reminders")
        destination = (scope.user_id, scope.guild_id or 0, scope.origin.id)
        tz = ZoneInfo(cog.get_guild_tz(scope.guild))
        if reminder_id is not None:
            identifier = parse_id(reminder_id)

        if operation == "list":
            result.data = list_pending(cog, scope, destination, tz, **options)
        elif operation == "get":
            result.data = reminder_details(cog.get_pending(identifier, destination), tz, message_chars=2_000)
        elif operation == "update":
            if recurrence is not None:
                options["recurrence"] = recurrence
            row, changed = cog.update_pending(identifier, destination, tz_name=tz.key, **options)
            result.side_effect = "completed" if changed else "none"
            result.data = {**reminder_details(row, tz), "status": "updated" if changed else "unchanged"}
        else:
            cog.cancel_pending(identifier, destination)
            result.side_effect = "completed"
            result.data = {"reminder_id": str(identifier), "status": "cancelled"}

        encoded = dumps(result.data)
        if operation in ("list", "get"):
            size = len(encoded) + 220
            if size > scope.result_limit:
                raise ReminderOperationError("REMINDER_RESULT_LIMIT", "The result exceeds the remaining retrieval allowance.")
            scope.returned_bytes += size
            if operation == "get" or result.data["reminders"]:
                scope.note_channel(scope.cached_channel(scope.origin.id))
                # Deliver reminder text in this conversation without mentions or voice relaying.
                scope.used = True
                scope.restricted_history = True
        scope.result_tokens += get_token_len({"output": encoded})
    except (ReminderOperationError, DiscordReadError, RecurrenceError) as error:
        if getattr(error, "uncertain", False):
            result.side_effect = "uncertain"
        result.data = None
        result.fail(error.code, str(error))
    if operation == "list" and not result.error:
        logger.info("Reminder operation=list outcome=read offset=%s returned=%s truncated=%s",
                    options["offset"] or 0, result.data["returned_count"], result.data["truncated"])
    else:
        logger.info("Reminder operation=%s id=%s outcome=%s", operation, identifier,
                    result.error["code"] if result.error else (result.data or {}).get("status", "read"))


def lifecycle_tool(name, description, schema, operation, *, write=False, optional_arguments=()):
    return Tool(name, description, schema, partial(run_lifecycle, operation=operation), uses_session=True,
                available_properties=partial(reminder_properties, operation=operation),
                deduplicate=write, required_cog="Reminders", optional_arguments=optional_arguments)


REMINDER_ID = text("Stable reminder ID returned by a reminder tool", 20, required=True)
REMINDER_LIFECYCLE_TOOLS = (
    lifecycle_tool("list_reminders", "List the requester's pending reminders in this conversation, earliest delivery first. "
                   "Includes one-time reminders and one record per recurring series.",
                   {"offset": integer("Null for the first page. Copy next_offset to continue a truncated list.", MAX_OFFSET, 0)},
                   "list", optional_arguments=("offset",)),
    lifecycle_tool("get_reminder", "Inspect one of the requester's pending reminders in this conversation, including "
                   "its message, next delivery, recurrence and end conditions, and creation time.", {"reminder_id": REMINDER_ID}, "get"),
    lifecycle_tool("update_reminder", "Edit one uniquely identified pending reminder at the triggering user's explicit request. "
                   "Apply changes to the entire series. Use null for fields the user did not ask to change.",
                   {"reminder_id": REMINDER_ID,
                    "when": text("New local date and time or ISO timestamp. YYYY-MM-DD keeps the old local time, "
                                 "HH:MM keeps the old local date, and 'in 2 hours' is relative to now. Null keeps the schedule "
                                 "unless shift_seconds is supplied.", 200),
                    "shift_seconds": integer("Signed seconds to add to the existing schedule. Use null when supplying when.",
                                             (1 << 31) - 1, -(1 << 31)),
                    "message": text("Full replacement reminder text, or null to keep it", MAX_REMINDER_MESSAGE),
                    "recurrence": recurrence_schema(update=True)}, "update", write=True, optional_arguments=("recurrence",)),
    lifecycle_tool("delete_reminder", "Cancel one uniquely identified pending reminder or entire recurring series at the user's explicit request.",
                   {"reminder_id": REMINDER_ID}, "delete", write=True),
)
