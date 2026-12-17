from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from json import dumps
from os import getenv
from platform import python_version
from re import fullmatch
from typing import Callable

import discord
import openai

from src.global_vars import SEND_LINE_CHAR
from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError, unavailable
from src.LLM.discord_tools import DISCORD_TOOLS, integer, text
from src.LLM.self_commands import AVAILABLE, command_prefixes, discover_commands, matching_commands
from src.LLM.tools import MAX_TOOL_RESULT_CHARS, Tool


DEFAULT_COMMAND_LIMIT = 25
MAX_COMMAND_LIMIT = 100
RESULT_OVERHEAD = 256


def build_metadata():
    def read(name, pattern):
        value = getenv(name)
        return value if value and len(value) <= 64 and fullmatch(pattern, value) else None

    timestamp = read("KARN_BUILD_TIMESTAMP", r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})")
    if timestamp:
        try:
            timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
        except ValueError:
            timestamp = None
    return {
        "application_version": read("KARN_VERSION", r"v?\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z][0-9A-Za-z.+-]*)?"),
        "commit": read("KARN_BUILD_COMMIT", r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})"),
        "build_timestamp": timestamp,
        "release": read("KARN_RELEASE", r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}"),
    }


@dataclass
class SelfDiscovery:
    build: dict = field(repr=False)
    read_channel_settings: Callable = field(repr=False)
    result_chars: int = 0
    result_tokens: int = 0

    @property
    def remaining_result_chars(self):
        return MAX_TOOL_RESULT_CHARS - self.result_chars


def command_page(state, rows, limit, offset):
    selected = []
    remaining = state.remaining_result_chars - RESULT_OVERHEAD * 2
    for row in rows[offset:offset + limit]:
        remaining -= len(dumps(row)) + 2
        if remaining < 0:
            break
        selected.append(row)
    if not selected and offset < len(rows):
        raise DiscordReadError("RESULT_LIMIT", "No command entry fits in the remaining result budget.")
    end = offset + len(selected)
    return {"commands": selected, "returned_count": len(selected), "total_matches": len(rows),
            "next_offset": end if selected and end < len(rows) else None,
            "truncated": len(selected) < min(limit, max(0, len(rows) - offset))}


def has_terminal_tool(session):
    return any(tool.name == "execute_command" and tool.definition(session) is not None for tool in session.tools)


async def list_commands(session, query, category, command_type, limit, offset):
    query = query.casefold() if query else None
    category = category.casefold() if category else None
    rows = []
    for entry in discover_commands(session.discord, terminal_execution=has_terminal_tool(session)):
        row = entry.summary
        if category and row["category"].casefold() != category:
            continue
        if command_type and command_type != row["command_type"] and command_type not in row["invocations"]:
            continue
        if query and not any(query in text.casefold() for text in (row["name"], row["brief"] or "", *row["aliases"])):
            continue
        rows.append(row)
    return command_page(session.self_discovery, rows, limit or DEFAULT_COMMAND_LIMIT, offset or 0)


async def get_command_help(session, command):
    scope = session.discord
    entries = discover_commands(scope, terminal_execution=has_terminal_tool(session))
    matches = list(matching_commands(scope, entries, command))
    if not matches:
        raise DiscordReadError("COMMAND_NOT_FOUND", "No matching command help is available.")
    if len(matches) > 1:
        return command_page(session.self_discovery, [entry.summary for entry in matches], DEFAULT_COMMAND_LIMIT, 0)

    data = matches[0].help()
    body = data["help"]
    if body and len(dumps(data)) + RESULT_OVERHEAD > session.self_discovery.remaining_result_chars:
        data.update(help="", truncated=True)
        remaining = session.self_discovery.remaining_result_chars - len(dumps(data)) - RESULT_OVERHEAD
        lines = []
        for line in body.splitlines(keepends=True):
            remaining -= len(dumps(line)) - 2
            if remaining < 0:
                break
            lines.append(line)
        data["help"] = ''.join(lines) or None
    return data


async def get_capabilities(session, category):
    scope = session.discord
    remaining_requests = max(0, session.limits.max_requests - session.request_count)
    remaining_tools = max(0, session.limits.max_tool_calls - len(session.tool_history))
    data = {"api_mode": "chat_completions" if session.chat_completion else "responses",
            "remaining_model_requests": remaining_requests, "remaining_custom_calls": remaining_tools}
    if category in (None, "custom"):
        custom = []
        if remaining_requests and remaining_tools and not session.chat_completion:
            projected = copy(session)
            projected.request_count += 1
            discord_names = {tool.name for tool in DISCORD_TOOLS}
            for tool in session.tools:
                if tool.name in discord_names:
                    if (remaining_requests < 2
                            or not scope.authorized(scope.cached_channel(scope.origin.id), check_private_members=False)):
                        continue
                if tool.definition(projected) is not None:
                    entry = {"name": tool.name, "description": tool.description}
                    if tool.name in discord_names:
                        entry["authorization"] = "subject_to_resource_access"
                    custom.append(entry)
        data["custom_tools"] = custom
    if category in (None, "native"):
        native = []
        if session.native and remaining_requests and not session.chat_completion:
            hosted, _ = session.native.request_tools(allow_outbound=session.allow_native_search)
            for tool in hosted:
                native.append(tool["type"])
                if tool["type"] == "web_search" and "image" in tool.get("search_content_types", ()):
                    native.append("image_search")
        data["native_tools"] = native
        data["remaining_native_calls"] = session.native.remaining_calls if session.native else 0
    if category in (None, "application"):
        rows = [entry.summary for entry in discover_commands(scope)]
        data["application"] = {
            "command_count": len(rows),
            "terminal_command_count": sum(row["command_type"] == "terminal" for row in rows),
            "available_pipeline_stage_count": sum(row["invocations"].get("pipeline", {}).get("availability") == AVAILABLE
                                                 for row in rows),
            "virtual_filesystem": scope.guild_id is not None and any(row["command_type"] == "terminal" for row in rows),
            "line_response_prefix": SEND_LINE_CHAR if scope.guild_id is not None else None,
            "agent_command_execution": has_terminal_tool(session),
        }
    return data


