from asyncio import CancelledError
from copy import deepcopy
from dataclasses import dataclass, field, replace
from json import dumps, loads
from time import monotonic
from typing import Callable, Optional

from src.LLM.session import ADAPTIVE_REASONING_LEVELS, LUNA_REASONING_LEVELS, VERBOSITY_LEVELS


MAX_TOOL_ARGUMENT_CHARS = 16_000
MAX_TOOL_RESULT_CHARS = 64_000
MAX_IMAGE_RESULTS = 10
CONFIGURATION_REASONS = ("complex programming", "math or logic", "technical investigation", "analysis or synthesis",
                         "competing constraints", "accuracy or reliability", "deliverable detail")


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: Optional[str]


@dataclass
class ToolResult:
    success: bool = False
    data: object = None
    delivered: bool = False
    side_effect: str = "none"
    delivery_uncertain: bool = False
    error: Optional[dict] = None
    replayed: bool = False

    def fail(self, code, message):
        self.error = {"code": code, "message": message}

    def to_json(self):
        payload = vars(self).copy()
        output = dumps(payload)
        if len(output) > MAX_TOOL_RESULT_CHARS:
            data = self.data if isinstance(self.data, str) else dumps(self.data)
            payload["data"] = data[:MAX_TOOL_RESULT_CHARS // 16]
            payload["truncated"] = True
            output = dumps(payload)

        return output


@dataclass
class ToolExecution:
    name: str
    send_to_discord: Callable = field(repr=False)
    result: ToolResult = field(default_factory=ToolResult)
    executed: bool = False
    duration: float = 0
    error_type: Optional[str] = None
    configuration: Optional[dict] = None

    async def send(self, *args, **kwargs):
        self.result.delivery_uncertain = True
        await self.send_to_discord(*args, **kwargs)
        self.result.delivered = True
        self.result.delivery_uncertain = False


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    properties: dict
    handler: Callable
    external_effect: bool = False
    uses_session: bool = False
    available_properties: Optional[Callable] = None

    def definition(self, session):
        properties = self.available_properties(session, self.properties) if self.available_properties else self.properties
        if properties is None:
            return None

        function = {"name": self.name, "description": self.description, "strict": True,
                    "parameters": {"type": "object", "additionalProperties": False,
                                   "properties": deepcopy(properties), "required": list(properties)}}

        if session.chat_completion:
            return {"type": "function", "function": function}

        return {"type": "function", **function}

    def parse_arguments(self, raw_arguments):
        if not isinstance(raw_arguments, str) or len(raw_arguments) > MAX_TOOL_ARGUMENT_CHARS:
            raise ValueError("Expected a JSON object with the tool's arguments.")

        try:
            arguments = loads(raw_arguments)
        except (ValueError, RecursionError):
            raise ValueError("Expected a JSON object with the tool's arguments.") from None

        if not isinstance(arguments, dict) or arguments.keys() != self.properties.keys():
            raise ValueError("Supply exactly the arguments defined for this tool.")

        # Strict schemas use required properties with null for a setting the caller can leave unchanged.
        for name, schema in self.properties.items():
            value = arguments[name]
            value_type = schema["type"]
            if value_type == ["string", "null"]:
                if value is None:
                    continue
                value_type = "string"

            if value_type == "string":
                max_length = schema.get("maxLength", MAX_TOOL_ARGUMENT_CHARS)
                if not isinstance(value, str) or not value.strip() or len(value) > max_length:
                    raise ValueError(f"{name} must be nonblank text of at most {max_length} characters.")
                arguments[name] = value.strip()
            elif value_type == "integer":
                if type(value) is not int or not schema["minimum"] <= value <= schema["maximum"]:
                    raise ValueError(f"{name} must be an integer from {schema['minimum']} to {schema['maximum']}.")
            else:
                raise ValueError("This tool has an unsupported parameter type.")

            if "enum" in schema and arguments[name] not in schema["enum"]:
                raise ValueError(f"{name} must be one of the allowed values.")

        return arguments


class ToolDispatcher:
    def __init__(self, session):
        self.session = session
        self.tools = {tool.name: tool for tool in session.tools}
        self.previous_effects = {}
        self.uncertain_tools = set()

    async def execute(self, ctx, call, *, can_continue):
        tool = self.tools.get(call.name)
        execution = ToolExecution(tool.name if tool else "unknown", ctx.send)
        self.session.tool_history.append(execution)
        result = execution.result
        started = monotonic()

        try:
            if tool is None:
                result.fail("UNKNOWN_TOOL", "This tool is unavailable in this invocation.")
                return result

            try:
                arguments = tool.parse_arguments(call.arguments)
            except ValueError as error:
                result.fail("INVALID_ARGUMENT", str(error))
                return result

            key = (tool.name, dumps(arguments, sort_keys=True))
            if key in self.previous_effects:
                execution.result = replace(self.previous_effects[key], replayed=True)
                return execution.result

            if tool.name in self.uncertain_tools:
                result.fail("UNCONFIRMED_ACTION", "A previous execution could not be confirmed. Do not retry it.")
                return result

            execution.executed = True
            try:
                if tool.uses_session:
                    await tool.handler(self.session, execution, can_continue=can_continue, **arguments)
                else:
                    await tool.handler(ctx, execution, **arguments)
                result.success = result.error is None
            except CancelledError:
                self.mark_failure(tool, result, "TOOL_CANCELLED")
                raise
            except Exception as error:
                self.mark_failure(tool, result, "TOOL_FAILED")
                execution.error_type = type(error).__name__
            finally:
                if result.delivered or result.delivery_uncertain or result.side_effect != "none":
                    self.previous_effects[key] = result
                if result.delivery_uncertain or result.side_effect == "uncertain":
                    self.uncertain_tools.add(tool.name)

            return result
        finally:
            execution.duration = monotonic() - started

    @staticmethod
    def mark_failure(tool, result, code):
        if tool.external_effect and result.side_effect == "none" and result.error is None:
            result.side_effect = "uncertain"
        result.fail(code, "The tool could not finish. Use the reported delivery and side-effect status.")


async def generate(ctx, execution, prompt):
    cog = ctx.bot.get_cog("AI")
    generation_id, generation, error = await cog.request_images(ctx, prompt, enhance_prompt=False)
    if generation_id is not None:
        execution.result.side_effect = "completed"

    if error:
        execution.result.fail("GENERATION_FAILED", error)
        await execution.send(error)
        return

    await cog.send_generated_images(execution.send, generation)
    execution.result.data = {"image_count": len(generation["images"])}


async def card(ctx, execution, query):
    count, error = await ctx.bot.get_cog("Query").send_cards(execution.send, query)
    if error:
        await execution.send(error)
        execution.result.fail("CARD_LOOKUP_FAILED", "The card lookup did not return a match.")
    else:
        execution.result.data = {"card_count": count}


async def image(ctx, execution, query, count):
    sent = await ctx.bot.get_cog("Query").send_images(execution.send, query, count)
    if sent:
        execution.result.data = {"image_count": sent}
    else:
        execution.result.fail("NO_IMAGES", "The image search returned no usable images.")


async def weather(ctx, execution, location):
    from src.Cogs.Query import get_weather
    from src.utils import run_blocking

    forecast = await run_blocking(get_weather, location, return_json=True)
    if forecast == "City not found":
        execution.result.fail("LOCATION_NOT_FOUND", forecast)
    elif str(forecast.get("cod")) != "200":
        execution.result.fail("WEATHER_LOOKUP_FAILED", "The weather service could not return a forecast.")
    else:
        execution.result.data = forecast


async def remind(ctx, execution, when, message):
    from src.Cogs.Reminder import ReminderTimeError

    try:
        reminder_id, confirmation = ctx.bot.get_cog("Reminders").create_reminder(ctx, when, message)
    except ReminderTimeError as error:
        execution.result.fail("INVALID_REMINDER_TIME", str(error))
        await execution.send(str(error))
        return

    execution.result.side_effect = "completed"
    execution.result.data = {"reminder_id": reminder_id}
    await execution.send(confirmation)


async def readme(ctx, execution):
    from src.utils import get_readme

    execution.result.data = get_readme()


def configuration_properties(session, properties):
    limits = session.limits
    if (not session.supports_adaptive_configuration or session.config_changes >= limits.max_config_changes
            or session.request_count >= limits.max_requests or len(session.tool_history) >= limits.max_tool_calls):
        return None

    current = LUNA_REASONING_LEVELS.index(session.reasoning_effort)
    maximum = LUNA_REASONING_LEVELS.index(limits.max_reasoning_effort)
    available = [level for level in ADAPTIVE_REASONING_LEVELS if current < LUNA_REASONING_LEVELS.index(level) <= maximum]
    return {**properties, "reasoning_effort": {**properties["reasoning_effort"], "enum": [*available, None]}}


async def configure_response(session, execution, reasoning_effort, verbosity, reason, *, can_continue):
    result = execution.result
    previous = {"reasoning_effort": session.reasoning_effort, "verbosity": session.verbosity}
    execution.configuration = {"reason": reason, "previous": previous, "current": previous, "changed": False}

    if not session.supports_adaptive_configuration:
        return result.fail("CONFIGURATION_UNAVAILABLE", "This model and API mode do not support adaptive configuration.")
    if reasoning_effort is None and verbosity is None:
        return result.fail("MISSING_CONFIGURATION", "Supply a reasoning effort, verbosity, or both.")

    limits = session.limits
    updated = {"reasoning_effort": reasoning_effort or session.reasoning_effort, "verbosity": verbosity or session.verbosity}
    if updated == previous:
        result.data = {"previous": previous, "current": previous, "changed": False}
        return

    if updated["reasoning_effort"] != session.reasoning_effort:
        requested = LUNA_REASONING_LEVELS.index(reasoning_effort)
        if requested < LUNA_REASONING_LEVELS.index(session.reasoning_effort):
            return result.fail("REASONING_DECREASE_NOT_ALLOWED", "Reasoning effort can only increase within an invocation.")
        if requested > LUNA_REASONING_LEVELS.index(limits.max_reasoning_effort):
            return result.fail("REASONING_LIMIT_EXCEEDED", f"The maximum adaptive reasoning effort is {limits.max_reasoning_effort}.")

    if session.last_config_request == session.request_count:
        return result.fail("CONFIGURATION_ALREADY_CHANGED", "This model response already changed the session configuration.")
    if session.config_changes >= limits.max_config_changes:
        return result.fail("CONFIGURATION_LIMIT_EXCEEDED", "This invocation has no configuration changes remaining.")
    if not can_continue or not session.remaining_seconds:
        return result.fail("CONFIGURATION_BUDGET_EXHAUSTED", "The remaining execution budget cannot fit a continuation.")

    session.reasoning_effort = updated["reasoning_effort"]
    session.verbosity = updated["verbosity"]
    session.config_changes += 1
    session.last_config_request = session.request_count
    result.data = {"previous": previous, "current": updated, "changed": True}
    execution.configuration.update(result.data)


TOOLS = (
    Tool("generate", "Generates an image and sends it to the channel",
         {"prompt": {"type": "string", "description": "Prompt used to generate the image", "maxLength": 2000}},
         generate, external_effect=True),
    Tool("card", "Sends the image of a Magic: the Gathering card and its price to the channel",
         {"query": {"type": "string", "description": "Name of the MtG card", "maxLength": 500}}, card),
    Tool("image", "Searches the web for an image and sends one or more results to the channel",
         {"query": {"type": "string", "description": "Query used to search for the images", "maxLength": 500},
          "count": {"type": "integer", "description": "Number of images to return", "minimum": 1,
                    "maximum": MAX_IMAGE_RESULTS}}, image),
    Tool("weather", "Fetches and returns the current weather for a given location",
         {"location": {"type": "string", "description": "City, city and state, or ZIP code", "maxLength": 200}}, weather),
    Tool("remind", "Sets a reminder in this channel for the requesting user at the specified time",
         {"when": {"type": "string", "description": "Absolute or relative time, e.g. tomorrow at 4:20pm", "maxLength": 200},
          "message": {"type": "string", "description": "Message that will be sent with the reminder", "maxLength": 1900}},
         remind, external_effect=True),
    Tool("readme", "Retrieves Karn's documentation. Use when asked what Karn can do or how to use its commands, flags, and aliases.",
         {}, readme),
    Tool("configure_response", "Adjusts reasoning effort or verbosity for the next turn of the current invocation.",
         {"reasoning_effort": {"type": ["string", "null"], "enum": [*ADAPTIVE_REASONING_LEVELS, None],
                               "description": "Higher reasoning effort, or null to keep the current effort"},
          "verbosity": {"type": ["string", "null"], "enum": [*VERBOSITY_LEVELS, None],
                         "description": "Desired verbosity, or null to keep the current verbosity"},
          "reason": {"type": "string", "enum": list(CONFIGURATION_REASONS),
                     "description": "Brief category for why this change would materially help"}},
         configure_response, uses_session=True, available_properties=configuration_properties),
)
