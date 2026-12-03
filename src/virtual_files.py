from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO, TextIOWrapper
from os import O_RDONLY, fdopen, fstat, link, listdir, open as open_file, replace, scandir
import os
from pathlib import Path
from re import compile, fullmatch
from shutil import copyfile
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISDIR, S_ISREG
from tempfile import NamedTemporaryFile
from threading import RLock
from time import monotonic
from typing import Optional
from unicodedata import normalize

import regex

from src.global_vars import FILE_ROOT_DIR


MAX_AGENT_FILE_BYTES = 192 * 1024
MAX_AGENT_READ_BYTES = 512 * 1024
MAX_AGENT_LINES = 2500
MAX_AGENT_DIRECTORY_ENTRIES = 1000
MAX_OPERATION_SECONDS = 3
MAX_OPERATION_FILES = 8
MAX_FILENAME = 80
_LOCKS = tuple(RLock() for _ in range(64))
_FILES = ContextVar("terminal_files", default=None)


class VirtualFileError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def invalid_file():
    return VirtualFileError("INVALID_FILENAME", "Use a virtual filename containing letters, digits, or underscores.")


def virtual_name(name):
    if not isinstance(name, str) or not fullmatch(rf"\w{{1,{MAX_FILENAME}}}", name):
        raise invalid_file()
    if fullmatch(r"con|prn|aux|nul|(?:com|lpt)[1-9¹²³]", name.casefold()):
        raise invalid_file()
    return name


def resource_name(name):
    return normalize("NFC", name).casefold()


def guild_file_lock(guild_id):
    return _LOCKS[hash(guild_id) % len(_LOCKS)]


@contextmanager
def use_planned_files(files):
    token = _FILES.set(files)
    try:
        yield
    finally:
        _FILES.reset(token)


def terminal_files(guild_id, root=FILE_ROOT_DIR):
    files = _FILES.get()
    if files is None:
        return GuildFiles(guild_id, root)
    if guild_id != files.guild_id:
        raise VirtualFileError("PERMISSION_DENIED", "The virtual filesystem does not belong to this invocation.")
    return files


class GuildFiles:
    """The same local storage and locking for direct commands and agent plans."""

    def __init__(self, guild_id, root=FILE_ROOT_DIR):
        self.guild_id = guild_id
        self.directory = Path(root) / str(guild_id)

    def entry(self, name):
        return Path(f"{self.directory}/{name}.txt")

    def read_lines(self, name, *, binary=False):
        with self.entry(name).open("rb" if binary else "r") as source:
            return source.readlines()

    def names(self):
        return listdir(self.directory)

    def find_files(self):
        return [path for path in self.directory.iterdir() if path.is_file() and path.suffix == ".txt"]

    def pattern(self, pattern, flags=0):
        return compile(pattern, flags)

    def copy(self, source, destination):
        with guild_file_lock(self.guild_id):
            copyfile(self.entry(source), self.entry(destination))

    def move(self, source, destination):
        with guild_file_lock(self.guild_id):
            self.entry(source).rename(self.entry(destination))

    def remove(self, name):
        with guild_file_lock(self.guild_id):
            self.entry(name).unlink()

    def write(self, name, text, *, append):
        with guild_file_lock(self.guild_id):
            with self.entry(name).open("a" if append else "w") as target:
                target.write(text)


