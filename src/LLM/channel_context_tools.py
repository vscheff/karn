from dataclasses import dataclass, field
from functools import partial
from io import BytesIO
from json import dumps

from discord import ChannelType, Embed, File
from mysql.connector.errors import Error as DatabaseError

from src.channel_instructions import Change, ChannelInstructions, InstructionError, MAX_INSTRUCTION_CHARS
from src.LLM.confirmation import ConfirmationLimits, ConfirmationView
from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError, MESSAGE_TYPES, THREAD_TYPES, unavailable
from src.LLM.discord_tools import integer, text
from src.LLM.self_commands import AVAILABLE, UNKNOWN, route_status
from src.LLM.tools import MAX_TOOL_RESULT_CHARS, Tool


@dataclass
class ChannelContextInvocation:
    store: ChannelInstructions
    request: str = field(repr=False)
    confirmations: ConfirmationLimits
    snapshot: tuple | None = field(default=None, repr=False)
    confirmation_requests: int = 0
    closed: bool = False


def command_available(scope, operation):
    # Edits and removals require the same access as replacing the list.
    name = "set" if operation in ("edit", "remove") else operation
    lookup = getattr(scope.bot, "get_command", None)
    command = lookup(f"context {name}") if lookup else None
    if not command:
        return False
    status = route_status(scope, command)
    # Discovery marks even unrestricted prefix commands in DMs as unknown.
    return status == AVAILABLE or (scope.guild_id is None and status == UNKNOWN and not command.extras.get("public_help"))


def available(session, properties):
    scope = session.discord
    if (not session.channel_context or session.chat_completion or session.scheduled or session.engaged
            or not scope or not scope.prompted or scope.scheduled or scope.author_is_bot
            or (session.user_id, session.guild_id, session.channel_id, session.message_id) !=
               (scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id)):
        return None
    channel = scope.cached_channel(session.channel_id)
    if not scope.authorized(channel, check_private_members=False) or not command_available(scope, "view"):
        return None
    if scope.guild_id is not None:
        if channel.type not in MESSAGE_TYPES:
            return None
        permission = "send_messages_in_threads" if channel.type in THREAD_TYPES else "send_messages"
        if not all(getattr(channel.permissions_for(member), permission) for member in scope.principals(scope.guild)):
            return None
    elif channel.type != ChannelType.private:
        return None
    return properties


def update_properties(session, properties):
    if available(session, properties) is None or session.channel_context.closed or session.confirmation_seconds() <= 0:
        return None
    operation = properties["operation"]
    allowed = [name for name in operation["enum"] if command_available(session.discord, name)]
    if allowed:
        return {**properties, "operation": {**operation, "enum": allowed}}


async def authorize(session, operation="view"):
    if available(session, {}) is None:
        raise unavailable()
    scope = session.discord
    scope.used = True
    if scope.sources or scope.retrieved_data:
        await scope.verify_sources()
    else:
        await scope.verify_origin()
    if available(session, {}) is None or not command_available(scope, operation):
        raise unavailable()
    scope.note_channel(scope.origin)
    scope.retrieved_data = True


async def get_channel_context(session, execution, offset, *, can_continue):
    result = execution.result
    if not can_continue:
        return result.fail("RESULT_LIMIT", "No room remains to review the channel instructions.")
    try:
        await authorize(session)
        state = session.channel_context
        items = state.store.read(session.channel_id)
    except DiscordReadError as error:
        return result.fail(error.code, str(error))
    except DatabaseError:
        return result.fail("READ_FAILED", "Could not read the channel instructions.")

    # Budget the JSON as actually serialized, including escaping and non-BMP characters.
    start = offset or 0
    if start and state.snapshot != items:
        return result.fail("STALE_CONTEXT", "Read the channel instructions again from the beginning.")
    state.snapshot = items
    rows = []
    remaining = MAX_TOOL_RESULT_CHARS - 1024
    for number, item in enumerate(items[start:], start + 1):
        row = {"number": number, "instructions": item}
        remaining -= len(dumps(row)) + 2
        if remaining < 0:
            break
        rows.append(row)
    end = start + len(rows)
    result.data = {"instructions": rows, "total": len(items), "next_offset": end if end < len(items) else None}
    session.discord.result_tokens += get_token_len({"output": result.to_json()})


