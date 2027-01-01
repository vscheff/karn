from asyncio import CancelledError, timeout
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import timezone
from functools import partial
from logging import INFO, WARNING, getLogger
from math import ceil
from os import getenv
from time import monotonic

from discord import AllowedMentions, HTTPException

from src.LLM.context import MODEL, build_scheduled_context
from src.LLM.discord_access import DiscordInvocation, DiscordReadError
from src.LLM.discord_tools import DISCORD_TOOLS
from src.LLM.native_tools import NativeInvocation, env_enabled
from src.LLM.response_text import clean_reply_citations
from src.LLM.scheduled_task_tools import MONITOR_RESULT
from src.LLM.self_tools import SELF_TOOLS, SelfDiscovery
from src.LLM.session import AgentLimits, AgentSession, ScheduledInvocation
from src.LLM.tools import TOOLS
from src.reminder_recurrence import MAX_INTERVAL_SECONDS
from src.scheduled_task_recurrence import MIN_TASK_INTERVAL_SECONDS
from src.scheduled_task_store import MAX_OBSERVATION_SOURCES, MonitorResult, ScheduledTaskError
from src.utils import MAX_MSG_LEN


logger = getLogger("discord.karn.scheduled")
VERIFY_SECONDS = 20
SEND_SECONDS = 12
SETTLE_SECONDS = 8

SCHEDULED_TOOL_NAMES = frozenset((
    "readme", "configure_response", "list_commands", "get_command_help", "get_capabilities", "get_version",
    "get_server_info", "list_channels", "get_channel_info", "list_members", "get_member_info", "list_roles",
    "list_voice_channels", "list_events", "list_emojis", "get_message_history", "get_message", "get_pinned_messages",
    "search_messages",
))
SCHEDULED_TOOLS = tuple(tool for tool in (*TOOLS, *DISCORD_TOOLS, *SELF_TOOLS) if tool.name in SCHEDULED_TOOL_NAMES)


@dataclass(frozen=True)
class ScheduledTaskSettings:
    enabled: bool = False
    max_pending_per_owner: int = 5
    max_runs_per_hour: int = 12
    limits: AgentLimits = field(default_factory=AgentLimits)
    min_interval_seconds: int = MIN_TASK_INTERVAL_SECONDS

    def __post_init__(self):
        if self.max_pending_per_owner < 1 or self.max_runs_per_hour < 1:
            raise ValueError("Scheduled task quotas must be positive")
        if not 1 <= self.min_interval_seconds <= MAX_INTERVAL_SECONDS:
            raise ValueError("Scheduled task minimum interval is outside the supported range")

    @classmethod
    def from_env(cls):
        defaults = cls()
        name = "SCHEDULED_TASKS_ENABLED"
        limits = replace(defaults.limits,
                         max_requests=int(getenv("SCHEDULED_TASKS_MAX_REQUESTS") or defaults.limits.max_requests),
                         max_tool_calls=int(getenv("SCHEDULED_TASKS_MAX_TOOL_CALLS") or defaults.limits.max_tool_calls),
                         max_seconds=float(getenv("SCHEDULED_TASKS_MAX_SECONDS") or defaults.limits.max_seconds))
        return cls(enabled=bool(getenv(name)) and env_enabled(name),
                   max_pending_per_owner=int(getenv("SCHEDULED_TASKS_MAX_PENDING_PER_OWNER") or defaults.max_pending_per_owner),
                   max_runs_per_hour=int(getenv("SCHEDULED_TASKS_MAX_RUNS_PER_HOUR") or defaults.max_runs_per_hour),
                   min_interval_seconds=int(getenv("SCHEDULED_TASKS_MIN_INTERVAL_SECONDS") or defaults.min_interval_seconds),
                   limits=limits)

    @property
    def lease_seconds(self):
        return ceil(self.limits.max_seconds) + 2 * VERIFY_SECONDS + SEND_SECONDS + 3 * SETTLE_SECONDS


class ScheduledDestination:
    @staticmethod
    def typing():
        return nullcontext()

    @staticmethod
    async def send(*args, **kwargs):
        raise DiscordReadError("TASK_INLINE_DELIVERY_UNAVAILABLE", "Scheduled tools return results to the agent.")