def stamp(stat):
    return (stat.st_dev, stat.st_ino, stat.st_mode, stat.st_nlink, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def is_reparse(stat):
    return bool(getattr(stat, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def is_regular(stat):
    return S_ISREG(stat.st_mode) and not is_reparse(stat) and stat.st_nlink == 1


def directory_identity(directory):
    try:
        state = directory.lstat()
    except OSError:
        raise VirtualFileError("RESOURCE_UNAVAILABLE", "The server's virtual filesystem is unavailable.") from None
    if not S_ISDIR(state.st_mode) or is_reparse(state):
        raise VirtualFileError("RESOURCE_UNAVAILABLE", "The server's virtual filesystem is unavailable.")
    return state.st_dev, state.st_ino


@dataclass(frozen=True)
class VirtualEntry:
    stem: str
    state: object = field(repr=False)

    def exists(self):
        return self.state is not None

    is_file = exists

    def stat(self):
        if self.state is None:
            raise FileNotFoundError
        return self.state


@dataclass(frozen=True)
class FileEffect:
    action: str
    target: str
    source: Optional[str] = None
    replaces: bool = False
    content: Optional[bytes] = field(default=None, repr=False)

    @property
    def destructive(self):
        return self.replaces or self.action in ("delete", "overwrite", "truncate")

    @property
    def resources(self):
        return (self.source, self.target) if self.action == "move" else (self.target,)

    def summary(self):
        return {"effect": self.action, "file": self.target, **({"source": self.source} if self.source else {}),
                **({"overwrites_destination": True} if self.replaces else {})}


@dataclass
class FileApproval:
    plan: object = field(repr=False)
    authority: tuple
    signature: tuple = field(init=False, repr=False)
    used: bool = field(init=False, default=False)

    def __post_init__(self):
        self.signature = self.plan.signature()

    def consume(self, plan, authority):
        if self.used or self.plan is not plan or self.authority != authority or self.signature != plan.signature():
            return False
        self.used = True
        return True


def text_bytes(text):
    raw = BytesIO()
    with TextIOWrapper(raw) as writer:
        writer.write(text)
        writer.flush()
        return raw.getvalue()


def changed_files():
    return VirtualFileError("FILESYSTEM_STATE_CHANGED", "The relevant virtual files changed. Review the current state before trying again.")


class PlannedFiles(GuildFiles):
    """Reads real files and records exact mutations without opening a write handle."""

    def __init__(self, guild_id, *, deadline, root=None, reserved=()):
        if type(guild_id) is not int or guild_id <= 0:
            raise VirtualFileError("PERMISSION_DENIED", "A server virtual filesystem is required.")
        super().__init__(guild_id, FILE_ROOT_DIR if root is None else root)
        self.deadline = deadline
        self.reserved = frozenset(reserved)
        self.identity = self.directory_identity()
        self.states = {}
        self.contents = {}
        self.inventory = None
        self.effects = []
        self.applied = False

    def directory_identity(self):
        return directory_identity(self.directory.parent), directory_identity(self.directory)

    def check_time(self):
        if monotonic() >= self.deadline:
            raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The terminal operation reached its time limit.")

    def path(self, name):
        return super().entry(virtual_name(name))

    def state(self, name):
        try:
            record = self.path(name).lstat()
        except FileNotFoundError:
            return None
        if not is_regular(record):
            raise VirtualFileError("RESOURCE_UNAVAILABLE", "A requested virtual file is unavailable.")
        return record

    def entry(self, name):
        self.check_time()
        record = self.state(name)
        key = stamp(record) if record else None
        if self.states.setdefault(name, key) != key:
            raise changed_files()
        return VirtualEntry(name, record)

    def read_bytes(self, name):
        expected = self.entry(name).stat()
        if name in self.contents:
            return self.contents[name]
        remaining = min(MAX_AGENT_FILE_BYTES, MAX_AGENT_READ_BYTES - sum(map(len, self.contents.values())))
        if expected.st_size > remaining:
            raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The virtual file exceeds the read allowance.")
        flags = O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = open_file(self.path(name), flags)
        with fdopen(fd, "rb") as source:
            opened = fstat(source.fileno())
            # Windows can report a different ctime by handle than by path.
            if not is_regular(opened) or stamp(opened)[:-1] != stamp(expected)[:-1]:
                raise changed_files()
            data = source.read(remaining + 1)
            if len(data) > remaining or stamp(fstat(source.fileno())) != stamp(opened):
                raise changed_files()
        self.contents[name] = data
        return data

    def read_lines(self, name, *, binary=False):
        with BytesIO(self.read_bytes(name)) as data:
            if binary:
                lines = data.readlines(MAX_AGENT_FILE_BYTES + 1)
            else:
                with TextIOWrapper(data) as source:
                    lines = source.readlines(MAX_AGENT_FILE_BYTES + 1)
        if len(lines) > MAX_AGENT_LINES:
            raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The virtual file contains too many lines for a terminal call.")
        return lines

    def find_files(self):
        entries = []
        with scandir(self.directory) as directory:
            for index, entry in enumerate(directory):
                self.check_time()
                if index >= MAX_AGENT_DIRECTORY_ENTRIES:
                    raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The virtual directory is too large to enumerate.")
                if not entry.name.endswith(".txt"):
                    continue
                name = entry.name[:-4]
                try:
                    virtual_name(name)
                    # Windows DirEntry.stat() does not populate the link count.
                    record = os.lstat(entry.path)
                except (FileNotFoundError, VirtualFileError):
                    continue
                if is_regular(record):
                    entries.append(VirtualEntry(name, record))
        inventory = tuple(sorted((entry.stem, stamp(entry.stat())) for entry in entries))
        if self.inventory is not None and self.inventory != inventory:
            raise changed_files()
        self.inventory = inventory
        return entries

    def names(self):
        return [f"{entry.stem}.txt" for entry in self.find_files()]

    def pattern(self, pattern, flags=0):
        compile(pattern, flags)
        compiled = regex.compile(pattern, flags)
        return BoundedPattern(compiled, self.deadline)

    def record(self, effect):
        if len(self.effects) >= MAX_OPERATION_FILES:
            raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "Use a smaller batch of virtual files.")
        names = self.resource_keys(self.effects)
        targets = self.resource_keys((effect,))
        if targets & self.reserved:
            raise VirtualFileError("COMMAND_NOT_ALLOWED", "This operation would change a bot configuration file.")
        if names & targets:
            raise VirtualFileError("UNSUPPORTED_OPERATION", "A virtual file can be modified only once in a terminal operation.")
        if effect.content is not None and len(effect.content) > MAX_AGENT_FILE_BYTES:
            raise VirtualFileError("EXECUTION_LIMIT_EXCEEDED", "The resulting file exceeds the terminal file size limit.")
        if effect.destructive:
            for name in effect.resources:
                self.read_bytes(name)
        self.effects.append(effect)

    def copy(self, source, destination):
        self.distinct(source, destination)
        data = self.read_bytes(source)
        action = "overwrite" if self.entry(destination).exists() else "create"
        self.record(FileEffect(action, destination, source=source, content=data))

    def move(self, source, destination):
        self.distinct(source, destination)
        self.entry(source).stat()
        self.record(FileEffect("move", destination, source=source, replaces=self.entry(destination).exists()))

    def remove(self, name):
        self.entry(name).stat()
        self.record(FileEffect("delete", name))

    def write(self, name, text, *, append):
        exists = self.entry(name).exists()
        data = text_bytes(text)
        if exists and append:
            self.record(FileEffect("append", name, content=self.read_bytes(name) + data))
        else:
            action = ("overwrite" if data else "truncate") if exists else "create"
            self.record(FileEffect(action, name, content=data))

    @staticmethod
    def distinct(source, destination):
        if resource_name(source) == resource_name(destination):
            raise VirtualFileError("INVALID_COMMAND", "Source and destination must be different virtual files.")

    def resource_keys(self, effects):
        keys = set()
        for effect in effects:
            for name in effect.resources:
                keys.add(resource_name(name))
                if state := self.states.get(name):
                    keys.add(state[:2])  # Device and inode identify an existing entry across aliases.
        return keys

    def signature(self):
        return (self.identity, self.states.copy(), self.inventory,
                {name: sha256(data).digest() for name, data in self.contents.items()}, tuple(self.effects))

    def commit(self, *, allow_writes, authority, approval=None):
        """Commit one reviewed plan while the same lock excludes direct terminal writers."""
        with guild_file_lock(self.guild_id):
            self.check_time()
            if self.applied:
                raise VirtualFileError("DUPLICATE_OPERATION", "This terminal plan was already attempted.")
            if any(effect.destructive for effect in self.effects):
                if approval is None or not approval.consume(self, authority):
                    raise VirtualFileError("APPROVAL_REQUIRED", "This terminal operation requires approval for this plan.")
            elif self.effects and not allow_writes:
                raise VirtualFileError("PERMISSION_DENIED", "This invocation has no permission to write virtual files.")
            if self.identity != self.directory_identity():
                raise changed_files()
            for name, expected in self.states.items():
                record = self.state(name)
                if (stamp(record) if record else None) != expected:
                    raise changed_files()
            if self.inventory is not None:
                self.find_files()

            self.applied = True
            completed = []
            for effect in self.effects:
                try:
                    self.check_time()
                    self.apply_effect(effect)
                except (OSError, VirtualFileError) as error:
                    return completed, effect, type(error).__name__
                completed.append(effect)
            return completed, None, None

    def apply_effect(self, effect):
        path = self.path(effect.target)
        if effect.action == "delete":
            path.unlink()
        elif effect.action == "move":
            source = self.path(effect.source)
            if effect.replaces:
                replace(source, path)
            else:
                # A POSIX rename could overwrite a name created after revalidation.
                link(source, path, follow_symlinks=False)
                try:
                    source.unlink()
                except OSError:
                    if path.exists() and path.samefile(source):
                        path.unlink()
                    raise
        else:
            temp_path = None
            try:
                with NamedTemporaryFile(dir=self.directory, prefix=".karn-", delete=False) as destination:
                    temp_path = Path(destination.name)
                    destination.write(effect.content)
                if effect.action == "create":
                    # Publish only if the name is still absent.
                    link(temp_path, path)
                else:
                    replace(temp_path, path)
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass


@dataclass(frozen=True)
class BoundedPattern:
    compiled: object
    deadline: float

    def search(self, text):
        return self.compiled.search(text, timeout=self.remaining_seconds())

    def fullmatch(self, text):
        return self.compiled.fullmatch(text, timeout=self.remaining_seconds())

    def remaining_seconds(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return min(remaining, 0.25)
