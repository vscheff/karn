from asyncio import CancelledError, timeout
from contextlib import suppress
from datetime import datetime, timezone
from logging import getLogger
from re import fullmatch

from discord import AllowedMentions
from discord.ext.commands import Cog, hybrid_command
from discord.ext.tasks import loop

from src.LLM.discord_access import DiscordInvocation, DiscordReadError, unavailable
from src.reminder_recurrence import RecurrenceError
from src.scheduled_task_recurrence import build_task_schedule, command_schedule, recurrence_description
from src.scheduled_task_store import ScheduledTaskError
from src.scheduled_tasks import VERIFY_SECONDS
from src.utils import MAX_MSG_LEN


logger = getLogger("discord.karn.scheduled")
USAGE = ("Use `$schedule <when or recurrence> / <objective>`, `$schedule monitor [once] <recurrence> / <criteria> / <objective>`, "
         "`$schedule list [before_id]`, "
         "`$schedule show <id>`, `$schedule pause <id>`, `$schedule resume <id>`, or `$schedule cancel <id>`. "
         "Edit with `$schedule edit <id> objective / <text>` or `$schedule edit <id> schedule / <when or recurrence>`. "
         "For monitors use `$schedule edit <id> criteria / <text>`, `$schedule edit <id> stop / yes|no` or `$schedule reset <id>`.")
HELP = (USAGE + "\nUse `every 6h`, `daily at 08:00`, `weekly monday,wednesday,friday at 15:00`, "
        "`monthly 15 at 09:00`, `monthly last at 18:00`, or `annual 12-15 at 09:00`. "
        "Add `; tz <area/city>`, `; start <ISO date/time>`, `; count <attempts>`, or `; until <ISO date/time>` as needed. "
        "Times default to America/Detroit. Results are posted here. Monitors only post qualifying alerts. "
        "Add `once` to stop after the first confirmed alert. Edits keep the baseline unless you use `objective reset` or `criteria reset`. "
        "You can also ask Karn to do future work or manage your tasks here. Use reminders for a simple notification.")
STATE_REASONS = {"owner_paused": "Paused by the owner.", "authorization_required": "Discord access or posting permission was lost.",
                 "delivery_uncertain": "Delivery is uncertain. Check for a posted alert before resuming.",
                 "notified": "Monitoring ended after confirmed notification.",
                 "attempts_exhausted": "The execution allowance has been used.", "end_reached": "No further occurrence fits before the end.",
                 "schedule_exhausted": "No further occurrence fits in the supported date range.",
                 "invalid_recurrence": "The saved recurrence needs to be edited.",
                 "interval_below_minimum": "The interval is shorter than the configured minimum. Edit the schedule to resume."}


def discord_timestamp(value):
    return f"<t:{int(value.replace(tzinfo=timezone.utc).timestamp())}:f>"


