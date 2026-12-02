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

async def run_pipeline(ctx, pipeline):
    try:
        segments = [i.strip() for i in split_pipeline(pipeline) if i.strip()]
    except ValueError as e:
        return TR(stderr=f"shell: {e}", exit_code=1)

    if not segments:
        return TR(stderr="No command provided.", exit_code=2)

    stdin = ''

    guild_id = None if ctx.guild is None else ctx.guild.id

    for segment in segments:
        command_name, raw_arguments = split_command(segment)

        if not command_name:
            continue

        result = await process_command(guild_id, command_name, raw_arguments, stdin)

        if not result.succeeded:
            return result

        stdin = result.stdout

    return TR(stdout=stdin, formatted_output=result.formatted_output, exit_code=0)

def split_pipeline(command):
    segments = []
    current = []
    quote = None
    escaped = False

    for index, char in enumerate(command):
        if escaped:
            current.append(char)
            escaped = False
            
            continue
        
        if char == '\\':
            current.append(char)
            escaped = True
            
            continue

        if char in {'\'', '"'}:
            current.append(char)

            if quote is None:
                quote = char
            elif quote == char:
                quote = None

            continue

        previous = command[index - 1] if index > 0 else ''
        following = command[index + 1] if index + 1 < len(command) else ''

        if char == '|' and quote is None and previous.isspace() and following.isspace():
            segment = ''.join(current).strip()

            if segment:
                segments.append(segment)
            
            current = []
    
            continue

        current.append(char)
    
    if final_segment := ''.join(current).strip():
        segments.append(final_segment)

    return segments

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


def pipe_grep(guild_id, raw_arguments, *, stdin):
    if not raw_arguments:
        return TR(stderr="usage: `grep [filename] <pattern>`", exit_code=1)
    return grep(guild_id, raw_arguments, stdin=stdin)


def pipe_ls(guild_id, _raw_arguments, *, stdin):
    return ls(guild_id, stdin=stdin)


PIPELINE_COMMANDS = {
    "cat": PipelineCommand(cat, "stdin_only"),
    "diff": PipelineCommand(diff, "stdin_only"),
    "dig": PipelineCommand(pipe_dig, "allowed", accepts_stdin=False),
    "echo": PipelineCommand(pipe_echo, "allowed", accepts_stdin=False),
    "find": PipelineCommand(pipe_find, "guild_only", accepts_stdin=False),
    "grep": PipelineCommand(pipe_grep, "stdin_only"),
    "head": PipelineCommand(partial(get_lines, reverse=False), "stdin_only"),
    "ls": PipelineCommand(pipe_ls, "guild_only", accepts_stdin=False),
    "nl": PipelineCommand(nl, "stdin_only"),
    "sort": PipelineCommand(sort, "stdin_only"),
    "tail": PipelineCommand(partial(get_lines, reverse=True), "stdin_only"),
    "uniq": PipelineCommand(uniq, "stdin_only"),
    "tee": PipelineCommand(tee, "guild_only"),
    "wc": PipelineCommand(wc, "guild_only"),
}


async def process_command(guild_id, command_name, raw_arguments, stdin):
    command = PIPELINE_COMMANDS.get(command_name)
    if command is None:
        return TR(stderr=f"`{command_name}` does not have pipeline support.", exit_code=2)
    if guild_id is None and (command.dm_support == "guild_only" or (command.dm_support == "stdin_only" and not stdin)):
        return TR(stderr=NO_DM_SUPPORT, exit_code=1)
    return await maybe_coroutine(command.handler, guild_id, raw_arguments, stdin=stdin)
