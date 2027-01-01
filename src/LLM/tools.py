from asyncio import CancelledError
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from discord import AllowedMentions, ChannelType
from functools import partial
from json import dumps, loads
from time import monotonic
from typing import Callable, Optional

from src.LLM.discord_access import THREAD_TYPES
from src.LLM.session import ADAPTIVE_REASONING_LEVELS, LUNA_REASONING_LEVELS, VERBOSITY_LEVELS
from src.LLM.stylize import MAX_STYLIZE_INSTRUCTION_CHARS, MAX_STYLIZE_RESPONSE_CHARS, StylizeRequest, \
                           prepare_stylization, stylize_properties
from src.reminder_recurrence import MAX_INTERVAL_SECONDS, MAX_OCCURRENCES, MIN_INTERVAL_SECONDS, PATTERN_FIELDS, RecurrenceError, WEEKDAYS


MAX_TOOL_ARGUMENT_CHARS = 16_000
MAX_TOOL_RESULT_CHARS = 64_000
MAX_SEARCH_IMAGES_PER_CALL = 10
REMINDER_CHANNEL_TYPES = THREAD_TYPES | {ChannelType.text, ChannelType.news, ChannelType.private}
MAX_REMINDER_MESSAGE = 1900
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
    content: tuple = field(default=(), repr=False)
    prepared_reply: Optional[StylizeRequest] = field(default=None, repr=False)

    def fail(self, code, message):
        self.error = {"code": code, "message": message}

    def to_json(self):
        payload = vars(self).copy()
        del payload["content"], payload["prepared_reply"]
        output = dumps(payload, separators=(",", ":"))
        if len(output) > MAX_TOOL_RESULT_CHARS:
            data = self.data if isinstance(self.data, str) else dumps(self.data)
            payload["data"] = data[:MAX_TOOL_RESULT_CHARS // 16]
            payload["truncated"] = True
            output = dumps(payload, separators=(",", ":"))

        return output

    def to_response_output(self):
        text = self.to_json()
        return [{"type": "input_text", "text": text}, *self.content] if self.content else text


@dataclass
class ToolExecution:
    name: str
    send_to_discord: Callable = field(repr=False)
    result: ToolResult = field(default_factory=ToolResult)
    executed: bool = False
    duration: float = 0
    error_type: Optional[str] = None
    configuration: Optional[dict] = None
    terminal: Optional[dict] = None
    memory: Optional[dict] = None
    stylization: Optional[dict] = None
    sdk: object = field(default=None, repr=False)
    retry_key: object = field(default=None, repr=False)
    on_delivery: Optional[Callable] = field(default=None, repr=False)

    async def send(self, *args, **kwargs):
        self.result.delivery_uncertain = True
        await self.send_to_discord(*args, **kwargs)
        self.result.delivered = True
        self.result.delivery_uncertain = False
        if self.on_delivery and not self.result.error:
            self.on_delivery()


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    properties: dict
    handler: Callable
    external_effect: bool = False
    uses_session: bool = False
    available_properties: Optional[Callable] = None
    deduplicate: bool = True
    outbound: bool = False
    required_cog: Optional[str] = None
    verbatim_properties: tuple = ()
    resource_scoped_effects: bool = False
    optional_arguments: tuple = ()
    retry_key: Optional[Callable] = None

    def cog_loaded(self, session):
        if self.required_cog and session.discord:
            cogs = getattr(session.discord.bot, "cogs", None)
            if isinstance(cogs, Mapping):
                return self.required_cog in cogs
        return True

    def definition(self, session):
        if not self.cog_loaded(session) or (self.outbound and session.discord and session.discord.retrieved_data):
            return None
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

        if (not isinstance(arguments, dict) or arguments.keys() - self.properties.keys()
                or self.properties.keys() - arguments.keys() - set(self.optional_arguments)):
            raise ValueError("Supply exactly the arguments defined for this tool.")

        return {name: parse_argument(name, arguments.get(name), schema, verbatim=name in self.verbatim_properties)
                for name, schema in self.properties.items()}


def parse_argument(name, value, schema, *, verbatim=False):
    value_type = schema["type"]
    if isinstance(value_type, list):
        if value is None and "null" in value_type:
            return None
        value_type = next(item for item in value_type if item != "null")

    if value_type == "string":
        max_length = schema.get("maxLength", MAX_TOOL_ARGUMENT_CHARS)
        if not isinstance(value, str) or len(value) > max_length or (not verbatim and not value.strip()):
            raise ValueError(f"{name} must be nonblank text of at most {max_length} characters.")
        value = value if verbatim else value.strip()
    elif value_type == "integer":
        if type(value) is not int or not schema["minimum"] <= value <= schema["maximum"]:
            raise ValueError(f"{name} must be an integer from {schema['minimum']} to {schema['maximum']}.")
    elif value_type == "boolean":
        if type(value) is not bool:
            raise ValueError(f"{name} must be true or false.")
    elif value_type == "object":
        properties = schema["properties"]
        if not isinstance(value, dict) or value.keys() - properties.keys():
            raise ValueError(f"{name} must be an object containing its defined fields.")
        value = {key: parse_argument(f"{name}.{key}", value.get(key), prop) for key, prop in properties.items()}
    elif value_type == "array":
        if not isinstance(value, list) or not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise ValueError(f"{name} must contain between {schema['minItems']} and {schema['maxItems']} items.")
        value = [parse_argument(name, item, schema["items"]) for item in value]
    else:
        raise ValueError("This tool has an unsupported parameter type.")

    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{name} must be one of the allowed values.")
    return value


class ToolDispatcher:
    def __init__(self, session, sdk=None):
        self.session = session
        self.sdk = sdk
        self.tools = {tool.name: tool for tool in session.tools}
        self.previous_effects = {}
        self.uncertain_tools = set()

    async def execute(self, ctx, call, *, can_continue, standalone=True):
        tool = self.tools.get(call.name)
        scope = self.session.discord
        send = partial(ctx.send, allowed_mentions=AllowedMentions.none()) if scope and scope.used else ctx.send
        execution = ToolExecution(tool.name if tool else "unknown", send, sdk=self.sdk, on_delivery=self.session.on_delivery)
        self.session.tool_history.append(execution)
        result = execution.result
        started = monotonic()

        try:
            if tool is None:
                result.fail("UNKNOWN_TOOL", "This tool is unavailable in this invocation.")
                return result
            if tool.name == "monitor_result" and not standalone:
                result.fail("INVALID_MONITOR_RESULT", "Use monitor_result alone after completing the check.")
                return result
            if tool.name in SILENT_DECISIONS and not standalone:
                result.fail("SILENCE_MIXED_CALLS", f"Use {tool.name} alone.")
                return result
            if tool.name == "stylize":
                execution.stylization = {"outcome": "rejected", "api_called": False}
                if not standalone:
                    result.fail("STYLIZE_MIXED_CALLS", "Complete the other tools first. Use stylize as the only call in the final turn.")
                    return result
            if tool.outbound and scope and scope.retrieved_data:
                result.fail("TOOL_UNAVAILABLE", "External lookups are unavailable after retrieving Discord data.")
                return result
            if not tool.cog_loaded(self.session):
                result.fail("TOOL_UNAVAILABLE", "The feature for this tool is unavailable.")
                return result

            try:
                arguments = tool.parse_arguments(call.arguments)
            except ValueError as error:
                result.fail("INVALID_ARGUMENT", str(error))
                return result

            key = (tool.name, dumps(arguments, sort_keys=True))
            if tool.deduplicate and key in self.previous_effects:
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
                if tool.deduplicate and (result.delivered or result.delivery_uncertain or result.side_effect != "none"):
                    self.previous_effects[key] = result
                if not tool.resource_scoped_effects and (result.delivery_uncertain or result.side_effect == "uncertain"):
                    self.uncertain_tools.add(tool.name)

            # A sibling call in the same batch cannot have seen the rejection. A write needs a confirmed change.
            if standalone and tool.retry_key and (result.error or not tool.external_effect or result.side_effect == "completed"):
                execution.retry_key = (tool.name, tool.retry_key(arguments))
            return result
        finally:
            execution.duration = monotonic() - started

    @staticmethod
    def mark_failure(tool, result, code):
        if tool.external_effect and result.side_effect == "none" and result.error is None:
            result.side_effect = "uncertain"
        result.fail(code, "The tool could not finish. Use the reported delivery and side-effect status.")


async def card(ctx, execution, query):
    count, error = await ctx.bot.get_cog("Query").send_cards(execution.send, query)
    if error:
        execution.result.fail("CARD_LOOKUP_FAILED", "The card lookup did not return a match.")
        await execution.send(error)
    else:
        execution.result.data = {"card_count": count}


def image_delivery_properties(session, properties):
    native = session.native
    if not native or not native.settings.search_images or not native.remaining_search_images:
        return None
    can_search = native.remaining_calls and not (session.discord and session.discord.retrieved_data)
    if not can_search and not native.image_candidates:
        return None
    return {"count": {**properties["count"], "maximum": min(MAX_SEARCH_IMAGES_PER_CALL, native.remaining_search_images)}}


async def show_search_images(session, execution, count, *, can_continue):
    result = execution.result
    if not session.native or not session.native.settings.search_images:
        return result.fail("IMAGE_SEARCH_UNAVAILABLE", "Image search is unavailable in this invocation.")
    if not session.native.remaining_search_images:
        return result.fail("IMAGE_DELIVERY_LIMIT", "The image delivery allowance has been used.")

    sent, linked, uncertain = await session.native.deliver_search_images(count)
    result.delivered = sent + linked > 0
    result.delivery_uncertain = uncertain
    result.data = {"image_count": sent, "source_links": linked}
    if uncertain:
        result.fail("IMAGE_DELIVERY_UNCONFIRMED", "One or more image posts could not be confirmed.")
    elif not result.delivered:
        result.fail("NO_IMAGES", "The most recent image search has no usable images left to send.")


def reminder_properties(session, properties, *, check_budget=True, operation="create"):
    scope = session.discord
    if check_budget and len(session.tool_history) >= session.limits.max_tool_calls:
        return None
    if scope and scope.author_is_bot and operation not in ("list", "get"):
        return None
    if scope and (scope.origin.type not in REMINDER_CHANNEL_TYPES
                  or (scope.origin.type == ChannelType.private) != (scope.guild_id is None)
                  or (scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id) !=
                     (session.user_id, session.guild_id, session.channel_id, session.message_id)):
        return None
    # Keep guild creation independent of read permissions. In DMs every operation requires the verified participant.
    if operation != "create" or session.guild_id is None:
        if (scope is None or not scope.prompted or session.chat_completion
                or not scope.authorized(scope.cached_channel(scope.origin.id), check_private_members=False)):
            return None
    return properties


def reminder_retry_key(arguments):
    rule = arguments["recurrence"]
    if rule is None:
        return arguments["message"], arguments["when"]
    # The first occurrence and inapplicable parameters can be corrected without changing the requested series.
    fields = PATTERN_FIELDS[rule["frequency"]] | {"frequency", "timezone", "end"}
    return arguments["message"], {name: rule[name] for name in fields}


async def remind(session, execution, when, message, *, can_continue, recurrence=None):
    from src.Cogs.Reminder import ReminderOperationError
    from src.LLM.reminder_tools import reminder_details

    scope = session.discord
    if scope is None or reminder_properties(session, {}, check_budget=False) is None:
        return execution.result.fail("TOOL_UNAVAILABLE", "Reminders are unavailable in this conversation.")

    try:
        row, confirmation, zone = scope.bot.get_cog("Reminders").create_reminder(scope, when, message, recurrence=recurrence)
    except (ReminderOperationError, RecurrenceError) as error:
        execution.result.side_effect = "uncertain" if getattr(error, "uncertain", False) else "none"
        return execution.result.fail(error.code, str(error))

    execution.result.side_effect = "completed"
    session.reminder_confirmations[row.id] = confirmation
    scope.note_channel(scope.origin)
    data = reminder_details(row, zone, message_chars=MAX_REMINDER_MESSAGE)
    if row.recurrence_json is None:
        data["reminder_id"] = row.id  # Preserve the original one-time result's numeric ID.
    execution.result.data = {**data, "status": "created"}


def optional_object(description, properties):
    return {"type": ["object", "null"], "description": description, "properties": properties,
            "required": list(properties), "additionalProperties": False}


def recurrence_schema(*, update=False):
    frequency = {"type": "string", "description": "Recurrence pattern", "enum": list(PATTERN_FIELDS)}
    if update:
        frequency = {"type": ["string", "null"], "description": "Null retains the current pattern.",
                     "enum": [*PATTERN_FIELDS, "once", None]}
    return optional_object(
        ("Recurrence changes. Null keeps the existing rule. Use frequency 'once' with all other fields null to keep only one delivery."
         if update else "Use null for one delivery. Set unused fields to null. For annual, supply month, day_of_month "
                        "and local_time. Set interval_seconds, weekdays and last_day to null."),
        {"frequency": frequency,
         "interval_seconds": {"type": ["integer", "null"], "description": "Elapsed seconds between fixed-interval deliveries",
                              "minimum": MIN_INTERVAL_SECONDS, "maximum": MAX_INTERVAL_SECONDS},
         "weekdays": {"type": ["array", "null"], "description": "One to seven weekdays for weekly schedules",
                      "items": {"type": "string", "enum": list(WEEKDAYS)}, "minItems": 1, "maxItems": 7},
         "day_of_month": {"type": ["integer", "null"], "description": "Calendar day for monthly or annual schedules",
                          "minimum": 1, "maximum": 31},
         "last_day": {"type": ["boolean", "null"], "description": "Monthly only. Use true for the last day instead of "
                      "day_of_month. For all other frequencies use null, never false."},
         "month": {"type": ["integer", "null"], "description": "Calendar month for annual schedules", "minimum": 1, "maximum": 12},
         "local_time": {"type": ["string", "null"], "description": "Calendar delivery time as HH:MM, such as 08:00",
                        "maxLength": 15},
         "timezone": {"type": ["string", "null"], "description": "IANA time zone. Null uses the existing or default time zone.",
                      "maxLength": 64},
         "end": optional_object("Use null to keep the current end or start indefinitely. Two null fields explicitly remove the end.",
                                {"until": {"type": ["string", "null"], "description": "Inclusive local YYYY-MM-DD or timestamp with offset",
                                           "maxLength": 40},
                                 "count": {"type": ["integer", "null"], "description": "Number of future successful deliveries",
                                           "minimum": 1, "maximum": MAX_OCCURRENCES}})})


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


SILENT_DECISIONS = ("remain_silent", "disengage")


def silence_properties(session, properties):
    scope = session.discord
    if (session.unsolicited
            and (scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id) ==
                (session.user_id, session.guild_id, session.channel_id, session.message_id)
            and not any(item.result.delivered or item.result.delivery_uncertain or item.result.side_effect != "none"
                        for item in session.tool_history)
            and not (session.native and (session.native.deliveries or session.native.request_pending))):
        return properties
    return None


def disengage_properties(session, properties):
    if session.invocation_mode == "engaged":
        return silence_properties(session, properties)


async def silent_decision(session, execution, *, can_continue):
    check = disengage_properties if execution.name == "disengage" else silence_properties
    if check(session, {}) is None:
        execution.result.fail("TOOL_UNAVAILABLE", "This decision is unavailable in this mode or after deliveries or changes.")


SILENCE_TOOL = Tool("remain_silent",
                    "Skip this reply when the exchange may continue. Leave any engagement window unchanged. Call alone.",
                    {}, silent_decision, uses_session=True, available_properties=silence_properties)

DISENGAGE_TOOL = Tool("disengage",
                      "End engagement quietly when your part is over. Later messages return to normal selection. Call alone.",
                      {}, silent_decision, uses_session=True, available_properties=disengage_properties)


STYLIZE_TOOL = Tool(
    "stylize", "Optionally rewrite a complete reply for its requested voice or format. Call it alone after substantive work. "
              "Karn delivers the result or the original reply and ends the invocation.",
    {"response": {"type": "string", "description": "Complete prepared reply with literal Markdown source URLs beside claims",
                  "maxLength": MAX_STYLIZE_RESPONSE_CHARS},
     "instructions": {"type": "string", "description": "Presentation requirements such as persona, cadence, tone or formatting",
                      "maxLength": MAX_STYLIZE_INSTRUCTION_CHARS}},
    prepare_stylization, uses_session=True, available_properties=stylize_properties, verbatim_properties=("response",),
)


TOOLS = (
    Tool("card", "Sends the image of a Magic: the Gathering card and its price to the channel",
         {"query": {"type": "string", "description": "Name of the MtG card", "maxLength": 500}}, card,
         outbound=True, required_cog="Query"),
    Tool("show_search_images", "Posts selected images from the latest relevant native image search, with links to their sources.",
         {"count": {"type": "integer", "description": "Number of search results requested for Discord delivery", "minimum": 1,
                    "maximum": MAX_SEARCH_IMAGES_PER_CALL}},
         show_search_images, uses_session=True, available_properties=image_delivery_properties, deduplicate=False),
    Tool("remind", "Creates and schedules one reminder or recurring series in this channel, thread, or DM. "
         "Use for 'remind me' and 'remind us' when the user wants a notification with preset text. Karn pings only the requester. "
         "Use one series for a regular schedule and separate calls for distinct one-time reminders.",
         {"when": {"type": ["string", "null"], "description": "First delivery as a local date and time, ISO timestamp or relative time. "
                   "For a series use null for the next occurrence or a future time matching the rule.", "maxLength": 200},
          "message": {"type": "string", "description": "Reminder text to post in this channel when due",
                      "maxLength": MAX_REMINDER_MESSAGE},
          "recurrence": recurrence_schema()},
         remind, external_effect=True, uses_session=True, available_properties=reminder_properties, required_cog="Reminders",
         optional_arguments=("recurrence",), retry_key=reminder_retry_key),
    Tool("readme", "Retrieves Karn's README for general documentation and broader feature explanations.",
         {}, readme),
    Tool("configure_response", "Adjusts reasoning effort or verbosity for the next turn of the current invocation.",
         {"reasoning_effort": {"type": ["string", "null"], "enum": [*ADAPTIVE_REASONING_LEVELS, None],
                               "description": "Higher reasoning effort, or null to keep the current effort"},
          "verbosity": {"type": ["string", "null"], "enum": [*VERBOSITY_LEVELS, None],
                         "description": "Desired verbosity, or null to keep the current verbosity"},
          "reason": {"type": "string", "enum": list(CONFIGURATION_REASONS),
                     "description": "Brief category for why this change would materially help"}},
         configure_response, uses_session=True, available_properties=configuration_properties),
    STYLIZE_TOOL,
)
