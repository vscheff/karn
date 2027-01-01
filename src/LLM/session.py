from asyncio import get_running_loop
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from math import isfinite
from os import getenv
from time import monotonic
from typing import Callable, Optional, TYPE_CHECKING
from uuid import uuid4

from src.LLM.discord_access import DiscordInvocation
from src.LLM.native_tools import NativeInvocation

if TYPE_CHECKING:
    from src.LLM.channel_context_tools import ChannelContextInvocation
    from src.scheduled_task_store import MonitorResult
    from src.LLM.memory_tools import MemoryInvocation
    from src.LLM.self_tools import SelfDiscovery
    from src.LLM.terminal_tools import TerminalInvocation


LUNA_MODEL = "gpt-6-luna"
ADAPTIVE_REASONING_LEVELS = ("low", "medium", "high")
LUNA_REASONING_LEVELS = ("none", *ADAPTIVE_REASONING_LEVELS, "xhigh", "max")
VERBOSITY_LEVELS = ("low", "medium", "high")
DEFAULT_REASONING = "low"
DEFAULT_VERBOSITY = "low"


@dataclass(frozen=True)
class AgentLimits:
    max_requests: int = 16
    max_tool_calls: int = 32
    max_seconds: float = 240
    max_reasoning_effort: str = "high"
    max_config_changes: int = 2

    def __post_init__(self):
        if self.max_requests < 1 or self.max_tool_calls < 1:
            raise ValueError("Agent request and tool limits must be positive integers")
        if not isfinite(self.max_seconds) or self.max_seconds <= 0:
            raise ValueError("Agent duration limit must be a positive, finite number")
        if self.max_reasoning_effort not in ADAPTIVE_REASONING_LEVELS:
            raise ValueError("AGENT_MAX_REASONING_EFFORT must be low, medium, or high")
        if self.max_config_changes < 0:
            raise ValueError("AGENT_MAX_CONFIG_CHANGES must be nonnegative")

    @classmethod
    def from_env(cls):
        defaults = cls()
        return cls(max_requests=int(getenv("AGENT_MAX_REQUESTS") or defaults.max_requests),
                   max_tool_calls=int(getenv("AGENT_MAX_TOOL_CALLS") or defaults.max_tool_calls),
                   max_seconds=float(getenv("AGENT_MAX_SECONDS") or defaults.max_seconds),
                   max_reasoning_effort=getenv("AGENT_MAX_REASONING_EFFORT") or defaults.max_reasoning_effort,
                   max_config_changes=int(getenv("AGENT_MAX_CONFIG_CHANGES") or defaults.max_config_changes))


@dataclass
class TokenUsage:
    input: int = 0
    output: int = 0
    cached: int = 0
    reasoning: int = 0


@dataclass(frozen=True)
class ScheduledInvocation:
    task_id: int
    objective: str = field(repr=False)
    scheduled_at: datetime
    started_at: datetime
    schedule_timezone: str | None = None
    monitoring: dict | None = field(default=None, repr=False)


