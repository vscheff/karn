from itertools import groupby
from re import DOTALL, error as RegexError, finditer, fullmatch, search
from time import monotonic

import regex

from src.global_vars import FILE_ROOT_DIR
from src.response_strings import NO_DM_SUPPORT
from src.utils import get_flags, get_lines_from_file
from src.util_objects import TerminalResult as TR
from src.virtual_files import MAX_OPERATION_SECONDS, PlannedFiles, VirtualFileError, guild_file_lock, terminal_files, virtual_name


DEFAULT_LINE_COUNT = 10
DEFAULT_NUMBER_FORMAT = "rn"
DEFAULT_NUMBER_WIDTH = 6
DEFAULT_NUMBER_SEP = ' '
GREP_USAGE = ("Use `$grep <filename> <pattern>`, `$grep --files [-l] <filenames...> -- <pattern>`, "
              "or `$find | grep --files-from-stdin [-l] <pattern>`.")


def cat(guild_id, arguments, stdin=None):
    flags, args = get_flags(arguments)
    response = get_lines_from_file(guild_id, None if stdin else args[0], join=False, stdin=stdin)

    if not response.succeeded:
        return response

    number_blank = 'n' in flags

    output_lines = number_lines(response.stdout, number_nonblank='b' in flags or number_blank, number_blank=number_blank, squeeze_blank='s' in flags)

    if 'E' in flags:
        output_lines = [f"{i[:-1]}$\n" if i.endswith('\n') else f"{i}$" for i in output_lines]

    output = ''.join(output_lines)

    return TR(stdout=output, formatted_output=f"```text\n{output}\n```", exit_code=0)

def cp(guild_id, arguments):
    flags, args = get_flags(arguments)
    
    if len(args) < 2:
        return TR(stderr="You must include two filenames with this command.\nUse `$help cp` for more usage information.", exit_code=1)

    source, destination = (i.lower() for i in args[:2])

    for filename in (source, destination):
        if search(r"\W", filename):
            return TR(stderr=f"Invalid filename: `{filename}`\nPlease only use word characters.", exit_code=2)
    
    files = terminal_files(guild_id, FILE_ROOT_DIR)
    with guild_file_lock(guild_id):
        if 'n' in flags and files.entry(destination).is_file():
            return TR(stderr=f"File `{destination}` already exists.", exit_code=3)
        try:
            files.copy(source, destination)
        except FileNotFoundError:
            return TR(stderr=f"No file named \"{source}\" found! Try using `$tee` first.", exit_code=4)

    return TR(stdout=f"`{destination}` succesfully created as a copy of `{source}`.", exit_code=0)

def mv(guild_id, arguments):
    flags, args = get_flags(arguments)

    if len(args) < 2:
        return TR(stderr="You must include two filenames with this command.\nUse `$help mv` for more usage information.", exit_code=1)

    source, destination = (i.lower() for i in args[:2])

    for filename in (source, destination):
        if search(r"\W", filename):
            return TR(stderr=f"Invalid filename: `{filename}`\nPlease only use word characters.", exit_code=2)
   
    files = terminal_files(guild_id, FILE_ROOT_DIR)
    with guild_file_lock(guild_id):
        if 'f' not in flags and files.entry(destination).exists():
            return TR(stderr=f"File `{destination}` already exists.", exit_code=3)
        try:
            files.move(source, destination)
        except FileNotFoundError:
            return TR(stderr=f"No file named \"{source}\" found! Try using `$tee` first.", exit_code=4)

    return TR(stdout=f"`{source}` succesfully renamed to `{destination}`.", exit_code=0)

