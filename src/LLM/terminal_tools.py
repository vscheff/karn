from asyncio import CancelledError
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from json import dumps
from re import error as RegexError
from time import monotonic, time
from typing import Optional

from discord import Embed
import regex

from src.LLM.confirmation import ConfirmationLimits, ConfirmationView
from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError, THREAD_TYPES
from src.LLM.discord_tools import text
from src.LLM.self_commands import AVAILABLE, route_status
from src.LLM.tools import Tool, ToolExecution, ToolResult
from src.pipeline import AGENT_DIRECT_OPERATIONS, PIPELINE_COMMANDS, parse_arguments, parse_removal_names, run_stages, \
                         shell_operators, split_command, split_pipeline, terminal_policy
from src.util_objects import TerminalResult as TR
from src.virtual_files import MAX_AGENT_FILE_BYTES, MAX_OPERATION_FILES, MAX_OPERATION_SECONDS, FileApproval, PlannedFiles, \
                              VirtualFileError, changed_files, guild_file_lock, use_planned_files, virtual_name


MAX_COMMAND_CHARS = 1400
MAX_STDIN_CHARS = 8000
MAX_STAGES = 8
MIN_MUTATION_SECONDS = 1
MAX_INVOCATION_MUTATIONS = 24
MAX_INVOCATION_WRITE_BYTES = 768 * 1024
MAX_RESULT_BYTES = 12 * 1024
MAX_INVOCATION_RESULT_BYTES = 64 * 1024


class EmptyStdin(str):
    """An empty stream counts as supplied input in the legacy handlers."""

    def __bool__(self):
        return True


@dataclass
class TerminalInvocation:
    confirmations: ConfirmationLimits
    reserved_files: tuple = ()
    confirmation_requests: int = 0
    mutation_attempts: int = 0
    write_bytes: int = 0
    result_bytes: int = 0
    result_tokens: int = 0
    denied: set = field(default_factory=set, repr=False)
    uncertain: set = field(default_factory=set, repr=False)
    # Map invalidated resources to filenames whose contents differed at revalidation.
    invalidated: dict = field(default_factory=dict, repr=False)
    outcomes: Counter = field(default_factory=Counter)

    def summary(self):
        return {"confirmation_requests": self.confirmation_requests, "mutation_attempts": self.mutation_attempts,
                "write_bytes": self.write_bytes, "outcomes": dict(self.outcomes)}


@dataclass(frozen=True)
class Operation:
    stages: tuple = field(repr=False)
    input_file: Optional[str] = None
    output_file: Optional[str] = None
    append_output: bool = False


def terminal_available(session):
    scope = session.discord
    cogs = getattr(scope.bot, "cogs", None) if scope else None
    return bool(session.terminal and scope and scope.prompted and not session.chat_completion and scope.guild
                and (scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id) ==
                    (session.user_id, session.guild_id, session.channel_id, session.message_id)
                and isinstance(cogs, Mapping) and "Terminal" in cogs
                and scope.authorized(scope.cached_channel(scope.origin.id), check_private_members=False))


def command_not_allowed():
    return VirtualFileError("COMMAND_NOT_ALLOWED", "Only enabled, reviewed virtual terminal commands can run here.")


def require_write_access(scope):
    if scope.author_is_bot:
        raise VirtualFileError("PERMISSION_DENIED", "This invocation has read-only terminal access.")


async def authorize(session):
    if not terminal_available(session):
        raise VirtualFileError("PERMISSION_DENIED", "Virtual terminal execution is unavailable in this conversation.")
    scope = session.discord
    await scope.verify_origin()
    await scope.verify_sources()
    guild = scope.guild
    channel = scope.cached_channel(scope.origin.id)
    principals = scope.principals(guild) if guild else ()
    if not scope.authorized(channel) or not principals:
        raise VirtualFileError("PERMISSION_DENIED", "Virtual terminal execution is unavailable in this conversation.")
    permission = "send_messages_in_threads" if channel.type in THREAD_TYPES else "send_messages"
    if not getattr(channel.permissions_for(principals[1]), permission):
        raise VirtualFileError("PERMISSION_DENIED", "The requester cannot use commands in this conversation.")
    return channel