@dataclass
class AgentSession:
    user_id: int
    guild_id: Optional[int]
    channel_id: int
    message_id: Optional[int]
    model: str
    chat_completion: bool = False
    reasoning_effort: str = DEFAULT_REASONING
    verbosity: str = DEFAULT_VERBOSITY
    temperature: Optional[float] = None
    tools: tuple = ()
    limits: AgentLimits = field(default_factory=AgentLimits)
    native: Optional[NativeInvocation] = None
    discord: Optional[DiscordInvocation] = None
    self_discovery: Optional["SelfDiscovery"] = None
    terminal: Optional["TerminalInvocation"] = None
    memory: Optional["MemoryInvocation"] = None
    channel_context: Optional["ChannelContextInvocation"] = None
    invocation_id: str = field(default_factory=lambda: uuid4().hex)
    scheduled: Optional[ScheduledInvocation] = None
    on_delivery: Optional[Callable] = field(default=None, repr=False)
    engaged: bool = False
    file_context: bool = False
    monitor_result: Optional["MonitorResult"] = field(init=False, default=None, repr=False)
    started_at: float = field(default_factory=monotonic)
    duration: float = field(init=False, default=0)
    confirmation_wait: float = field(init=False, default=0)
    waiting_since: Optional[float] = field(init=False, default=None)
    execution_timer: object = field(init=False, default=None, repr=False)
    request_count: int = field(init=False, default=0)
    tool_history: list = field(init=False, default_factory=list)
    reminder_confirmations: dict = field(init=False, default_factory=dict, repr=False)
    config_changes: int = field(init=False, default=0)
    last_config_request: Optional[int] = field(init=False, default=None)
    usage: TokenUsage = field(init=False, default_factory=TokenUsage)
    usage_coverage: Counter = field(init=False, default_factory=Counter)
    reply: str = field(init=False, default="")
    reply_source: Optional[str] = field(init=False, default=None)
    status: str = field(init=False, default="pending")
    detail: Optional[str] = field(init=False, default=None)

    def __post_init__(self):
        if self.chat_completion:
            self.self_discovery = None
            self.terminal = None
            self.memory = None
        if self.chat_completion or not self.supports_model_settings:
            self.native = None
        if self.supports_model_settings:
            if self.reasoning_effort not in LUNA_REASONING_LEVELS:
                raise ValueError("Reasoning effort is unsupported by GPT-6 Luna")
            if self.verbosity not in VERBOSITY_LEVELS:
                raise ValueError("Verbosity is unsupported by GPT-6 Luna")

    @property
    def invocation_mode(self):
        if self.scheduled:
            return "monitoring" if self.scheduled.monitoring is not None else "scheduled"
        if (isinstance(self.discord, DiscordInvocation) and self.discord.prompted is False
                and not self.discord.scheduled and not self.chat_completion):
            return "engaged" if self.engaged else "discretionary"
        return "prompted"

    @property
    def unsolicited(self):
        return self.invocation_mode in ("discretionary", "engaged")

    @property
    def supports_model_settings(self):
        return self.model == LUNA_MODEL

    @property
    def supports_adaptive_configuration(self):
        return self.supports_model_settings and not self.chat_completion

    @property
    def allow_native_search(self):
        return self.scheduled is not None or not self.discord or not self.discord.retrieved_data

    @property
    def remaining_seconds(self):
        return max(0, min(self.limits.max_seconds - self.active_seconds, self.remaining_lifetime))

    @property
    def active_seconds(self):
        return (self.waiting_since if self.waiting_since is not None else monotonic()) - self.started_at - self.confirmation_wait

    @property
    def remaining_lifetime(self):
        allowance = self.confirmation_limits.max_wait if self.confirmation_limits else 0
        return max(0, self.limits.max_seconds + allowance - (monotonic() - self.started_at))

    @property
    def remaining_confirmation_wait(self):
        allowance = self.confirmation_limits.max_wait if self.confirmation_limits else 0
        return max(0, allowance - self.confirmation_wait)

    @property
    def confirmation_limits(self):
        state = self.terminal or self.channel_context
        return state.confirmations if state else None

    def confirmation_seconds(self):
        limits = self.confirmation_limits
        requests = sum(state.confirmation_requests for state in (self.terminal, self.channel_context) if state)
        if limits is None or requests >= limits.max_requests:
            return 0
        return min(limits.timeout, self.remaining_confirmation_wait, self.remaining_lifetime)

    @contextmanager
    def pause_for_confirmation(self):
        if self.waiting_since is not None:
            raise RuntimeError("Already waiting for confirmation")
        self.waiting_since = monotonic()
        timer = self.execution_timer
        if timer:
            timer.reschedule(get_running_loop().time() + self.remaining_lifetime)
        try:
            yield
        finally:
            self.confirmation_wait += monotonic() - self.waiting_since
            self.waiting_since = None
            if timer and not timer.expired():
                timer.reschedule(get_running_loop().time() + self.remaining_seconds)
