from copy import deepcopy
from functools import partial
from json import dumps
from logging import getLogger
from zoneinfo import ZoneInfo

from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError
from src.LLM.discord_tools import boolean, integer, text
from src.LLM.tools import Tool, optional_object, recurrence_schema
from src.reminder_recurrence import DEFAULT_TZ, MAX_OCCURRENCES, RecurrenceError
from src.scheduled_task_recurrence import recurrence_description
from src.scheduled_task_store import MAX_OBJECTIVE, ScheduledTaskError, as_utc


logger = getLogger("discord.karn.scheduled")
PAGE_SIZE = 10
TASK_STATES = ("active", "pending", "running", "delivering", "paused", "completed", "delivered", "failed", "cancelled",
               "interrupted", "delivery_uncertain")
READS = ("list", "get")
CHANGES = {"create": "created", "update": "updated", "pause": "paused", "resume": "resumed", "cancel": "cancelled"}


def task_recurrence_schema(*, update=False):
    schema = recurrence_schema(update=update)
    fields = schema["properties"]
    fields["interval_seconds"].update(minimum=1, description="Fixed elapsed seconds between attempts. Use null for calendar rules.")
    fields["local_time"]["description"] = "Local calendar time as HH:MM, such as 08:00"
    end = {"count": integer("Remaining agent execution attempts, including failed attempts", MAX_OCCURRENCES),
           "until": text("Inclusive local YYYY-MM-DD or ISO timestamp with an offset", 40)}
    if update:
        schema["description"] = ("Change only specified recurrence fields. Null retains the schedule. "
                                 "Use frequency 'once' with a future when and all other rule fields null for a one-time task.")
        end.update(clear_count=boolean("True removes the execution limit. Leave count null when clearing it."),
                   clear_until=boolean("True removes the end date. Leave until null when clearing it."))
    fields["end"] = optional_object("Count and end date may coexist. Null fields keep existing limits or default to unlimited.", end)
    return schema


def management_cog(session):
    scope = session.discord
    if (session.scheduled or session.chat_completion or not scope or not scope.can_manage_tasks
            or (scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id) !=
               (session.user_id, session.guild_id, session.channel_id, session.message_id)
            or not scope.authorized(scope.cached_channel(scope.origin.id), check_private_members=False)):
        return None
    return scope.bot.get_cog("ScheduledTasks")


def task_properties(session, properties, *, operation):
    cog = management_cog(session)
    if cog is None or len(session.tool_history) >= session.limits.max_tool_calls:
        return None
    if operation in ("create", "resume") and not cog.settings.enabled:
        return None
    if "recurrence" in properties:
        properties = deepcopy(properties)
        properties["recurrence"]["properties"]["interval_seconds"]["minimum"] = cog.settings.min_interval_seconds
    return properties


def task_id_value(cog, value):
    if not cog.valid_id(value):
        raise ScheduledTaskError("invalid_id", "Use the numeric task ID returned by list_tasks or get_task.")
    return int(value)


def task_details(task, *, objective_chars=0):
    try:
        rule = task.recurrence
    except RecurrenceError:
        rule = None
    zone = ZoneInfo(rule.timezone if rule else DEFAULT_TZ)
    next_at = as_utc(task.scheduled_at) if task.state == "pending" else None
    if task.lease_expires_at and task.last_scheduled_at == task.scheduled_at:
        # The old worker has yet to release its claim and advance the schedule.
        next_at = None
    data = {"task_id": str(task.id), "version": task.version, "state": task.state, "state_reason": task.state_reason,
            "guild_id": str(task.guild_id) if task.guild_id else None, "channel_id": str(task.channel_id),
            "timezone": zone.key, "recurrence": rule.data() if rule else None,
            "schedule": recurrence_description(rule) if rule else ("Invalid recurrence" if task.recurring else "Once"),
            "next_at_utc": next_at.isoformat() if next_at else None,
            "next_at_local": next_at.astimezone(zone).isoformat() if next_at else None,
            "attempts_remaining": task.attempts_remaining}
    if objective_chars:
        data.update(objective=task.objective[:objective_chars], objective_truncated=len(task.objective) > objective_chars,
                    last_run_state=task.last_run_state, agent_status=task.agent_status, outcome=task.outcome)
        for name in ("created_at", "scheduled_at", "anchor_at", "ends_at", "last_scheduled_at", "claimed_at", "started_at", "finished_at"):
            stamp = getattr(task, name)
            if stamp:
                data[f"{name}_utc"] = as_utc(stamp).isoformat()
        if task.delivered_message_id:
            data["delivered_message_id"] = str(task.delivered_message_id)
            data["result_url"] = f"https://discord.com/channels/{task.guild_id or '@me'}/{task.channel_id}/{task.delivered_message_id}"
    return data


def task_page(scope, rows):
    data = scope.page("tasks", [task_details(row, objective_chars=350) for row in rows], PAGE_SIZE)
    data["next_before_id"] = data["tasks"][-1]["task_id"] if data["truncated"] else None
    return data


async def list_tasks(cog, scope, destination, *, query, state, before_id):
    before = task_id_value(cog, before_id) if before_id is not None else None
    rows = await cog.store.list_owned(destination, query=query, state=state, before_id=before, limit=PAGE_SIZE + 1)
    data = task_page(scope, rows)
    if not rows and query is not None and before is None:
        # A conversational label may never appear verbatim in the stored objective.
        others = await cog.store.list_owned(destination, state=state, limit=PAGE_SIZE + 1)
        if others:
            data["without_query"] = task_page(scope, others)
    return data


