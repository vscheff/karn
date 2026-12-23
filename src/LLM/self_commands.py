from dataclasses import dataclass, field
from inspect import getclosurevars, unwrap
from typing import Optional

from discord import Object, app_commands
from discord.ext import commands

from src.help_command import command_documentation
from src.pipeline import PIPELINE_COMMANDS, terminal_policy


AVAILABLE = "available"
UNAVAILABLE = "unavailable"
UNKNOWN = "unknown"
REGISTERED = "registered"


def app_check_code(factory):
    # Creating a stock check exposes its predicate without calling it.
    async def callback():
        pass

    return factory()(callback).__discord_app_commands_checks__[0].__code__


STOCK_CHECKS = {
    unwrap(factory().predicate).__code__: kind for factory, kind in (
        (commands.guild_only, "guild"), (commands.dm_only, "dm"), (commands.is_owner, "owner"),
        (commands.has_permissions, "user_channel"), (commands.has_guild_permissions, "user_guild"),
        (commands.bot_has_permissions, "bot_channel"), (commands.bot_has_guild_permissions, "bot_guild"),
        (commands.is_nsfw, "nsfw"),
    )
}
STOCK_CHECKS.update({app_check_code(app_commands.checks.has_permissions): "user_channel",
                     app_check_code(app_commands.checks.bot_has_permissions): "bot_channel"})


def command_prefixes(bot):
    prefixes = bot.command_prefix
    if isinstance(prefixes, str):
        return [prefixes]
    if isinstance(prefixes, (tuple, list)) and all(isinstance(prefix, str) for prefix in prefixes):
        return list(dict.fromkeys(prefixes))
    # A callable prefix can depend on user input or run application code.
    return None


def command_ancestors(cmd):
    while cmd is not None:
        yield cmd
        cmd = cmd.parent if hasattr(cmd, "parent") else None


def permission_status(scope, kind, required):
    channel = scope.cached_channel(scope.origin.id)
    guild = scope.guild
    user_check = kind.startswith("user")
    guild_check = kind.endswith("guild")
    if not scope.authorized(channel):
        return None if user_check else UNKNOWN

    if guild is None:
        if guild_check:
            return None if user_check else UNAVAILABLE
        permissions = channel.permissions_for(channel.recipient if user_check else scope.bot.user)
        matched = all(getattr(permissions, name) == value for name, value in required.items())
        return AVAILABLE if matched else None if user_check else UNAVAILABLE

    bot, requester = scope.principals(guild)
    member = requester if user_check else bot
    permissions = member.guild_permissions if guild_check else channel.permissions_for(member)
    if any(getattr(permissions, name) != value for name, value in required.items()):
        return None if user_check else UNAVAILABLE
    if user_check:
        # Avoid publishing privileged help in a conversation with unverified audience access.
        if not all(required.values()):
            return None
        if guild_check:
            default = guild.default_role.permissions
            if not default.administrator and not all(getattr(default, name) for name in required):
                return None
        elif not scope.audience_has(guild, scope.permission_channel(channel), required):
            return None
    return AVAILABLE


def check_status(scope, check):
    try:
        predicate = unwrap(check)
    except ValueError:
        return UNKNOWN
    kind = STOCK_CHECKS.get(getattr(predicate, "__code__", None))
    in_guild = scope.guild_id is not None
    if kind == "guild":
        return AVAILABLE if in_guild else UNAVAILABLE
    if kind == "dm":
        return UNAVAILABLE if in_guild else AVAILABLE
    if kind == "owner":
        owners = getattr(scope.bot, "owner_ids", None) or ()
        owner = scope.user_id == getattr(scope.bot, "owner_id", None) or scope.user_id in owners
        return AVAILABLE if owner and not in_guild and scope.authorized(scope.origin) else None
    if kind == "nsfw":
        channel = scope.cached_channel(scope.origin.id)
        return AVAILABLE if not in_guild or (channel and channel.is_nsfw()) else UNAVAILABLE
    if kind is not None:
        return permission_status(scope, kind, getclosurevars(predicate).nonlocals["perms"])
    return UNKNOWN


def custom_check(binding, name, default=None):
    method = getattr(binding, name, None)
    return method is not None and getattr(method, "__func__", method) is not default


