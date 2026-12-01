from dataclasses import dataclass, field
from math import isfinite
from os import getenv
from time import monotonic
from typing import Optional
from uuid import uuid4


DEFAULT_REASONING = "low"
DEFAULT_VERBOSITY = "low"


@dataclass(frozen=True)
class AgentLimits:
    max_requests: int = 8
    max_tool_calls: int = 20
    max_seconds: float = 120

    def __post_init__(self):
        if self.max_requests < 1 or self.max_tool_calls < 1:
            raise ValueError("Agent request and tool limits must be positive integers")
        if not isfinite(self.max_seconds) or self.max_seconds <= 0:
            raise ValueError("Agent duration limit must be a positive, finite number")

    @classmethod
    def from_env(cls):
        defaults = cls()
        return cls(int(getenv("AGENT_MAX_REQUESTS") or defaults.max_requests),
                   int(getenv("AGENT_MAX_TOOL_CALLS") or defaults.max_tool_calls),
                   float(getenv("AGENT_MAX_SECONDS") or defaults.max_seconds))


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
    invocation_id: str = field(default_factory=lambda: uuid4().hex)
    started_at: float = field(default_factory=monotonic)
    duration: float = field(init=False, default=0)
    request_count: int = field(init=False, default=0)
    tool_history: list = field(init=False, default_factory=list)
    usage: TokenUsage = field(init=False, default_factory=TokenUsage)
    reply: str = field(init=False, default="")
    status: str = field(init=False, default="pending")
    detail: Optional[str] = field(init=False, default=None)

    @property
    def remaining_seconds(self):
        return max(0, self.limits.max_seconds - (monotonic() - self.started_at))
