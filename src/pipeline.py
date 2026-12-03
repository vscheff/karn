from dataclasses import dataclass
from functools import partial
import shlex
from typing import Callable

from discord.utils import maybe_coroutine

from src.functions.diff import diff
from src.functions.dig import dig
from src.functions.find import find
from src.functions.terminal import *
from src.response_strings import NO_DM_SUPPORT
from src.util_objects import TerminalResult as TR
from src.virtual_files import MAX_OPERATION_FILES, VirtualFileError, virtual_name

async def run_pipeline(ctx, pipeline):
    try:
        segments = [i.strip() for i in split_pipeline(pipeline) if i.strip()]
    except ValueError as e:
        return TR(stderr=f"shell: {e}", exit_code=1)

    if not segments:
        return TR(stderr="No command provided.", exit_code=2)

    guild_id = None if ctx.guild is None else ctx.guild.id
    return await run_stages(guild_id, [split_command(segment) for segment in segments], '', process_command)


async def run_stages(guild_id, stages, stdin, dispatch):
    result = TR(stderr="No command provided.", exit_code=2)
    for command_name, raw_arguments in stages:
        if not command_name:
            continue
        result = await dispatch(guild_id, command_name, raw_arguments, stdin)
        if not result.succeeded:
            return result
        stdin = result.stdout
    return result

def split_pipeline(command):
    segments = []
    start = 0
    for index, operator in shell_operators(command):
        if segment := command[start:index].strip():
            segments.append(segment)
        start = index + len(operator)
    if segment := command[start:].strip():
        segments.append(segment)
    return segments


def shell_operators(command, *, redirection=False):
    """Locate standalone operators outside quotes, preserving the original argument text."""
    quote = None
    escaped = False

    for index, char in enumerate(command):
        if escaped:
            escaped = False
            continue
        if char == '\\':
            escaped = True
            continue
        if char in {'\'', '"'}:
            if quote is None:
                quote = char
            elif quote == char:
                quote = None
            continue

        if quote is not None or index == 0 or not command[index - 1].isspace():
            continue
        if char == '|' or redirection and char in '<>':
            operator = '>>' if redirection and command[index:index + 2] == '>>' else char
            end = index + len(operator)
            if (end == len(command) and redirection) or (end < len(command) and command[end].isspace()):
                yield index, operator

def split_command(segment):
    command_name, separator, raw_arguments = segment.strip().partition(' ')

    return command_name.lower().lstrip('$'), raw_arguments if separator else ''

def split_first_argument(raw_arguments):
    first, separator, remainder = raw_arguments.strip().partition(' ')

    return first, remainder if separator else ''

def parse_arguments(raw_arguments):
    return shlex.split(raw_arguments)

@dataclass(frozen=True)
class PipelineCommand:
    handler: Callable
    dm_support: str
    accepts_stdin: bool = True
    agent_effect: str = ""


async def pipe_dig(_guild_id, raw_arguments, *, stdin):
    try:
        arguments = shlex.split(raw_arguments)
    except ValueError as error:
        return TR(stderr=f"shell: {error}", exit_code=1)
    if not arguments:
        return TR(stderr="usage: `dig [@DNS] [flags] [options] <domain> [record_type]`", exit_code=1)
    return await dig(' '.join(arguments))


def pipe_echo(_guild_id, raw_arguments, *, stdin):
    return TR(stdout=raw_arguments, exit_code=0)


def pipe_find(guild_id, raw_arguments, *, stdin):
    return find(guild_id, raw_arguments)


def pipe_ls(guild_id, _raw_arguments, *, stdin):
    return ls(guild_id, stdin=stdin)


PIPELINE_COMMANDS = {
    "cat": PipelineCommand(cat, "stdin_only", agent_effect="read"),
    "diff": PipelineCommand(diff, "stdin_only", agent_effect="read"),
    "dig": PipelineCommand(pipe_dig, "allowed", accepts_stdin=False),
    "echo": PipelineCommand(pipe_echo, "allowed", accepts_stdin=False, agent_effect="read"),
    "find": PipelineCommand(pipe_find, "guild_only", accepts_stdin=False, agent_effect="read"),
    "grep": PipelineCommand(grep, "stdin_only", agent_effect="read"),
    "head": PipelineCommand(partial(get_lines, reverse=False), "stdin_only", agent_effect="read"),
    "ls": PipelineCommand(pipe_ls, "guild_only", accepts_stdin=False, agent_effect="read"),
    "nl": PipelineCommand(nl, "stdin_only", agent_effect="read"),
    "sort": PipelineCommand(sort, "stdin_only", agent_effect="read"),
    "tail": PipelineCommand(partial(get_lines, reverse=True), "stdin_only", agent_effect="read"),
    "uniq": PipelineCommand(uniq, "stdin_only", agent_effect="read"),
    "tee": PipelineCommand(tee, "guild_only", agent_effect="write"),
    "wc": PipelineCommand(wc, "guild_only", agent_effect="read"),
}


def parse_removal_names(arguments):
    try:
        return tuple(virtual_name(name) for name in parse_arguments(arguments))
    except VirtualFileError as error:
        raise VirtualFileError(error.code, f"{error} Use a space-separated filename list, as in `rm file_one file_two`.") from error


def remove_files(guild_id, arguments):
    names = parse_removal_names(arguments)
    if not names or len(names) > MAX_OPERATION_FILES:
        return TR(stderr=f"Supply between 1 and {MAX_OPERATION_FILES} virtual filenames.", exit_code=1)
    confirmations = []
    for name in names:
        result = rm(guild_id, name)
        if not result.succeeded:
            return result
        confirmations.append(result.stdout)
    return TR(stdout="\n".join(confirmations))


AGENT_DIRECT_OPERATIONS = {"cp": cp, "mv": mv, "rm": remove_files}


def terminal_policy(name):
    if name in AGENT_DIRECT_OPERATIONS:
        return "write"
    stage = PIPELINE_COMMANDS.get(name)
    return stage.agent_effect if stage and stage.agent_effect else None


async def process_command(guild_id, command_name, raw_arguments, stdin):
    command = PIPELINE_COMMANDS.get(command_name)
    if command is None:
        return TR(stderr=f"`{command_name}` does not have pipeline support.", exit_code=2)
    if guild_id is None and (command.dm_support == "guild_only" or (command.dm_support == "stdin_only" and not stdin)):
        return TR(stderr=NO_DM_SUPPORT, exit_code=1)
    return await maybe_coroutine(command.handler, guild_id, raw_arguments, stdin=stdin)
