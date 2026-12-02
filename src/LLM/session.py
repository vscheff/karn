from dataclasses import dataclass, field
from math import isfinite
from os import getenv
from time import monotonic
from typing import Optional, TYPE_CHECKING
from uuid import uuid4

from src.LLM.discord_access import DiscordInvocation
from src.LLM.native_tools import NativeInvocation

if TYPE_CHECKING:
    from src.LLM.self_tools import SelfDiscovery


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


@dataclass
class AgentSession:
    user_id: int
    guild_id: Optional[int]
    channel_id: int
    message_id: int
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
    invocation_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: float = field(default_factory=monotonic)
    duration: float = field(init=False, default=0)
    request_count: int = field(init=False, default=0)
    tool_history: list = field(init=False, default_factory=list)
    config_changes: int = field(init=False, default=0)
    last_config_request: Optional[int] = field(init=False, default=None)
    usage: TokenUsage = field(init=False, default_factory=TokenUsage)
    reply: str = field(init=False, default="")
    status: str = field(init=False, default="pending")
    detail: Optional[str] = field(init=False, default=None)

    def __post_init__(self):
        if self.chat_completion:
            self.self_discovery = None
        if self.chat_completion or not self.supports_model_settings:
            self.native = None
        if self.supports_model_settings:
            if self.reasoning_effort not in LUNA_REASONING_LEVELS:
                raise ValueError("Reasoning effort is unsupported by GPT-6 Luna")
            if self.verbosity not in VERBOSITY_LEVELS:
                raise ValueError("Verbosity is unsupported by GPT-6 Luna")

    @property
    def supports_model_settings(self):
        return self.model == LUNA_MODEL

    @property
    def supports_adaptive_configuration(self):
        return self.supports_model_settings and not self.chat_completion

    @property
    def remaining_seconds(self):
        return max(0, self.limits.max_seconds - (monotonic() - self.started_at))
