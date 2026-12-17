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
from src.LLM.self_tools import SELF_TOOLS, SelfDiscovery
from src.LLM.session import AgentLimits, AgentSession, ScheduledInvocation
from src.LLM.tools import TOOLS
from src.scheduled_task_store import ScheduledTaskError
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

    def __post_init__(self):
        if self.max_pending_per_owner < 1 or self.max_runs_per_hour < 1:
            raise ValueError("Scheduled task quotas must be positive")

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


def result_text(task, reply):
    result = f"**Scheduled task #{task.id}**\n{reply.strip()}"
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
            task = await self.store.claim_due(self.settings.lease_seconds, self.settings.max_runs_per_hour)
        except ScheduledTaskError as error:
            logger.warning("Scheduled task claim outcome=%s", error.code)
            return
        if task is not None:
            await self.execute(task)

    def session(self, task, scope):
        task_origin = ScheduledInvocation(task.id, task.objective, task.scheduled_at.replace(tzinfo=timezone.utc), scope.trigger_time)
        destination = ScheduledDestination()
        native_settings = replace(self.ai.native_settings, image_search=False, image_generation=False, code_interpreter=False)
        native = NativeInvocation(native_settings, destination.send)
        session = AgentSession(task.owner_id, task.guild_id, task.channel_id, None, MODEL,
                               reasoning_effort=self.ai.reasoning_effort, verbosity=self.ai.verbosity,
                               tools=SCHEDULED_TOOLS, limits=self.settings.limits, native=native, discord=scope,
                               self_discovery=SelfDiscovery(self.ai.build_metadata, self.ai.read_channel_settings),
                               invocation_id=task.claim_token.hex(), scheduled=task_origin)
        return session, destination

    async def execute(self, task):
        invocation_id = task.claim_token.hex()
        started = monotonic()
        session, expected, message_id = None, "running", None
        logger.info("Scheduled task id=%s invocation=%s origin=scheduled claim=acquired", task.id, invocation_id)
        try:
            async with timeout(VERIFY_SECONDS):
                scope = await DiscordInvocation.from_scheduled_task(
                    self.ai.discord_settings, self.bot, owner_id=task.owner_id, guild_id=task.guild_id,
                    channel_id=task.channel_id, started_at=task.claimed_at.replace(tzinfo=timezone.utc))
                if not await self.store.current(task):
                    logger.info("Scheduled task id=%s invocation=%s outcome=claim_changed", task.id, invocation_id)
                    return
            session, destination = self.session(task, scope)
            await self.ai.agent.run(session, destination, partial(build_scheduled_context, session))
            if session.status != "completed" or not session.reply.strip():
                await self.finish(task, "failed", session.detail or session.status, expected=expected, agent_status=session.status)
                return

            async with timeout(VERIFY_SECONDS):
                await scope.refresh_scheduled_destination(task.channel_id)
            if not await self.store.begin_delivery(task):
                logger.info("Scheduled task id=%s invocation=%s outcome=claim_changed_before_delivery", task.id, invocation_id)
                return
            expected = "delivering"
            async with timeout(SEND_SECONDS):
                message = await scope.origin.send(result_text(task, session.reply), allowed_mentions=AllowedMentions.none(),
                                                  suppress_embeds=True)
                message_id = message.id
            await self.finish(task, "delivered", "posted", expected=expected, agent_status=session.status, message_id=message_id)
        except CancelledError:
            state = "delivery_uncertain" if expected == "delivering" else "interrupted"
            await self.finish(task, state, "shutdown", expected=expected, agent_status=session.status if session else None,
                              message_id=message_id)
            raise
        except (DiscordReadError, ScheduledTaskError, HTTPException, TimeoutError, OSError) as error:
            confirmed_rejection = isinstance(error, HTTPException) and error.status in (400, 401, 403, 404)
            state = "delivery_uncertain" if expected == "delivering" and not confirmed_rejection else "failed"
            outcome = getattr(error, "code", None) if isinstance(error, (DiscordReadError, ScheduledTaskError)) else type(error).__name__
            await self.finish(task, state, outcome, expected=expected, agent_status=session.status if session else None)
        except Exception as error:
            state = "delivery_uncertain" if expected == "delivering" else "failed"
            await self.finish(task, state, type(error).__name__, expected=expected, agent_status=session.status if session else None)
        finally:
            logger.info("Scheduled task id=%s invocation=%s seconds=%.3f", task.id, invocation_id, monotonic() - started)

    async def finish(self, task, state, outcome, *, expected, agent_status=None, message_id=None):
        try:
            async with timeout(SETTLE_SECONDS):
                recorded = await self.store.finish(task, state, outcome, expected=expected, agent_status=agent_status,
                                                   message_id=message_id)
        except (ScheduledTaskError, TimeoutError) as error:
            logger.warning("Scheduled task id=%s invocation=%s state=%s settlement=unverified code=%s",
                           task.id, task.claim_token.hex(), state, getattr(error, "code", type(error).__name__))
            if state == "delivered":
                # The same fenced update leaves any already persisted success intact.
                await self.finish(task, "delivery_uncertain", "settlement_unverified", expected=expected,
                                  agent_status=agent_status, message_id=message_id)
            return
        logger.log(INFO if state == "delivered" else WARNING, "Scheduled task id=%s invocation=%s state=%s outcome=%s",
                   task.id, task.claim_token.hex(), state if recorded else "claim_changed", outcome)