async def run_task_tool(session, execution, *, can_continue, operation, task_id=None, expected_version=None, **options):
    result = execution.result
    scope = session.discord
    identifier = frequency = None
    try:
        cog = management_cog(session)
        if cog is None:
            raise ScheduledTaskError("access_denied", "Task management is unavailable in this conversation.")
        if not can_continue:
            raise ScheduledTaskError("budget_exhausted", "There is no remaining budget to process the task result.")
        try:
            destination = await cog.destination(scope)
        except TimeoutError:
            raise ScheduledTaskError("access_unverified", "The task destination could not be verified.") from None
        if operation in ("create", "resume"):
            cog.require_enabled(scope)
        if task_id is not None:
            identifier = task_id_value(cog, task_id)
        if operation == "list":
            result.data = await list_tasks(cog, scope, destination, **options)
        else:
            if operation == "get":
                task = await cog.store.get_owned(destination, identifier)
            elif operation == "create":
                task = await cog.create_task(destination, **options)
            else:
                task = await cog.change_task(destination, identifier, operation, expected_version=expected_version, **options)
            if task is None:
                raise ScheduledTaskError("not_found", "No matching task is available to you in this conversation.")
            identifier = task.id
            if operation == "get":
                result.data = task_details(task, objective_chars=MAX_OBJECTIVE)
            else:
                changed = task.version != expected_version
                result.side_effect = "completed" if changed else "none"
                result.data = task_details(task)
                status = CHANGES[operation] if changed else "unchanged"
                result.data["status"] = "completed" if task.state == "completed" else status
            frequency = (result.data["recurrence"] or {}).get("frequency", "once")

        encoded = dumps(result.data)
        if operation in READS:
            size = len(encoded) + 220
            if size > scope.result_limit:
                raise ScheduledTaskError("result_limit", "Task details exceed the remaining retrieval allowance.")
            scope.returned_bytes += size
            if operation == "get" or result.data["tasks"] or "without_query" in result.data:
                scope.note_channel(scope.origin)
                scope.used = True
                scope.restricted_history = True
        scope.result_tokens += get_token_len({"output": encoded})
    except ScheduledTaskError as error:
        if error.code == "write_uncertain":
            result.side_effect = "uncertain"
        result.data = None
        result.fail(f"TASK_{error.code.upper()}", str(error))
    except RecurrenceError as error:
        result.fail("INVALID_TASK_SCHEDULE", str(error))
    except DiscordReadError as error:
        result.fail(error.code, str(error))
    if operation == "list" and not result.error:
        logger.info("Scheduled task operation=list outcome=read state=%s query_supplied=%s cursor_supplied=%s returned=%s without_query=%s",
                    options["state"], options["query"] is not None, options["before_id"] is not None,
                    result.data["returned_count"], result.data.get("without_query", {}).get("returned_count", 0))
    else:
        logger.info("Scheduled task operation=%s id=%s frequency=%s outcome=%s", operation, identifier, frequency,
                    result.error["code"] if result.error else result.data.get("status", "read"))


def task_tool(name, description, properties, operation):
    return Tool(name, description, properties, partial(run_task_tool, operation=operation), uses_session=True,
                available_properties=partial(task_properties, operation=operation), required_cog="ScheduledTasks",
                external_effect=operation not in READS, deduplicate=operation not in READS,
                optional_arguments=tuple(key for key, prop in properties.items() if "null" in prop["type"]))


TASK_ID = text("Stable ID of the requester's task in this conversation", 20, required=True)
TARGET = {"task_id": TASK_ID,
          "expected_version": {"type": "integer", "minimum": 1, "maximum": (1 << 64) - 1,
                               "description": "Current version from list_tasks, get_task, or the latest successful change"}}
TASK_TOOLS = (
    task_tool("schedule_task", "Schedule the triggering user's requested future work here. Each run independently researches "
              "or reads authorized Discord data and posts a text result. No conditional monitoring.",
              {"objective": text("Self-contained instructions for each future run. Include relevant context and requested output.",
                                 MAX_OBJECTIVE, required=True),
               "when": text("One-time local, relative or ISO time. For recurrence use null for the next slot or a matching "
                            "future ISO start date or timestamp.", 200),
               "recurrence": task_recurrence_schema()}, "create"),
    task_tool("list_tasks", "Find the requester's scheduled agent tasks in this conversation. One record per series. "
              "Page through results before narrowing an ambiguous match. On a first-page text miss, without_query "
              "shows other tasks under the same state filter. Use query=null to page through those tasks.",
              {"query": text("Literal substring of the stored objective. Use null for conversational references.", 200),
               "state": text("Null for all. Use paused to resume. Active includes only pending, running and delivering.",
                             20, choices=TASK_STATES),
               "before_id": text("Use next_before_id to continue, or null for the newest tasks.", 20)}, "list"),
    task_tool("get_task", "Inspect a task here, including its full objective, schedule, latest outcome and result link.",
              {"task_id": TASK_ID}, "get"),
    task_tool("update_task", "Edit the identified task or entire series. Null keeps unrelated fields and remaining limits. "
              "To move a calendar series, edit the calendar fields.",
              {**TARGET, "objective": text("Complete replacement objective, or null to keep it", MAX_OBJECTIVE),
               "when": text("New one-time local, relative or ISO time, or a matching ISO first occurrence for a series", 200),
               "recurrence": task_recurrence_schema(update=True)}, "update"),
    task_tool("pause_task", "Pause one active recurring task and keep its schedule and remaining attempts.", TARGET, "pause"),
    task_tool("resume_task", "Reactivate a paused series at its next aligned future occurrence without catch-up.",
              {**TARGET, "not_before": text("Optional earliest ISO date or timestamp in the schedule's timezone.", 40)}, "resume"),
    task_tool("cancel_task", "Cancel one identified task, including all future occurrences of a series.", TARGET, "cancel"),
)