def nl(guild_id, arguments, stdin=None):
    flags, args = get_flags(arguments, make_dic=True, shell=True)

    if len(args) < 1 and not stdin:
        return TR(stderr="You must include a filename with this command.\nUse `$help nl` for more usage information.", exit_code=1)

    response = get_lines_from_file(guild_id, None if stdin else args[0], join=False, stdin=stdin)

    if not response.succeeded:
        return response

    number_nonblank = True
    number_blank = False
    right_justified = True
    zero_padded = False
    separator = flags['s'] if 's' in flags else DEFAULT_NUMBER_SEP

    for char in flags.get('b', ''):
        match char:
            case 'a':
                number_nonblank = number_blank = True
            case 't':
                number_nonblank = True
                number_blank = False
            case 'n':
                number_nonblank = number_blank = False

    try:
        increment = int(flags.get('i', 1))
    except ValueError:
        return TR(stderr="Bad subargument given for line increment. Please only use valid integers.\n"
                         "Use `$help nl` for more information.",
                  exit_code=2)

    match flags.get('n', DEFAULT_NUMBER_FORMAT):
        case 'ln':
            right_justified = False
        case 'rn':
            right_justified = True
        case 'rz':
            zero_padded = True
        case _:
            return TR(stderr="Bad subargument given for number format. Supported options include: `ln`, `rn`, and `rz`.\n"
                             "Use `$help nl` for more information.",
                      exit_code=3)

    try:
        start = int(flags.get('v', 1))
    except ValueError:
        return TR(stderr="Bad subargument given for starting line number. Please only use valid integers.\n"
                         "Use `$help nl` for more information.",
                  exit_code=4)

    try:
        if (width := int(flags.get('w', DEFAULT_NUMBER_WIDTH))) < 0:
            raise ValueError
    except ValueError:
        return TR(stderr="Bad subargument given for number width. Please only use valid nonnegative integers.\n"
                         "Use `$help nl` for more information.",
                  exit_code=5)

    if isinstance(terminal_files(guild_id, FILE_ROOT_DIR), PlannedFiles):
        if width > 128 or len(separator) > 128 or max(abs(start), abs(increment)) > 10 ** 9:
            raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The line numbering options exceed terminal limits.")

    output_lines = number_lines(
                                response.stdout,
                                number_nonblank=number_nonblank,
                                number_blank=number_blank,
                                width=width,
                                separator=separator,
                                start=start,
                                increment=increment,
                                right_justified=right_justified,
                                zero_padded=zero_padded
                               )

    output = ''.join(output_lines)

    return TR(stdout=output, formatted_output=f"```text\n{output}\n```", exit_code=0)

def grep(guild_id, arguments, stdin=None):
    parts = (arguments or "").split(maxsplit=1)
    if parts and parts[0] in ("--files", "--files-from-stdin"):
        return _grep_file_list(guild_id, parts[0], parts[1] if len(parts) > 1 else "", stdin)

    if stdin and (pattern := _quoted_grep_pattern(arguments or "")) is not None:
        filename = None
    elif len(parts) == 2 and not parts[0].startswith("-") and (pattern := _quoted_grep_pattern(parts[1])) is not None:
        filename = parts[0]
    else:
        _, args = get_flags(arguments)
        if len(args) >= 2:
            filename = args[0]
            pattern = ' '.join(args[1:])
        elif stdin and args:
            filename = None
            pattern = args[0]
        else:
            return TR(stderr=GREP_USAGE, exit_code=1)

    response = get_lines_from_file(guild_id, filename, join=False, stdin=stdin)
    
    if not response.succeeded:
        return response

    lines = response.stdout

    expression = terminal_files(guild_id, FILE_ROOT_DIR).pattern(pattern) if lines else None
    if expression and (matches := [i for i in lines if expression.search(i)]):
        output = ''.join(matches)

        return TR(stdout=output, formatted_output=f"```text\n{output}\n```", exit_code=0)

    return TR(stderr=f"No matches found in `{'stdin' if stdin else filename}`", exit_code=3)


def _quoted_grep_pattern(pattern):
    # Recognize one complete quoted argument and keep its regex escapes verbatim.
    quoted = fullmatch(r"'(?:[^'\\]|\\.)*'" r'|"(?:[^"\\]|\\.)*"', pattern.strip(), DOTALL)
    return quoted[0][1:-1] if quoted else None


def _grep_file_list(guild_id, mode, arguments, stdin):
    if guild_id is None:
        return TR(stderr=NO_DM_SUPPORT, exit_code=1)

    option = arguments.split(maxsplit=1)
    names_only = option[:1] == ["-l"]
    if names_only:
        arguments = option[1] if len(option) > 1 else ""

    if mode == "--files":
        delimiter = search(r"\s+--(?=\s|$)", arguments)
        if delimiter is None:
            return TR(stderr=GREP_USAGE, exit_code=1)
        filenames = arguments[:delimiter.start()].split()
        pattern = arguments[delimiter.end():].lstrip()
    elif stdin is not None:
        filenames = [line.strip() for line in stdin.splitlines() if line.strip()]
        pattern = arguments
    else:
        return TR(stderr=GREP_USAGE, exit_code=1)

    if not pattern.strip():
        return TR(stderr=GREP_USAGE, exit_code=1)
    try:
        filenames = list(dict.fromkeys(virtual_name(name.removeprefix("./")) for name in filenames))
    except VirtualFileError:
        return TR(stderr="Use one virtual filename per entry, such as `notes` or `./notes`.", exit_code=1)
    if not filenames:
        return TR(stderr="No virtual files were supplied.", exit_code=3)

    files = terminal_files(guild_id, FILE_ROOT_DIR)
    if isinstance(files, PlannedFiles):
        return _grep_named_files(files, filenames, pattern, names_only)

    try:
        with guild_file_lock(guild_id):
            files = PlannedFiles(guild_id, root=FILE_ROOT_DIR, deadline=monotonic() + MAX_OPERATION_SECONDS)
            return _grep_named_files(files, filenames, pattern, names_only)
    except VirtualFileError as error:
        return TR(stderr=str(error), exit_code=2)