class ScheduledTasks(Cog):
    def __init__(self, runner):
        self.runner = runner
        self.store = runner.store
        self.settings = runner.settings

    async def cog_load(self):
        if self.settings.enabled:
            self.run_due.start()

    async def cog_unload(self):
        running = self.run_due.get_task()
        if running is not None:
            self.run_due.cancel()
            with suppress(CancelledError):
                await running

    @loop(seconds=10, reconnect=False)
    async def run_due(self):
        try:
            await self.runner.tick()
        except Exception as error:
            logger.warning("Scheduled task worker outcome=%s", type(error).__name__)

    @run_due.before_loop
    async def before_due(self):
        await self.runner.bot.wait_until_ready()

    @staticmethod
    async def destination(scope):
        if scope is None or not scope.can_manage_tasks:
            raise unavailable()
        async with timeout(VERIFY_SECONDS):
            await scope.verify_origin()
        return scope.user_id, scope.guild_id, scope.origin.id

    @hybrid_command(help=HELP, brief="Create or manage a scheduled agent task or conditional monitor")
    async def schedule(self, ctx, *, args: str = "list"):
        try:
            scope = DiscordInvocation.from_context(self.runner.ai.discord_settings, ctx, ctx.message, prompted=True)
            destination = await self.destination(scope)
            reply = await self.task_command(scope, destination, args.strip())
        except TimeoutError:
            logger.info("Scheduled task command outcome=permission_timeout")
            reply = "The task destination could not be verified."
        except RecurrenceError as error:
            reply = str(error)
        except (ScheduledTaskError, DiscordReadError) as error:
            logger.info("Scheduled task command outcome=%s", error.code)
            reply = str(error)
        await ctx.send(reply, allowed_mentions=AllowedMentions.none(), suppress_embeds=True)

    async def task_command(self, scope, destination, args):
        head, delimiter, payload = args.partition(" / ")
        parts = head.lower().split()
        if parts and parts[0] == "edit":
            reset = len(parts) == 4 and parts[3] == "reset" and parts[2] in ("objective", "criteria")
            if not delimiter or (len(parts) != 3 and not reset) or parts[2] not in ("objective", "schedule", "criteria", "stop"):
                return USAGE
            return await self.edit_task(destination, parts[1], parts[2], payload.strip(), reset=reset)
        if delimiter:
            self.require_enabled(scope)
            criteria, stop = None, False
            if parts[:1] == ["monitor"]:
                stop = parts[1:2] == ["once"]
                head = " ".join(head.split()[2 if stop else 1:])
                criteria, separator, payload = payload.partition(" / ")
                if not separator:
                    return USAGE
                criteria = criteria.strip()
            when, recurrence = command_schedule(head.strip())
            task = await self.create_task(destination, when, payload.strip(), recurrence, notification_criteria=criteria,
                                          stop_after_notification=stop)
            if task.recurring:
                rule = task.recurrence
                label = "Monitor" if task.monitoring else "Recurring scheduled task"
                ending = " Stops after the first confirmed notification." if task.stop_after_notification else ""
                return (f"{label} #{task.id} starts {discord_timestamp(task.scheduled_at)} · "
                        f"{recurrence_description(rule)} ({rule.timezone}).{ending}")
            return f"Scheduled task #{task.id} will run {discord_timestamp(task.scheduled_at)}."
        if parts[:1] == ["list"]:
            if len(parts) > 2 or (len(parts) == 2 and not self.valid_id(parts[1])):
                return USAGE
            tasks = await self.store.list_owned(destination, before_id=int(parts[1]) if len(parts) == 2 else None)
            if not tasks:
                return "You have no scheduled tasks in this conversation."
            rows = []
            for task in tasks:
                kind = " · monitor" if task.monitoring else " · recurring" if task.recurring else ""
                when = " · " + discord_timestamp(task.scheduled_at) if task.state == "pending" else ""
                rows.append(f"**#{task.id}** · {task.state.replace('_', ' ')}{kind}{when} · {' '.join(task.objective.split())[:72]}")
            return "**Your recent scheduled tasks**\n" + "\n".join(rows)
        operation, _, value = args.partition(" ")
        operation, value = operation.casefold(), value.strip()
        if operation not in ("show", "cancel", "pause", "resume", "reset") or not self.valid_id(value):
            return USAGE
        identifier = int(value)
        if operation == "reset":
            return await self.edit_task(destination, value, "update", None, reset=True)
        if operation == "cancel":
            if await self.store.cancel(destination, identifier):
                return f"Scheduled task #{identifier} cancelled."
            return "There is no cancellable scheduled task with that ID in this conversation."
        if operation in ("pause", "resume"):
            if operation == "resume":
                self.require_enabled(scope)
            task = await self.change_task(destination, identifier, operation)
            if task and task.state == "completed":
                return f"Scheduled task #{identifier} has no remaining eligible occurrences."
            if task:
                return f"Scheduled task #{identifier} {operation}d."
            return f"There is no scheduled task with that ID that you can {operation} in this conversation."
        task = await self.store.get_owned(destination, identifier)
        return self.show_task(task) if task else "No scheduled task with that ID is available in this conversation."

    @staticmethod
    def valid_id(value):
        return fullmatch(r"[0-9]{1,20}", value) and 1 <= int(value) < 1 << 64

    def require_enabled(self, scope):
        if not self.settings.enabled:
            raise ScheduledTaskError("disabled", "Scheduled task execution is disabled.")
        scope.require_scheduled_posting()

    async def edit_task(self, destination, value, field, replacement, *, reset=False):
        if not self.valid_id(value):
            return USAGE
        identifier = int(value)
        changes = {"reset_observation": reset}
        if field == "criteria":
            field, changes["notification_criteria"] = "update", replacement
        elif field == "stop":
            if replacement.casefold() not in ("yes", "no"):
                return USAGE
            field, changes["stop_after_notification"] = "update", replacement.casefold() == "yes"
        task = await self.change_task(destination, identifier, field, value=replacement, **changes)
        if task is None:
            return "There is no editable scheduled task with that ID in this conversation."
        ending = " Baseline reset." if reset else ""
        return f"Scheduled task #{identifier} updated · {task.state}.{ending}"

    async def change_task(self, destination, identifier, operation, **changes):
        return await self.store.change_owned(destination, identifier, operation, minimum_interval=self.settings.min_interval_seconds,
                                             owner_limit=self.settings.max_pending_per_owner, **changes)

    async def create_task(self, destination, when, objective, recurrence, *, notification_criteria=None,
                          stop_after_notification=None):
        scheduled, anchor, rule = build_task_schedule(when, recurrence, datetime.now(timezone.utc), self.settings.min_interval_seconds)
        task = await self.store.create_owned(destination, objective, scheduled, self.settings.max_pending_per_owner,
                                             anchor_at=anchor, rule=rule, notification_criteria=notification_criteria,
                                             stop_after_notification=stop_after_notification)
        logger.info("Scheduled task id=%s outcome=created frequency=%s monitor=%s",
                    task.id, rule.frequency if rule else "once", task.monitoring)
        return task

    @staticmethod
    def show_task(task):
        destination = f"<#{task.channel_id}>" if task.guild_id else "Direct message"
        lines = [f"**Scheduled task #{task.id}** · {task.state.replace('_', ' ')}", f"Destination {destination}"]
        try:
            rule = task.recurrence
        except RecurrenceError:
            rule = None
            lines.append("The saved recurrence needs to be edited.")
        if rule:
            lines.append(f"{recurrence_description(rule)} ({rule.timezone})")
            lines.append(f"Remaining executions {rule.remaining_count if rule.remaining_count is not None else 'unlimited'}")
            if rule.until:
                end = rule.until if len(rule.until) == 10 else discord_timestamp(rule.deadline())
                lines.append(f"Ends {end}")
        if task.state == "pending":
            lines.append(f"Next occurrence {discord_timestamp(task.scheduled_at)}")
        elif not task.recurring:
            lines.append(f"Scheduled for {discord_timestamp(task.scheduled_at)}")
        if task.recurring and task.last_scheduled_at:
            lines.append(f"Latest claimed occurrence {discord_timestamp(task.last_scheduled_at)}")
        started = task.started_at or (task.claimed_at if not task.recurring else None)
        if started:
            lines.append(f"Latest agent start {discord_timestamp(started)}")
        if task.finished_at:
            label = "Latest check" if task.monitoring else "Finished"
            lines.append(f"{label} {discord_timestamp(task.finished_at)}")
        if task.outcome:
            run_state = f"{task.last_run_state.replace('_', ' ')} · " if task.last_run_state else ""
            agent_status = f" · agent {task.agent_status.replace('_', ' ')}" if task.agent_status else ""
            lines.append(f"Latest outcome {run_state}`{task.outcome}`{agent_status}")
        if task.state_reason in STATE_REASONS:
            lines.append(STATE_REASONS[task.state_reason])
        if task.delivered_message_id:
            lines.append(f"[View result](https://discord.com/channels/{task.guild_id or '@me'}/{task.channel_id}/{task.delivered_message_id})")
        if task.monitoring:
            lines.append("Monitor · " + ("stop after notification" if task.stop_after_notification else "keep checking"))
            lines.append("Baseline " + (discord_timestamp(task.observed_at) if task.observed_at else "not established"))
            lines.append("Last notification " + (discord_timestamp(task.notified_at) if task.notified_at else "none"))
            criteria = task.notification_criteria
            lines.append("**Notify when**\n" + (criteria if len(criteria) <= 600 else criteria[:599] + "…"))
        details = "\n".join(lines) + "\n\n**Objective**\n"
        room = MAX_MSG_LEN - len(details)
        return details + (task.objective if len(task.objective) <= room else task.objective[:room - 1] + "…")