def parse_operation(scope, command, stdin):
    if '\0' in command or (stdin is not None and '\0' in stdin):
        raise VirtualFileError("INVALID_COMMAND", "A terminal command must be plain text.")
    segments = split_pipeline(command)
    pipe_count = sum(operator == "|" for _, operator in shell_operators(command, redirection=True))
    if not segments or len(segments) != pipe_count + 1 or len(segments) > MAX_STAGES:
        raise VirtualFileError("INVALID_COMMAND", f"Supply a command or a pipeline of up to {MAX_STAGES} stages.")

    input_file, output_file, append = None, None, False
    stages = []
    for index, segment in enumerate(segments):
        operators = list(shell_operators(segment, redirection=True))
        end = operators[0][0] if operators else len(segment)
        stage_text = segment[:end].rstrip()
        name, arguments = split_command(stage_text)
        registered = scope.bot.get_command(name)
        if (registered is None or registered.cog is not scope.bot.get_cog("Terminal")
                or registered.parent is not None or route_status(scope, registered) != AVAILABLE
                or terminal_policy(registered.name) is None):
            raise command_not_allowed()
        name = registered.name
        stages.append((name, arguments))

        for number, (position, operator) in enumerate(operators):
            following = operators[number + 1][0] if number + 1 < len(operators) else len(segment)
            target = parse_arguments(segment[position + len(operator):following])
            if len(target) != 1:
                raise VirtualFileError("INVALID_COMMAND", "Redirection requires one virtual filename.")
            if operator == '<' and index == 0 and input_file is None and stdin is None:
                input_file = virtual_name(target[0]).lower()
            elif operator in ('>', '>>') and index == len(segments) - 1 and output_file is None:
                output_file = virtual_name(target[0]).lower()
                append = operator == '>>'
            else:
                raise VirtualFileError("UNSUPPORTED_OPERATION", "Use one input on the first stage and one output on the last stage.")

    mutators = [name for name, _ in stages if terminal_policy(name) == "write"]
    if mutators or output_file:
        require_write_access(scope)
    if (len(mutators) > 1 or (mutators and (output_file or mutators[0] != stages[-1][0]))
            or (len(stages) > 1 and any(name in AGENT_DIRECT_OPERATIONS for name, _ in stages))
            or ((input_file or stdin is not None) and stages[0][0] in AGENT_DIRECT_OPERATIONS)):
        raise VirtualFileError("UNSUPPORTED_OPERATION", "Use a final tee stage, a standalone file mutation, or one output redirection.")
    return Operation(tuple(stages), input_file, output_file, append)


async def prepare(session, operation, stdin):
    state, guild_id = session.terminal, session.guild_id
    deadline = monotonic() + min(MAX_OPERATION_SECONDS, session.remaining_seconds)
    with guild_file_lock(guild_id):
        files = PlannedFiles(guild_id, deadline=deadline, reserved=state.reserved_files)
        with use_planned_files(files):
            if operation.input_file:
                stdin = ''.join(files.read_lines(operation.input_file))

            async def dispatch(guild, name, arguments, stage_input):
                files.check_time()
                if stage_input is not None and len(stage_input) > MAX_AGENT_FILE_BYTES:
                    raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The pipeline input is too large.")
                if name in AGENT_DIRECT_OPERATIONS:
                    result = AGENT_DIRECT_OPERATIONS[name](guild, arguments)
                else:
                    stage = PIPELINE_COMMANDS[name]
                    # The allowlist contains synchronous local handlers only.
                    if stage_input == '':
                        stage_input = EmptyStdin()
                    result = stage.handler(guild, arguments, stdin=stage_input)
                files.check_time()
                return result

            result = await run_stages(guild_id, operation.stages, stdin, dispatch)
            if result.succeeded and operation.output_file:
                files.write(operation.output_file, result.stdout, append=operation.append_output)
    return files, result


def displayed_argument(value):
    return value.encode("unicode_escape").decode("ascii").replace('`', r"\x60")