async def get_version(session):
    build = session.self_discovery.build
    return {**build, "build_information": "deployment_metadata" if any(build.values()) else "unavailable",
            "model": session.model, "api_mode": "chat_completions" if session.chat_completion else "responses",
            "runtime": {"python": python_version(), "discord_py": discord.__version__, "openai": openai.__version__}}


async def get_server_settings(session, category):
    scope = session.discord
    data = {}
    if category in (None, "commands"):
        data["commands"] = {"prefixes": command_prefixes(scope.bot), "slash_prefix": "/",
                            "line_response_prefix": SEND_LINE_CHAR if scope.guild_id is not None else None}
    if category in (None, "channel"):
        if scope.guild_id is None:
            if category == "channel":
                raise unavailable()
            data["channel"] = None
        else:
            scope.used = True
            await scope.verify_origin()
            channel = await scope.require_channel()
            values = session.self_discovery.read_channel_settings(channel.id)
            settings = {}
            for key in ("unprompted_replies_enabled", "custom_context_configured"):
                value = values.get(key)
                settings[key] = value if type(value) is bool else None
            data["channel"] = settings
            scope.note_channel(channel)
            scope.retrieved_data = True
    return data


def discovery_properties(session, properties):
    if (session.self_discovery and session.discord and (session.discord.prompted or session.scheduled) and not session.chat_completion
            and session.request_count < session.limits.max_requests
            and len(session.tool_history) < session.limits.max_tool_calls
            and session.self_discovery.remaining_result_chars > RESULT_OVERHEAD * 2):
        return properties
    return None


def discovery_tool(name, description, properties, read):
    async def run(session, execution, *, can_continue, **arguments):
        result = execution.result
        state = session.self_discovery
        if not state or not session.discord or not (session.discord.prompted or session.scheduled) or session.chat_completion:
            return result.fail("RESOURCE_UNAVAILABLE", "Self-discovery is unavailable in this invocation.")
        if not can_continue or state.remaining_result_chars <= RESULT_OVERHEAD * 2:
            return result.fail("RESULT_LIMIT", "The remaining invocation budget cannot accommodate a discovery result.")
        try:
            data = await read(session, **arguments)
            encoded = dumps(data)
            if len(encoded) + RESULT_OVERHEAD > state.remaining_result_chars:
                raise DiscordReadError("RESULT_LIMIT", "The discovery result exceeds the remaining result budget.")
        except DiscordReadError as error:
            return result.fail(error.code, str(error))
        result.data = data
        if name == "get_command_help" and "commands" in data:
            result.fail("AMBIGUOUS_COMMAND", "Several commands match. Use a listed command ID or qualified name.")
        state.result_chars += len(encoded) + RESULT_OVERHEAD
        state.result_tokens += get_token_len({"output": encoded})

    return Tool(name, description, properties, run, uses_session=True, available_properties=discovery_properties)


SELF_TOOLS = (
    discovery_tool("list_commands", "Discover registered Discord commands and terminal pipeline stages.",
                   {"query": text("Partial name, alias, or brief description"), "category": text("Exact cog or category name"),
                    "command_type": text("Filter by command type or invocation method", 16,
                                         choices=("discord", "terminal", "prefix", "slash", "context_menu", "pipeline")),
                    "limit": integer("Results per page, or null for 25", MAX_COMMAND_LIMIT),
                    "offset": integer("Pagination offset, or null for the first page", 10_000, 0)}, list_commands),
    discovery_tool("get_command_help", "Read registered command help by qualified name, alias, or discovery ID.",
                   {"command": text("Command name, alias, or ID. A prefix or slash can disambiguate.", 150, required=True)},
                   get_command_help),
    discovery_tool("get_capabilities", "Inspect invocation tools and user-facing application features.",
                   {"category": text("Capability category, or null for all", 16, choices=("custom", "native", "application"))},
                   get_capabilities),
    discovery_tool("get_version", "Read the running model, API mode, and deployment-supplied version metadata.", {}, get_version),
    discovery_tool("get_server_settings", "Read approved command and originating channel settings.",
                   {"category": text("Setting category, or null for all", 16, choices=("commands", "channel"))},
                   get_server_settings),
)