def proposal(change, current, request, send):
    operation = change.operation
    title = {"set": "Replace all channel instructions", "clear": "Clear all channel instructions",
             "add": "Append a channel instruction", "edit": f"Edit channel instruction {change.number}",
             "remove": f"Remove channel instruction {change.number}"}[operation]
    details = [("Your request", request)]
    if change.number:
        details.append(("Current instruction", current[change.number - 1]))
    elif operation in ("clear", "set"):
        details.extend((f"Remove instruction {number}", item) for number, item in enumerate(current, 1))
    if change.instructions is not None:
        details.append(("New instruction", change.instructions))
    description = "Approve only if you asked for this change here. It affects future conversations."
    preview = "".join(f"\n\n**{label}**\n```\n{value}\n```" for label, value in details)
    if len((description + preview).encode("utf-16-le")) <= 8192 and all("```" not in value for _, value in details):
        description += preview
    else:
        description += "\nReview the full change in the attached file before approving."
        body = dumps(dict(details), ensure_ascii=False, indent=2)
        send = partial(send, file=File(BytesIO(body.encode()), filename="channel-instructions-change.json"))
    return Embed(title=title + "?", description=description), send


async def update_channel_context(session, execution, operation, instructions, number, request_quote, *, can_continue):
    result = execution.result
    if not can_continue:
        return result.fail("RESULT_LIMIT", "No room remains to report the change.")
    try:
        await authorize(session, operation)
        state = session.channel_context
        if not request_quote.strip() or request_quote not in state.request:
            return result.fail("REQUEST_REQUIRED", "Quote the current user's explicit request for a lasting change.")
        if state.closed:
            return result.fail("CONFIRMATION_CLOSED", "Do not retry a channel change in this invocation.")
        current = state.snapshot
        if current is None:
            return result.fail("READ_REQUIRED", "Use get_channel_context before proposing a change.")
        change = Change(operation, instructions, number)
        if change.apply(current) == current:
            return result.fail("NO_CHANGE", "The channel instructions already match.")
        seconds = session.confirmation_seconds()
        if seconds <= 0:
            return result.fail("CONFIRMATION_LIMIT_EXCEEDED", "Confirmation is unavailable. Nothing was saved.")
        embed, send = proposal(change, current, state.request, execution.send_to_discord)
        view = ConfirmationView(user_id=session.user_id, guild_id=session.guild_id, channel_id=session.channel_id, seconds=seconds)
        state.closed = True
        state.confirmation_requests += 1
        outcome = await view.ask(session, send, embed)
        result.data = {"confirmation": outcome}
        if outcome != "approved":
            return result.fail("NOT_APPROVED", "The change was not approved. Nothing was saved. Do not retry.")
        await authorize(session, operation)
        if session.remaining_seconds <= 0:
            return result.fail("EXPIRED", "Time ran out. Nothing was saved.")
        state.store.save(session.channel_id, change, expected=current)
        state.snapshot = None
        state.closed = False
        result.side_effect = "completed"
        result.data.update(operation=operation, saved=True, applies="future conversations")
    except DiscordReadError as error:
        result.fail(error.code, str(error))
    except InstructionError as error:
        result.fail("INVALID_CHANGE", str(error))
    except DatabaseError:
        result.side_effect = "uncertain"
        result.fail("SAVE_UNCONFIRMED", "Could not confirm the change. Check $context before trying again.")


CHANNEL_CONTEXT_TOOLS = (
    Tool("get_channel_context", "Read only the saved channel instructions here, in order. Read before making changes.",
         {"offset": integer("Null for the first page, otherwise the returned next_offset.", 2**31 - 1, 0)},
         get_channel_context, uses_session=True, available_properties=available, optional_arguments=("offset",)),
    Tool("update_channel_context", "Propose a persistent change here for the triggering user's approval. "
         "Only for explicit lasting requests. Preserve unrelated instructions. Never retry a declined proposal.",
         {"operation": text("Edit/remove by number, add at the end, set replaces all, clear restores defaults.", required=True,
                            choices=("edit", "remove", "add", "set", "clear")),
          "number": integer("Saved instruction number for edit/remove, otherwise null.", 2**31 - 1),
          "instructions": text("Exact new text for edit, set or add. Otherwise null.", MAX_INSTRUCTION_CHARS),
          "request_quote": text("Exact quote from the triggering request asking for this lasting change.", 4096, required=True)},
         update_channel_context, external_effect=True, uses_session=True, available_properties=update_properties,
         verbatim_properties=("instructions", "request_quote")),
)