def confirmation_embed(command, effects, user_id, seconds, stdin, *, previous_changes=None):
    displayed = displayed_argument(command)
    description = f"Requested by <@{user_id}>\nExpires <t:{int(time() + seconds)}:R>\n\n```text\n{displayed}\n```"
    if stdin is not None:
        description += f"\nIncludes {len(stdin):,} characters of supplied input."
    labels = []
    for effect in effects:
        action = effect.action.capitalize()
        if effect.action == "move":
            action += f" `{displayed_argument(effect.source)}` to"
        suffix = " and overwrite its contents" if effect.replaces else ""
        labels.append(f"• {action} `{displayed_argument(effect.target)}`{suffix}")
    deleted = sum(effect.action == "delete" for effect in effects)
    replaced = sum(effect.replaces or effect.action in ("overwrite", "truncate") for effect in effects)
    description += f"\nFiles deleted: **{deleted}**. Files overwritten or truncated: **{replaced}**.\n" + '\n'.join(labels)
    if len(description) > 4096:
        raise VirtualFileError("UNSUPPORTED_OPERATION", "This operation is too large to show in one confirmation. Use a smaller batch.")
    if previous_changes is None:
        return Embed(title="Confirm destructive terminal operation", description=description, color=0xB53837)

    embed = Embed(title="Confirm updated terminal operation", description=description, color=0xB53837)
    reason = "The file state changed or could not be verified after your previous confirmation."
    review = (" Your earlier approval was invalidated to prevent unintended data loss. "
              "Review the updated operation and approve it again.")
    if previous_changes:
        names = ', '.join(f"`{displayed_argument(name)}`" for name in sorted(previous_changes))
        specific_reason = f"The contents of {names} changed since your previous confirmation."
        if len(specific_reason) + len(review) <= 1024:
            reason = specific_reason
    embed.add_field(name="Why Approval Is Needed Again", value=reason + review, inline=False)
    return embed