def _grep_named_files(files, filenames, pattern, names_only):
    quoted = _quoted_grep_pattern(pattern)
    if quoted is not None:
        pattern = quoted
    try:
        expression = files.pattern(pattern)
    except (RegexError, regex.error, OverflowError, RecursionError) as error:
        raise VirtualFileError("INVALID_COMMAND", "Invalid regular expression.") from error

    matches = []
    for checked, filename in enumerate(filenames):
        stopped = f"Search stopped at `{filename}` after checking {checked} of {len(filenames)} files."
        try:
            lines = files.read_lines(filename)
            if names_only:
                if any(expression.search(line) for line in lines):
                    matches.append(filename)
            else:
                matching_lines = [line.rstrip('\n') for line in lines if expression.search(line)]
                matches.extend(f"{filename}:{line}" for line in matching_lines)
        except VirtualFileError as error:
            raise VirtualFileError(error.code, f"{stopped} {error}") from error
        except (TimeoutError, RecursionError) as error:
            raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", f"{stopped} Pattern matching exceeded terminal limits.") from error
        except (OSError, UnicodeError) as error:
            raise VirtualFileError("RESOURCE_UNAVAILABLE", f"{stopped} The file could not be read.") from error

    if not matches:
        return TR(stderr=f"No matches found in {len(filenames)} files.", exit_code=3)

    output = '\n'.join(matches)
    return TR(stdout=output, formatted_output=f"```text\n{output}\n```")


# Used by $head and $tail
def get_lines(guild_id, filename, reverse=False, stdin=None):
    flags, files = get_flags(filename, make_dic=True)

    try:
        num_lines = int(flags.get('n', DEFAULT_LINE_COUNT))
    except ValueError:
        return TR(stderr="Bad argument, please only use valid integers.", exit_code=1)

    if not num_lines:
        return TR(stdout="", exit_code=1)

    multiple_files = len(files) > 1 
    response = []

    def get_response_line(file, lines, num_lines):
        return f"{f'\n==> {file} <==\n' if multiple_files else ''}{''.join(lines[-num_lines:] if reverse else lines[:num_lines])}\n"

    if not stdin:
        for file in files:
            try:
                lines = terminal_files(guild_id, FILE_ROOT_DIR).read_lines(file)
            except FileNotFoundError:
                response.append(f"Cannot open file `{file}`. Try using `$tee` first!\n")

                continue

            response.append(get_response_line(file, lines, num_lines))
    else:
        response.append(get_response_line("stdin", [i +'\n' for i in stdin.split('\n')], num_lines))

    output = ''.join(response).rstrip('\n')

    return TR(stdout=output, formatted_output=f"```text\n{output}\n```", exit_code=0)

def ls(guild_id, stdin=None):
	file_names = sorted(terminal_files(guild_id, FILE_ROOT_DIR).names())
	files = '\n'.join(i.replace(".txt", '') for i in file_names if i[0] != '.')
																																	
	if not files:
		return TR(stderr="No files exist in your server's directory. Try using `$tee` first!", exit_code=1)

	return TR(stdout=files, formatted_output=f"```text\n{files}\n```", exit_code=0)

def rm(guild_id, filename):
    if search(r"\W", filename):
        return TR(stderr=f"`{filename}`: No such file", exit_code=1)

    filename = filename.lower()

    try:
        terminal_files(guild_id, FILE_ROOT_DIR).remove(filename)
    except FileNotFoundError:
        return TR(stderr=f"No file named \"{filename}\" found! Try using `$tee` first.", exit_code=2)

    return TR(stdout=f"Successfully removed `{filename}`!", exit_code=0)

def sort(guild_id, args, stdin=None):
    def numeric_sort(line):
        stripped_line = line.strip()

        try:
            return 0, float(stripped_line)
        except ValueError:
            return 1, stripped_line.casefold()

    flags, args = get_flags(args)
   
    ignore_case = 'f' in flags
    key = numeric_sort if 'n' in flags else str.casefold if ignore_case else None
    response = get_lines_from_file(guild_id, None if stdin else args[0], join=False, stdin=stdin)
    
    if not response.succeeded:
        return response
    
    lines = response.stdout
    lines.sort(key=key, reverse='r' in flags)

    if 'u' in flags:
        unique_lines = []
        previous_key = object()

        for line in lines:
            if (current_key := line.casefold() if ignore_case else line) != previous_key:
                unique_lines.append(line)
                previous_key = current_key

        lines = unique_lines
    output = ''.join(lines)
    return TR(stdout=output, formatted_output=f"```text\n{output}\n```", exit_code=0)