def route_status(scope, cmd):
    nodes = tuple(command_ancestors(cmd))
    if any(getattr(node, "hidden", False) or node.extras.get("hidden") for node in nodes):
        return None

    prefix = isinstance(cmd, commands.Command)
    binding = cmd.cog if prefix else getattr(cmd, "binding", None)
    if binding is None and isinstance(cmd, app_commands.ContextMenu):
        binding = getattr(cmd.callback, "__self__", None)
    if prefix:
        unknown = (bool(scope.bot._checks or scope.bot._check_once)
                   or custom_check(binding, "cog_check", commands.Cog.cog_check))
    else:
        unknown = (custom_check(scope.bot.tree, "interaction_check", app_commands.CommandTree.interaction_check)
                   or custom_check(binding, "interaction_check", getattr(commands.Cog, "interaction_check", None))
                   or any(custom_check(node, "interaction_check", app_commands.Group.interaction_check)
                          for node in nodes if isinstance(node, app_commands.Group)))

    in_guild = scope.guild_id is not None
    unavailable = any(not getattr(node, "enabled", True) for node in nodes)
    for node in nodes:
        for check in getattr(node, "checks", ()):
            status = check_status(scope, check)
            if status is None:
                return None
            unavailable |= status == UNAVAILABLE
            unknown |= status == UNKNOWN
        if not prefix:
            context = getattr(node, "allowed_contexts", None)
            unavailable |= (context.guild is False if in_guild else context.dm_channel is False) if context else False
            unavailable |= bool(not in_guild and getattr(node, "guild_only", False) and not context)
            if (permissions := getattr(node, "default_permissions", None)) is not None:
                required = {name: True for name, value in permissions if value} or {"administrator": True}
                if permission_status(scope, "user_guild", required) is None:
                    return None

    # An unclassified check may guard a privileged command. Operators can explicitly
    # allow public discovery of its documentation without marking it runnable.
    if unknown and not cmd.extras.get("public_help"):
        return None
    if unavailable:
        return UNAVAILABLE
    if unknown:
        return UNKNOWN
    if not prefix:
        # The local tree confirms registration. Discord can apply its own command permissions.
        return REGISTERED
    # Prefix callbacks can have extra DM requirements.
    return AVAILABLE if in_guild else UNKNOWN


@dataclass(frozen=True)
class DiscoveredCommand:
    summary: dict
    prefix_command: Optional[commands.Command] = field(default=None, repr=False)
    app_command: object = field(default=None, repr=False)

    def help(self):
        command = self.prefix_command
        body = command_documentation(command) if command else None
        app_help = command_documentation(self.app_command) if self.app_command else None
        if not body and app_help not in (None, "…", "..."):
            body = app_help
        options = []
        if self.app_command:
            options = [{"name": param.name, "required": param.required, "description": param.description}
                       for param in getattr(self.app_command, "parameters", ())]
        return {**self.summary, "usage": command.usage if command else None,
                "prefix_parameters": [{"name": name, "required": param.required}
                                      for name, param in command.clean_params.items()] if command else [],
                "slash_options": options, "help": body, "help_available": bool(body)}


def describe_command(scope, prefix, app, pipeline_name=None, *, terminal_execution=False):
    prefix_status = route_status(scope, prefix) if prefix else None
    if prefix and prefix_status is None:
        # A hybrid command or pipeline mapping must not disclose a hidden prefix command.
        return None
    app_status = route_status(scope, app) if app else None
    if app and (wrapped := getattr(app, "wrapped", None)) and not prefix:
        wrapped_status = route_status(scope, wrapped)
        app_status = None if wrapped_status is None else UNAVAILABLE if wrapped_status == UNAVAILABLE else app_status
    if app_status is not None and prefix and any(not node.enabled for node in command_ancestors(prefix)):
        app_status = UNAVAILABLE

    invocations = {}
    prefix = prefix if prefix_status is not None else None
    app = app if app_status is not None else None
    source = prefix or app
    name = getattr(source, "qualified_name", source.name) if source else pipeline_name
    if not source and not pipeline_name:
        return None

    if prefix:
        prefixes = command_prefixes(scope.bot)
        invocations["prefix"] = {"availability": prefix_status, "names": [p + name for p in prefixes] if prefixes else None}
    if app:
        context_menu = isinstance(app, app_commands.ContextMenu)
        kind = "context_menu" if context_menu else "slash"
        invocations[kind] = {"availability": app_status, "names": [app.name if context_menu else '/' + app.qualified_name]}
        if isinstance(app, app_commands.Group):
            invocations[kind]["requires_subcommand"] = True
        if context_menu:
            invocations[kind]["target"] = app.type.name
    if pipeline_name:
        pipeline = PIPELINE_COMMANDS[pipeline_name]
        status = AVAILABLE
        if scope.guild_id is None:
            status = {"guild_only": UNAVAILABLE, "stdin_only": "requires_stdin", "allowed": AVAILABLE}[pipeline.dm_support]
        invocations["pipeline"] = {"availability": status, "names": [pipeline_name],
                                   "accepts_stdin": pipeline.accepts_stdin, "dm_support": pipeline.dm_support}

    binding = prefix.cog if prefix else getattr(app, "binding", None)
    if binding is None and isinstance(app, app_commands.ContextMenu):
        binding = getattr(app.callback, "__self__", None)
    category = getattr(binding, "qualified_name", "Miscellaneous") if not pipeline_name else "Terminal"
    command_type = "terminal" if category == "Terminal" else "context_menu" if "context_menu" in invocations else "discord"
    description = prefix.brief if prefix else None
    if not description and app:
        description = app.extras.get("brief") or getattr(app, "description", None)
    if description in ("...", "…"):
        description = None
    identifier_type = next(iter(invocations))
    policy = terminal_policy(prefix.name) if category == "Terminal" and prefix and not prefix.parent else None
    return DiscoveredCommand(
        {"id": f"{identifier_type}:{name}", "name": name, "aliases": list(prefix.aliases) if prefix else [],
         "category": category, "command_type": command_type, "brief": description, "invocations": invocations,
         "agent_terminal_policy": policy or "unavailable",
         "agent_terminal_available": bool(policy and terminal_execution and prefix_status == AVAILABLE
                                          and (policy == "read" or not scope.author_is_bot))},
        prefix, app)