def append_output(data, state, result):
    # Measure serialized output, including escaping, before passing data to ToolResult.
    room = min(MAX_RESULT_BYTES, MAX_INVOCATION_RESULT_BYTES - state.result_bytes) - len(dumps(data)) - 384
    truncated = False
    for name in ("stdout", "stderr"):
        value = getattr(result, name) or ""
        allowance = max(0, room // 2) if name == "stdout" and result.stderr else max(0, room)
        size = len(dumps(value)) - 2
        if size > allowance:
            end = min(len(value), allowance)
            while len(dumps(value[:end])) - 2 > allowance:
                end //= 2
            value = value[:end]
            truncated = True
            size = len(dumps(value)) - 2
        data[name] = value
        room -= size
    if truncated:
        data["truncated"] = True
    encoded = dumps(data)
    state.result_bytes += len(encoded) + 220
    state.result_tokens += get_token_len({"output": encoded})


def write_allowance(session):
    require_write_access(session.discord)
    if session.remaining_seconds < MIN_MUTATION_SECONDS:
        raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The invocation has too little active time for a file mutation.")


async def execute_command(session, execution, command, stdin, *, can_continue):
    result, state = execution.result, session.terminal
    if not state or not can_continue:
        return result.fail("EXECUTION_LIMIT_EXCEEDED", "The invocation has no continuation budget for terminal execution.")
    if (len(command) > MAX_COMMAND_CHARS or (stdin is not None and len(stdin) > MAX_STDIN_CHARS)
            or MAX_INVOCATION_RESULT_BYTES - state.result_bytes < 4096):
        return result.fail("EXECUTION_LIMIT_EXCEEDED", "The command, input, or terminal result allowance has been exceeded.")
    scope = session.discord
    metrics = execution.terminal = {}
    authority = (session.invocation_id, session.user_id, session.guild_id, session.channel_id)
    view = None
    outcome = "not_required"
    changed_contents = ()
    try:
        origin = await authorize(session)
        operation = parse_operation(scope, command, stdin)
        metrics["commands"] = [name for name, _ in operation.stages]
        files, terminal_result = await prepare(session, operation, stdin)
        effects = tuple(files.effects) if terminal_result.succeeded else ()
        targets = files.resource_keys(effects)
        destructive = any(effect.destructive for effect in effects)
        metrics["classification"] = "destructive" if destructive else "write" if effects else "read"
        metrics["exit_code"] = terminal_result.exit_code

        if files.states or files.inventory is not None:
            scope.used = True
            scope.note_channel(origin)
            scope.retrieved_data = True

        applied, failed = [], None
        if effects:
            write_allowance(session)
            if targets & state.denied:
                raise VirtualFileError("OPERATION_PREVIOUSLY_DENIED", "A previous confirmation closed without approval for these files.")
            if targets & state.uncertain:
                raise VirtualFileError("OPERATION_UNCERTAIN", "A previous attempt on these files could not be confirmed. Inspect the files first.")
            byte_count = sum(len(effect.content) for effect in effects if effect.content is not None)
            if (state.mutation_attempts + len(effects) > MAX_INVOCATION_MUTATIONS
                    or state.write_bytes + byte_count > MAX_INVOCATION_WRITE_BYTES):
                raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The invocation's mutation allowance has been used.")

            invalidated_targets = targets.intersection(state.invalidated)
            if destructive or invalidated_targets:
                seconds = session.confirmation_seconds()
                if seconds <= 0:
                    raise VirtualFileError("CONFIRMATION_LIMIT_EXCEEDED", "The invocation's confirmation allowance has been used.")
                signature = files.signature()
                previous_changes = None
                if invalidated_targets:
                    previous_changes = {name for target in invalidated_targets for name in state.invalidated[target]}
                embed = confirmation_embed(command, effects, session.user_id, seconds, stdin,
                                           previous_changes=previous_changes)
                view = ConfirmationView(user_id=session.user_id, guild_id=session.guild_id, channel_id=session.channel_id, seconds=seconds)
                state.confirmation_requests += 1
                outcome = await view.ask(session, execution.send_to_discord, embed)
                state.outcomes[outcome] += 1
                if outcome != "approved":
                    state.denied.update(targets)
                    codes = {"cancelled": "USER_DENIED_OPERATION", "expired": "CONFIRMATION_EXPIRED",
                             "delivery_failed": "CONFIRMATION_DELIVERY_FAILED", "terminated": "CONFIRMATION_TERMINATED"}
                    result.data = {"confirmation": outcome}
                    raise VirtualFileError(codes[outcome], "The confirmation closed without approval. The operation was not applied.")
                await authorize(session)
                write_allowance(session)
                with guild_file_lock(session.guild_id):
                    try:
                        revised = parse_operation(scope, command, stdin)
                        current, current_result = await prepare(session, revised, stdin)
                    except (VirtualFileError, OSError, ValueError) as error:
                        raise changed_files() from error
                    if revised != operation or not current_result.succeeded or current.signature() != signature:
                        changed_contents = tuple(name for name, contents in files.contents.items()
                                                 if name in current.contents and current.contents[name] != contents)
                        raise changed_files()
                    approval = FileApproval(current, authority)
                    applied, failed, error_type = current.commit(allow_writes=True, authority=authority, approval=approval)
            else:
                applied, failed, error_type = files.commit(allow_writes=True, authority=authority)

            state.mutation_attempts += len(applied) + bool(failed)
            state.write_bytes += sum(len(effect.content) for effect in applied if effect.content is not None)
            metrics["mutations"] = len(applied)
            if failed:
                execution.error_type = error_type
                state.uncertain.update(files.resource_keys((failed,)))
                result.side_effect = "uncertain"
                result.fail("FILE_OPERATION_FAILED", "A file operation failed. Inspect completed effects before attempting recovery.")
            elif applied:
                result.side_effect = "completed"

        data = {"exit_code": terminal_result.exit_code, "confirmation": outcome, "effects": [effect.summary() for effect in applied]}
        if failed:
            data.update(failed_effect=failed.summary(),
                        unattempted_effects=[effect.summary() for effect in effects[len(applied) + 1:]])
            terminal_result = TR(stderr="A filesystem operation did not finish.", exit_code=1)
            data["exit_code"] = None
        append_output(data, state, terminal_result)
        result.data = data
        if view:
            await view.update(embed, "Operation incomplete. Check the reported effects." if failed else "Operation completed.")
    except CancelledError:
        if view:
            state.outcomes["terminated"] += 1
            if result.side_effect == "none":
                await view.update(embed, "Invocation ended. No changes were applied.")
        raise
    except (VirtualFileError, DiscordReadError) as error:
        if outcome == "approved":
            state.invalidated.update(dict.fromkeys(targets, changed_contents))
            outcome = "invalidated"
            state.outcomes[outcome] += 1
            result.data = {"confirmation": outcome}
            if view:
                await view.update(embed, "Approval invalidated. No changes were applied.")
        state.outcomes[error.code] += 1
        result.fail(error.code, str(error))
    except (TimeoutError, RecursionError):
        result.fail("EXECUTION_LIMIT_EXCEEDED", "The terminal operation exceeded its processing limits.")
    except (ValueError, TypeError, AttributeError, IndexError, RegexError, regex.error):
        result.fail("INVALID_COMMAND", "The terminal could not parse those arguments or that input.")
    except OSError:
        result.fail("RESOURCE_UNAVAILABLE", "A virtual filesystem resource could not be accessed.")
    finally:
        metrics["confirmation"] = outcome


def terminal_properties(session, properties):
    if terminal_available(session) and session.request_count < session.limits.max_requests:
        if session.discord.author_is_bot:
            command = {**properties["command"], "description": "Read-only virtual terminal command or pipeline."}
            return {**properties, "command": command}
        return properties
    return None


TERMINAL_TOOL = Tool(
    "execute_command", "Execute a reviewed virtual terminal command or pipeline in the current server.",
    {"command": text("Terminal command or pipeline using virtual filenames. Use tee -o FILE with replacement text in stdin to overwrite.",
                     MAX_COMMAND_CHARS, required=True),
     "stdin": text("Optional text input. Null uses the command's ordinary input", MAX_STDIN_CHARS)},
    execute_command, uses_session=True, available_properties=terminal_properties, deduplicate=False, required_cog="Terminal",
    verbatim_properties=("stdin",), resource_scoped_effects=True)


def _removal_names(scope, call):
    if call.name != TERMINAL_TOOL.name:
        return ()
    try:
        arguments = TERMINAL_TOOL.parse_arguments(call.arguments)
        if split_command(arguments["command"])[0] != "rm":
            return ()
        operation = parse_operation(scope, **arguments)
        name, raw_names = operation.stages[0]
        if name != "rm":
            return ()
        names = parse_removal_names(raw_names)
        return names if len(names) <= MAX_OPERATION_FILES else ()
    except (ValueError, VirtualFileError):
        return ()


def _combine_removals(calls, filenames):
    first = calls[0]
    if len(calls) == 1:
        return first, ()
    command = "rm " + " ".join(filenames)
    return replace(first, arguments=dumps({"command": command, "stdin": None})), calls[1:]


def group_removal_calls(session, calls):
    """Group consecutive standalone removals without reordering the model's calls."""
    if (len(calls) < 2 or not terminal_available(session)
            or not any(tool is TERMINAL_TOOL for tool in session.tools)):
        yield from ((call, ()) for call in calls)
        return

    pending, filenames = [], []
    for call in calls:
        names = _removal_names(session.discord, call)
        if pending and (not names or len(filenames) + len(names) > MAX_OPERATION_FILES):
            yield _combine_removals(pending, filenames)
            pending, filenames = [], []
        if names:
            pending.append(call)
            filenames.extend(names)
        else:
            yield call, ()
    if pending:
        yield _combine_removals(pending, filenames)


def grouped_removal_results(session, send, batch, calls, result):
    """Acknowledge every original call while reporting file effects only once."""
    data = {"batch_call_id": batch.call_id}
    if isinstance(result.data, dict):
        data.update((key, result.data[key]) for key in ("exit_code", "confirmation") if key in result.data)
    acknowledgment = ToolResult(success=result.success, data=data, error=result.error)
    encoded = acknowledgment.to_json()
    session.terminal.result_bytes += len(calls) * len(encoded)
    session.terminal.result_tokens += len(calls) * get_token_len({"output": encoded})
    for call in calls:
        session.tool_history.append(ToolExecution(call.name, send, result=acknowledgment,
                                                  terminal={"commands": ["rm"], "grouped": True}))
        yield call.call_id, acknowledgment