def result_text(task, reply, *, searched=False):
    reply = clean_reply_citations(reply, searched=searched).strip()
    if not reply:
        raise ScheduledTaskError("blank_response", "The scheduled response contains no text to post.")
    result = f"**Scheduled task #{task.id}**\n{reply}"
    if len(result) <= MAX_MSG_LEN:
        return result
    suffix = "\n\n[Output truncated]"
    return result[:MAX_MSG_LEN - len(suffix)].rstrip() + suffix


class ScheduledTaskRunner:
    def __init__(self, bot, store, ai, settings):
        self.bot = bot
        self.store = store
        self.ai = ai
        self.settings = settings

    async def tick(self):
        if not self.settings.enabled or not self.bot.is_ready():
            return
        try:
            task = await self.store.claim_due(self.settings.lease_seconds, self.settings.max_runs_per_hour,
                                              minimum_interval=self.settings.min_interval_seconds)
        except ScheduledTaskError as error:
            logger.warning("Scheduled task claim outcome=%s", error.code)
            return
        if task is not None:
            await self.execute(task)

    def session(self, task, scope):
        zone = task.recurrence.timezone if task.recurring else None
        monitoring = task.monitor_details(include_observation=True) if task.monitoring else None
        task_origin = ScheduledInvocation(task.id, task.objective, task.scheduled_at.replace(tzinfo=timezone.utc),
                                          scope.trigger_time, schedule_timezone=zone, monitoring=monitoring)
        destination = ScheduledDestination()
        native_settings = replace(self.ai.native_settings, image_search=False, image_generation=False, code_interpreter=False)
        native = NativeInvocation(native_settings, destination.send)
        session = AgentSession(task.owner_id, task.guild_id, task.channel_id, None, MODEL,
                               reasoning_effort=self.ai.reasoning_effort, verbosity=self.ai.verbosity,
                               tools=(*SCHEDULED_TOOLS, MONITOR_RESULT) if task.monitoring else SCHEDULED_TOOLS,
                               limits=self.settings.limits, native=native, discord=scope,
                               self_discovery=SelfDiscovery(self.ai.build_metadata, self.ai.read_channel_settings),
                               invocation_id=task.claim_token.hex(), scheduled=task_origin)
        return session, destination

    async def execute(self, task):
        invocation_id = task.claim_token.hex()
        started = monotonic()
        session, expected, message_id = None, "running", None
        logger.info("Scheduled task id=%s invocation=%s origin=scheduled claim=acquired monitor=%s baseline=%s",
                    task.id, invocation_id, task.monitoring, task.observation is not None)
        try:
            async with timeout(VERIFY_SECONDS):
                scope = await DiscordInvocation.from_scheduled_task(
                    self.ai.discord_settings, self.bot, owner_id=task.owner_id, guild_id=task.guild_id,
                    channel_id=task.channel_id, started_at=task.claimed_at.replace(tzinfo=timezone.utc),
                    sources=task.source_channels)
                run_start = await self.store.start_attempt(task)
                if run_start is None:
                    logger.info("Scheduled task id=%s invocation=%s outcome=attempt_not_started", task.id, invocation_id)
                    return
            if task.recurring:
                scope.trigger_time = run_start.replace(tzinfo=timezone.utc)
                logger.info("Scheduled task id=%s invocation=%s frequency=%s occurrence=%s started=%s",
                            task.id, invocation_id, task.recurrence.frequency, task.scheduled_at, run_start)
            session, destination = self.session(task, scope)
            await self.ai.agent.run(session, destination, partial(build_scheduled_context, session))
            if session.status != "completed" or (not task.monitoring and not session.reply.strip()):
                if task.recurring and session.status == "discord_access_unverified":
                    async with timeout(VERIFY_SECONDS):
                        await scope.refresh_scheduled_destination(task.channel_id)
                await self.finish(task, "failed", session.detail or session.status, expected=expected, agent_status=session.status)
                return

            reply = session.reply
            monitoring = {}
            if task.monitoring:
                result = session.monitor_result
                if not isinstance(result, MonitorResult):
                    raise ScheduledTaskError("missing_monitor_result", "A monitoring result is required.")
                if result.observation is not None and len(scope.sources) > MAX_OBSERVATION_SOURCES:
                    raise ScheduledTaskError("source_limit", "Too many source channels for this observation.")
                reply = result.notification
                monitoring = {"monitor_result": result, "sources": scope.sources}
                logger.info("Scheduled task id=%s invocation=%s monitoring=%s notification_requested=%s",
                            task.id, invocation_id, result.outcome, reply is not None)
            async with timeout(VERIFY_SECONDS):
                await scope.refresh_scheduled_destination(task.channel_id)
            if task.monitoring and reply is None:
                outcome = "observation_updated" if result.outcome == "silent" else "unverified"
                await self.finish(task, result.outcome, outcome, expected=expected, agent_status=session.status, **monitoring)
                return
            content = result_text(task, reply, searched=session.native.used_web_search)
            if not await self.store.begin_delivery(task):
                logger.info("Scheduled task id=%s invocation=%s outcome=claim_changed_before_delivery", task.id, invocation_id)
                return
            expected = "delivering"
            async with timeout(SEND_SECONDS):
                message = await scope.origin.send(content, allowed_mentions=AllowedMentions.none(), suppress_embeds=True)
                message_id = message.id
            outcome = "notified" if task.monitoring else "posted"
            pause = False
            if task.monitoring:
                # Access can change while the send is in flight. Record the receipt but withhold the observation.
                try:
                    async with timeout(SETTLE_SECONDS):
                        await scope.refresh_scheduled_destination(task.channel_id)
                except (DiscordReadError, TimeoutError):
                    outcome, pause = "notified_access_unverified", True
            await self.finish(task, "delivered", outcome, expected=expected, agent_status=session.status,
                              message_id=message_id, pause=pause, **monitoring)
        except CancelledError:
            state = "delivery_uncertain" if expected == "delivering" else "interrupted"
            await self.finish(task, state, "shutdown", expected=expected, agent_status=session.status if session else None,
                              message_id=message_id)
            raise
        except (DiscordReadError, ScheduledTaskError, HTTPException, TimeoutError, OSError) as error:
            confirmed_rejection = isinstance(error, HTTPException) and error.status in (400, 401, 403, 404)
            state = "delivery_uncertain" if expected == "delivering" and not confirmed_rejection else "failed"
            outcome = getattr(error, "code", None) if isinstance(error, (DiscordReadError, ScheduledTaskError)) else type(error).__name__
            pause = task.recurring and (outcome == "RESOURCE_UNAVAILABLE"
                                        or isinstance(error, HTTPException) and error.status in (403, 404))
            await self.finish(task, state, outcome, expected=expected, agent_status=session.status if session else None, pause=pause)
        except Exception as error:
            state = "delivery_uncertain" if expected == "delivering" else "failed"
            await self.finish(task, state, type(error).__name__, expected=expected, agent_status=session.status if session else None)
        finally:
            logger.info("Scheduled task id=%s invocation=%s seconds=%.3f", task.id, invocation_id, monotonic() - started)

    async def finish(self, task, state, outcome, *, expected, agent_status=None, message_id=None, pause=False, **monitoring):
        try:
            async with timeout(SETTLE_SECONDS):
                recorded = await self.store.finish(task, state, outcome, expected=expected, agent_status=agent_status,
                                                   message_id=message_id, pause=pause, **monitoring)
        except (ScheduledTaskError, TimeoutError) as error:
            logger.warning("Scheduled task id=%s invocation=%s state=%s settlement=unverified code=%s",
                           task.id, task.claim_token.hex(), state, getattr(error, "code", type(error).__name__))
            if state == "delivered":
                # The same fenced update leaves any already persisted success intact.
                await self.finish(task, "delivery_uncertain", "settlement_unverified", expected=expected,
                                  agent_status=agent_status, message_id=message_id)
            return
        updated = recorded and task.monitoring and not pause and state in ("delivered", "silent")
        size = len(monitoring["monitor_result"].observation) if updated else len(task.observation or "")
        logger.log(INFO if state in ("delivered", "silent", "inconclusive") else WARNING,
                   "Scheduled task id=%s invocation=%s state=%s outcome=%s monitor=%s observation_updated=%s observation_chars=%s",
                   task.id, task.claim_token.hex(), state if recorded else "claim_changed", outcome, task.monitoring, updated, size)