def application_commands(scope):
    tree = scope.bot.tree
    registered = {}
    for target in [None, Object(id=scope.guild_id)] if scope.guild is not None else [None]:
        for cmd in tree.get_commands(guild=target):
            registered[(getattr(cmd, "type", None), cmd.name)] = cmd
    for cmd in registered.values():
        yield cmd
        if isinstance(cmd, app_commands.Group):
            yield from cmd.walk_commands()


def discover_commands(scope, *, terminal_execution=False):
    prefixes = list(scope.bot.walk_commands())
    prefix_apps = {id(cmd.app_command): cmd for cmd in prefixes if getattr(cmd, "app_command", None)}
    apps_by_prefix = {}
    other_apps = []
    for cmd in application_commands(scope):
        linked = prefix_apps.get(id(cmd))
        if linked is None and (name := cmd.extras.get("prefix_equivalent")):
            linked = scope.bot.get_command(name)
        if linked is None:
            other_apps.append(cmd)
        else:
            apps_by_prefix[linked] = cmd

    entries = []
    terminal_names = set()
    for cmd in prefixes:
        pipeline_name = None
        if (cmd.cog and cmd.cog.qualified_name == "Terminal" and cmd.parent is None and cmd.name in PIPELINE_COMMANDS):
            pipeline_name = cmd.name
            terminal_names.add(cmd.name)
        entries.append(describe_command(scope, cmd, apps_by_prefix.get(cmd), pipeline_name,
                                        terminal_execution=terminal_execution))
    entries.extend(describe_command(scope, None, cmd) for cmd in other_apps)
    entries.extend(describe_command(scope, None, None, name) for name in PIPELINE_COMMANDS if name not in terminal_names)
    return sorted((entry for entry in entries if entry), key=lambda entry: (entry.summary["name"].casefold(), entry.summary["id"]))


def matching_commands(scope, entries, name):
    name = ' '.join(name.split())
    match_type = None
    for prefix in sorted(command_prefixes(scope.bot) or (), key=len, reverse=True):
        if prefix and name.startswith(prefix):
            name, match_type = name[len(prefix):].strip(), "prefix"
            break
    if match_type is None and name.startswith('/'):
        name, match_type = name[1:].strip(), "slash"
    registered = scope.bot.get_command(name) if match_type != "slash" else None
    if registered is not None and len(registered.qualified_name.split()) != len(name.split()):
        registered = None
    key = name.casefold()
    for entry in entries:
        summary = entry.summary
        if match_type == "prefix":
            if registered is not None and registered is entry.prefix_command:
                yield entry
        elif match_type == "slash":
            if entry.app_command and "slash" in summary["invocations"] and entry.app_command.qualified_name.casefold() == key:
                yield entry
        elif (summary["name"].casefold() == key or summary["id"].casefold() == key
              or (registered is not None and registered is entry.prefix_command)
              or (entry.prefix_command and (entry.prefix_command.name.casefold() == key
                                            or any(alias.casefold() == key for alias in summary["aliases"])))
              or (entry.app_command and entry.app_command.name.casefold() == key)):
            yield entry