def tee(guild_id, arguments, stdin=None):
    flags = []
    filename = None
    data_start = None

    for token in list(finditer(r"\S+", arguments)):
        value = token.group()

        if filename is None and value.startswith('-') and len(value) > 1:
            flags.extend(value[1:])
        elif filename is None:
            filename = value
            data_start = token.end()
            break

    blank_line = 'b' in flags

    if filename is None or (stdin is None and not blank_line and data_start == len(arguments)):
        return TR(stderr="Usage: `$tee [filename] [data]`", exit_code=1)

    if search(r"\W", filename):
        return TR(stderr=f"Invalid filename: `{filename}`\nPlease only use word characters.", exit_code=2)

    if stdin is not None:
        data = stdin
    elif blank_line:
        data = '\n'
    else:
        if (data := arguments[data_start:]) and data[0].isspace():
            data = data[1:]

    num_lines = len(data.split('\n'))
    filename = filename.lower()

    terminal_files(guild_id, FILE_ROOT_DIR).write(filename, f"{data}\n", append='o' not in flags)

    return TR(stdout=f"Successfully wrote {num_lines} line{'' if num_lines == 1 else 's'} into `{filename}`", exit_code=0) 

def uniq(guild_id, args, stdin=None):
    flags, args = get_flags(args)
    
    repeated_only = 'd' in flags
    unique_only = 'u' in flags
    include_count = 'c' in flags

    def include_group(count):
        nonlocal repeated_only, unique_only

        return (not (repeated_only or unique_only)) or (repeated_only and count > 1) or (unique_only and count == 1)

    response = get_lines_from_file(guild_id, None if stdin else args[0], join=False, stdin=stdin)
    
    if not response.succeeded:
        return response
    
    lines = response.stdout
    output_lines = []

    for _, group in groupby(lines, key=str.casefold if 'i' in flags else None):
        first_line = next(group)
        count = 1 + sum(1 for _ in group)

        if not include_group(count):
            continue

        prefix = f"{count:7} " if include_count else ''
        output_lines.append(f"{prefix}{first_line}")

    output = ''.join(output_lines)

    return TR(stdout=output, formatted_output=f"```text\n{output}\n```", exit_code=0)


def wc(guild_id, args, stdin=None):
    flags, files = get_flags(args)
    mode = "rb" if 'c' in flags else 'r'

    def get_response_string(flags, lines, file):
        response = ''

        if 'c' in flags:
            response += str(sum(len(line) for line in lines)) + ' '
        else:
            if not flags or 'l' in flags:
                response += str(len(lines)) + ' '

            if not flags or 'w' in flags:
                response += str(sum(len(line.split()) for line in lines)) + ' '

            if not flags or 'm' in flags:
                response += str(sum(len(line) for line in lines)) + ' '

        return response + f"{file}\n"
         
    if not stdin:
        response = ''
        
        for file in files:
            file = file.lower()

            if search(r"\W", file):
                return TR(stdout=f"`{file}`: No such file", exit_code=1)
                continue

            try:
                lines = terminal_files(guild_id, FILE_ROOT_DIR).read_lines(file, binary=mode == "rb")
            except FileNotFoundError:
                return TR(stdout=f"{file}: No such file", exit_code=1)

            response += get_response_string(flags, lines, file)
    else:
        response = get_response_string(flags, [i + '\n' for i in stdin.split('\n') if i], '')

    output = response[:-1]

    return TR(stdout=output, formatted_output=f"```text\n{output}\n```", exit_code=0)

def number_lines(
        lines,
        number_nonblank=True,
        number_blank=False,
        squeeze_blank=False,
        width=DEFAULT_NUMBER_WIDTH,
        separator=DEFAULT_NUMBER_SEP,
        start=1,
        increment=1,
        right_justified=True,
        zero_padded=False
):
    output = []
    count = start
    previous_blank = False

    for line in lines:
        is_blank = not line.strip()

        if is_blank and squeeze_blank and previous_blank:
            continue

        if (number_nonblank and not is_blank) or (number_blank and is_blank):
            output.append(f"{count:{0 if zero_padded else ''}{'>' if right_justified else '<'}{width}}{separator}{line}")
            count += increment
        else:
            output.append(line)

        previous_blank = is_blank

    return output

