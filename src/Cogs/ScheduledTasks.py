from asyncio import CancelledError, timeout
from contextlib import suppress
from datetime import datetime, timezone
from logging import getLogger
from re import fullmatch

from discord import AllowedMentions
from discord.ext.commands import Cog, hybrid_command
from discord.ext.tasks import loop

from src.Cogs.Reminder import DEFAULT_TZ, parse_schedule_time
from src.LLM.discord_access import DiscordInvocation, DiscordReadError, SCHEDULED_DESTINATIONS, unavailable
from src.scheduled_task_store import MAX_OBJECTIVE, ScheduledTaskError
from src.scheduled_tasks import VERIFY_SECONDS


logger = getLogger("discord.karn.scheduled")
USAGE = "Use `$schedule <when> / <objective>`, `$schedule list`, `$schedule show <id>`, or `$schedule cancel <id>`."
HELP = (USAGE + " Example `$schedule tomorrow at 9am / Research recent Immich releases and summarize the changes`. "
        "Tasks run once and post their result in this conversation. Times default to America/Detroit.")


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

    async def command_scope(self, ctx):
        scope = DiscordInvocation.from_context(self.runner.ai.discord_settings, ctx, ctx.message, prompted=True)
        if scope is None or scope.author_is_bot or scope.origin.type not in SCHEDULED_DESTINATIONS:
            raise unavailable()
        async with timeout(VERIFY_SECONDS):
            await scope.verify_origin()
        return scope

    @hybrid_command(help=HELP, brief="Create or manage a one-time scheduled agent task")
    async def schedule(self, ctx, *, args: str = "list"):
        try:
            scope = await self.command_scope(ctx)
            destination = scope.user_id, scope.guild_id, scope.origin.id
            reply = await self.task_command(scope, destination, args.strip())
        except TimeoutError:
            logger.info("Scheduled task command outcome=permission_timeout")
            reply = "The task destination could not be verified."
        except (ScheduledTaskError, DiscordReadError) as error:
            logger.info("Scheduled task command outcome=%s", error.code)
            reply = str(error)
        await ctx.send(reply, allowed_mentions=AllowedMentions.none(), suppress_embeds=True)

    async def task_command(self, scope, destination, args):
        when, delimiter, objective = args.partition(" / ")
        if delimiter:
            if not self.settings.enabled:
                raise ScheduledTaskError("disabled", "Scheduled task execution is disabled.")
            scope.require_scheduled_posting()
            return await self.create_task(destination, when.strip(), objective.strip())
        if args.casefold() == "list":
            tasks = await self.store.list_owned(destination)
            if not tasks:
                return "You have no scheduled tasks in this conversation."
            rows = [f"**#{task.id}** · {discord_timestamp(task.scheduled_at)} · {task.state.replace('_', ' ')} · "
                    f"{' '.join(task.objective.split())[:72]}" for task in tasks]
            return "**Your recent scheduled tasks**\n" + "\n".join(rows)
        operation, _, value = args.partition(" ")
        operation, value = operation.casefold(), value.strip()
        if operation not in ("show", "cancel") or not fullmatch(r"[0-9]{1,20}", value) or not 1 <= int(value) < 1 << 64:
            return USAGE
        identifier = int(value)
        if operation == "cancel":
            if await self.store.cancel(destination, identifier):
                logger.info("Scheduled task id=%s outcome=cancelled", identifier)
                return f"Scheduled task #{identifier} cancelled."
            return "There is no cancellable scheduled task with that ID in this conversation."
        task = await self.store.get_owned(destination, identifier)
        return self.show_task(task) if task else "No scheduled task with that ID is available in this conversation."

    async def create_task(self, destination, when, objective):
        if not objective or len(objective) > MAX_OBJECTIVE:
            raise ScheduledTaskError("invalid_objective", f"Supply an objective of 1 to {MAX_OBJECTIVE} characters.")
        if not when or len(when) > 200:
            raise ScheduledTaskError("invalid_schedule", "Supply a future time for this task.")
        if fullmatch(r"[0-9]{1,2}:[0-9]{2}", when):
            when = f"today {when}"
        scheduled = parse_schedule_time(when, DEFAULT_TZ)
        if scheduled is None or scheduled <= datetime.now(timezone.utc):
            raise ScheduledTaskError("invalid_schedule", "Choose a future time, such as tomorrow at 9am.")
        identifier = await self.store.create(destination, objective, scheduled, self.settings.max_pending_per_owner)
        logger.info("Scheduled task id=%s outcome=created", identifier)
        return f"Scheduled task #{identifier} will run {discord_timestamp(scheduled)}."

    @staticmethod
    def show_task(task):
        lines = [f"**Scheduled task #{task.id}** · {task.state.replace('_', ' ')}",
                 f"Scheduled for {discord_timestamp(task.scheduled_at)}",
                 task.objective]
        if task.claimed_at:
            lines.append(f"Started {discord_timestamp(task.claimed_at)}")
        if task.finished_at:
            lines.append(f"Finished {discord_timestamp(task.finished_at)}")
        if task.agent_status:
            lines.append(f"Agent status `{task.agent_status}`")
        if task.outcome:
            lines.append(f"Outcome `{task.outcome}`")
        if task.delivered_message_id:
            lines.append(f"[View result](https://discord.com/channels/{task.guild_id or '@me'}/{task.channel_id}/{task.delivered_message_id})")
        return "\n".join(lines)
