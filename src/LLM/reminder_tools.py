from datetime import datetime, timezone
from functools import partial
from json import dumps
from logging import getLogger
from zoneinfo import ZoneInfo

from discord import ChannelType

from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError
from src.LLM.discord_tools import integer, text
from src.LLM.tools import MAX_REMINDER_MESSAGE, REMINDER_CHANNEL_TYPES, Tool


PAGE_SIZE = 10
MAX_OFFSET = 1_000
VALID_ORIGINS = REMINDER_CHANNEL_TYPES | {ChannelType.private}
logger = getLogger("discord.karn.reminders")


def lifecycle_properties(session, properties, *, check_budget=True):
    scope = session.discord
    if (scope is None or not scope.prompted or session.chat_completion or scope.origin.type not in VALID_ORIGINS
            or (scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id) !=
               (session.user_id, session.guild_id, session.channel_id, session.message_id)
            or (check_budget and len(session.tool_history) >= session.limits.max_tool_calls)
            or not scope.authorized(scope.cached_channel(scope.origin.id), check_private_members=False)):
        return None
    return properties


def range_bound(value, tz):
    from src.Cogs.Reminder import ReminderTimeError

    if value is None:
        return None
    try:
        bound = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if bound.tzinfo is None and len(value) == 10:
            bound = bound.replace(tzinfo=tz)
        if bound.tzinfo is not None and bound.year >= 1000:
            return bound.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ReminderTimeError("Use a local date or an ISO 8601 timestamp with an offset for the range.")


def reminder_details(row, tz, *, message_chars=0):
    from src.Cogs.Reminder import as_utc

    scheduled = as_utc(row.remind_at_utc)
    data = {"reminder_id": str(row.id), "channel_id": str(row.channel_id),
            "guild_id": str(row.guild_id) if row.guild_id else None, "timezone": tz.key,
            "scheduled_at_utc": scheduled.isoformat(), "scheduled_at_local": scheduled.astimezone(tz).isoformat()}
    for field in ("created_at_utc", "updated_at_utc"):
        stamp = as_utc(getattr(row, field))
        data[field] = stamp.isoformat() if stamp else None
    if message_chars:
        data.update(message=row.message[:message_chars], message_truncated=len(row.message) > message_chars)
    return data


def list_pending(cog, scope, destination, tz, *, after, before, query, destination_channel_id, offset):
    from src.Cogs.Reminder import ReminderOperationError, ReminderTimeError, reminder_id

    if destination_channel_id is not None and reminder_id(destination_channel_id) != scope.origin.id:
        raise ReminderOperationError("REMINDER_ACCESS_DENIED", "You can only find reminders for the current channel or thread.")
    start, end = range_bound(after, tz), range_bound(before, tz)
    if start is not None and end is not None and start >= end:
        raise ReminderTimeError("The start of the range must be earlier than the end.")
    offset = offset or 0
    rows = cog.fetch_upcoming_for_user(*destination, after=start, before=end, query=query, limit=PAGE_SIZE + 1, offset=offset)
    data = scope.page("reminders", [reminder_details(row, tz, message_chars=350) for row in rows], PAGE_SIZE)
    next_offset = offset + data["returned_count"]
    data.update(timezone=tz.key, next_offset=next_offset if data["truncated"] and next_offset <= MAX_OFFSET else None)
    return data


async def run_lifecycle(session, execution, *, can_continue, operation, reminder_id=None, **options):
    from src.Cogs.Reminder import ReminderOperationError, reminder_id as parse_id

    result = execution.result
    scope = session.discord
    identifier = None
    try:
        # Dispatch already counted this call. Recheck origin and private thread membership before reaching storage.
        if lifecycle_properties(session, {}, check_budget=False) is None:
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
    except (ReminderOperationError, DiscordReadError) as error:
        if getattr(error, "uncertain", False):
            result.side_effect = "uncertain"
        result.data = None
        result.fail(error.code, str(error))
    logger.info("Reminder operation=%s id=%s outcome=%s", operation, identifier,
                result.error["code"] if result.error else (result.data or {}).get("status", "read"))


def lifecycle_tool(name, description, schema, operation, *, write=False):
    return Tool(name, description, schema, partial(run_lifecycle, operation=operation), uses_session=True,
                available_properties=lifecycle_properties, deduplicate=write, required_cog="Reminders")


REMINDER_ID = text("Stable reminder ID returned by a reminder tool", 20, required=True)
RANGE = "Local date as YYYY-MM-DD or ISO 8601 timestamp with offset"
REMINDER_LIFECYCLE_TOOLS = (
    lifecycle_tool("list_reminders", "Find the requester's pending reminders for this Discord channel, thread, or DM. "
                   "Page or refine the search when the results are truncated.",
                   {"after": text(f"Inclusive lower bound. {RANGE}", 40),
                    "before": text(f"Exclusive upper bound. {RANGE}", 40),
                    "query": text("Literal substring of the reminder text, or null", 200),
                    "destination_channel_id": text("Use null or the current channel ID", 20),
                    "offset": integer("Use next_offset from the previous page, or null for the first page", MAX_OFFSET, 0)}, "list"),
    lifecycle_tool("get_reminder", "Inspect one of the requester's pending reminders in this conversation, including "
                   "its message, schedule, and creation time.", {"reminder_id": REMINDER_ID}, "get"),
    lifecycle_tool("update_reminder", "Edit one uniquely identified pending reminder at the triggering user's explicit request. "
                   "Use null for fields the user did not ask to change.",
                   {"reminder_id": REMINDER_ID,
                    "when": text("New local date and time or ISO timestamp. YYYY-MM-DD keeps the old local time, "
                                 "HH:MM keeps the old local date, and 'in 2 hours' is relative to now. Null keeps the schedule "
                                 "unless shift_seconds is supplied.", 200),
                    "shift_seconds": integer("Signed seconds to add to the existing schedule. Use null when supplying when.",
                                             (1 << 31) - 1, -(1 << 31)),
                    "message": text("Full replacement reminder text, or null to keep it", MAX_REMINDER_MESSAGE)}, "update", write=True),
    lifecycle_tool("delete_reminder", "Cancel one uniquely identified pending reminder at the triggering user's explicit request.",
                   {"reminder_id": REMINDER_ID}, "delete", write=True),
)
