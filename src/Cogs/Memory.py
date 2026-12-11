from argparse import ArgumentParser, ArgumentError
from asyncio import CancelledError
from contextlib import suppress
from logging import getLogger
from shlex import split
from time import monotonic

from discord import AllowedMentions
from discord.ext import tasks
from discord.ext.commands import Cog, hybrid_command
from discord.utils import escape_markdown, escape_mentions

from src.LLM.discord_access import DiscordInvocation, DiscordReadError
from src.memory import DEFAULT_PAGE, DISCLOSURES, SCOPES, MemoryOperationError, check_memory_results, memory_access, prepare_memory
from src.memory_embeddings import BACKFILL_INTERVAL_SECONDS
from src.utils import package_message


logger = getLogger("discord.karn.memory")
MEMORY_HELP = """Lists, searches, and manages persistent memories. You can also ask Karn to remember, recall, correct, or forget something in conversation.

**Syntax**
`$memory list [scope] [--limit N] [--offset N]`
`$memory search [scope] [--limit N] [--offset N] -- search terms`
`$memory show ID`
`$memory add [scope] [--disclosure POLICY] [--expires TIMESTAMP] -- memory text`
`$memory edit ID REVISION [--disclosure POLICY] [--expires TIMESTAMP | --clear-expiration] [-- replacement text]`
`$memory delete ID REVISION`

Scope is user, channel, guild, or global. Personal memories default to public disclosure, which lets Karn recall them for their
owner across conversations. Choose private for DM-only access or guild for access in one server. A guild-disclosed memory needs a
source channel the whole server can read. Channel changes require Manage Channels. Guild changes require Manage Server. Global
changes require the application owner.
Use a future ISO 8601 timestamp with a time zone for expiration. Use the current revision shown by list or show for edits and deletes.
The slash command accepts the same request text."""


class MemorySyntax(ArgumentParser):
    def error(self, _message):
        raise MemoryOperationError("INVALID_ARGUMENT", "Use `$help memory` for memory syntax.")


def memory_parser():
    parser = MemorySyntax(prog="memory", add_help=False, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("list", "search", "show", "add", "edit", "delete"):
        options = actions.add_parser(action, add_help=False, allow_abbrev=False)
        if action in ("list", "search", "add"):
            options.add_argument("scope", choices=SCOPES, nargs="?", default="user" if action == "add" else None)
        if action in ("list", "search"):
            options.add_argument("--limit", type=int)
            options.add_argument("--offset", type=int)
        if action in ("show", "edit", "delete"):
            options.add_argument("value", metavar="ID")
        if action in ("edit", "delete"):
            options.add_argument("expected_revision", metavar="REVISION", type=int)
        if action in ("add", "edit"):
            options.add_argument("--disclosure", choices=DISCLOSURES)
            expiry = options.add_mutually_exclusive_group()
            expiry.add_argument("--expires", dest="expires_at")
            if action == "edit":
                expiry.add_argument("--clear-expiration", action="store_true")
    return parser


PARSER = memory_parser()


def command_arguments(request):
    head, delimiter, text = request.partition(" -- ")
    try:
        arguments = vars(PARSER.parse_args(split(head or "list")))
    except (ValueError, ArgumentError):
        raise MemoryOperationError("INVALID_ARGUMENT", "Use `$help memory` for memory syntax.") from None
    action = arguments.pop("action")
    if action in ("search", "add") and not text.strip():
        raise MemoryOperationError("INVALID_ARGUMENT", "Supply the text after a spaced `--`. Use `$help memory` for syntax.")
    if action in ("search", "add") or (action == "edit" and delimiter):
        arguments["query" if action == "search" else "content"] = text
    elif delimiter:
        raise MemoryOperationError("INVALID_ARGUMENT", "This memory action takes no text after `--`.")
    return action, arguments


def display_row(row, *, full=False):
    title = f"**Memory #{row.id}** · {row.scope} · {row.disclosure} · revision {row.revision}"
    if row.expires_at:
        title += f" · expires {row.summary()['expires_at']}"
    body = row.content if full or len(row.content) <= 180 else row.content[:179] + "…"
    return f"{title}\n{escape_mentions(escape_markdown(body))}"


class Memory(Cog):
    def __init__(self, service, discord_settings, maintenance=None, recovery=None):
        self.service = service
        self.discord_settings = discord_settings
        self.maintenance = maintenance
        self.recovery = recovery

    async def cog_load(self):
        if self.service.embeddings is not None and self.service.embeddings.enabled:
            self.backfill_embeddings.start()
        if self.maintenance is not None and self.maintenance.settings.enabled:
            self.maintenance_analysis.change_interval(seconds=self.maintenance.settings.interval)
            self.maintenance_analysis.start()
        if self.recovery is not None:
            self.purge_recovery.start()

    async def cog_unload(self):
        self.backfill_embeddings.cancel()
        for loop in (self.maintenance_analysis, self.purge_recovery):
            task = loop.get_task()
            if task is not None and not task.done():
                loop.cancel()
                with suppress(CancelledError):
                    await task

    @tasks.loop(seconds=BACKFILL_INTERVAL_SECONDS)
    async def backfill_embeddings(self):
        await self.service.embeddings.backfill()

    @tasks.loop(hours=24, reconnect=False)
    async def maintenance_analysis(self):
        await self.maintenance.run()

    @maintenance_analysis.error
    async def maintenance_error(self, error):
        logger.warning("Memory maintenance task stopped with %s", type(error).__name__)

    @tasks.loop(hours=1, reconnect=False)
    async def purge_recovery(self):
        try:
            await self.recovery.cleanup()
        except MemoryOperationError as error:
            logger.warning("Memory maintenance recovery cleanup outcome=%s", error.code)

    @hybrid_command(help=MEMORY_HELP, brief="Manage persistent memories")
    async def memory(self, ctx, *, request: str = "list"):
        action, scope, row_id, result_count = None, None, None, None
        outcome = "read"
        started = monotonic()
        try:
            destination = DiscordInvocation.from_context(self.discord_settings, ctx, ctx.message, True)
            if destination is None or ctx.author.bot:
                raise MemoryOperationError("PERMISSION_DENIED", "Memory management is unavailable in this conversation.")
            action, arguments = command_arguments(request)
            if action in ("list", "search", "show"):
                access = await memory_access(destination)
                if action == "show":
                    row = await self.service.get(access, arguments["value"])
                    await check_memory_results(destination, (row,))
                    scope, row_id, result_count = row.scope, row.id, 1
                    reply = display_row(row, full=True)
                else:
                    rows = await self.service.listing(access, **arguments)
                    await check_memory_results(destination, rows)
                    scope = arguments["scope"]
                    limit = arguments["limit"] or DEFAULT_PAGE
                    result_count = min(len(rows), limit)
                    reply = "\n\n".join(display_row(row) for row in rows[:limit]) or "No matching memories in this conversation."
                    if len(rows) > limit:
                        reply += f"\n\nNext offset {result_count + (arguments['offset'] or 0)}."
                    if access.guild_id is not None and scope in (None, "user"):
                        reply += "\nManage private personal memories in a DM with Karn."
            else:
                operation = {"add": "save", "edit": "update", "delete": "delete"}[action]
                plan = await prepare_memory(self.service, destination, operation, direct=True, **arguments)
                scope = plan.scope
                access = await memory_access(destination, write=True, global_write=scope == "global")
                data, changed = await self.service.apply(access, plan)
                row_id = data.get("memory_id")
                if operation == "delete":
                    reply = f"Deleted memory #{row_id}."
                elif row_id is None:
                    reply = "Saved a private memory. Use `$memory list` in a DM with Karn to view it."
                else:
                    verb = "Saved" if operation == "save" and changed else "Updated" if changed else "Already stored"
                    reply = f"{verb} memory #{row_id} · {scope} · {data['disclosure']} · revision {data['revision']}."
                    if data["expires_at"]:
                        reply += f" Expires {data['expires_at']}."
                outcome = "applied" if changed else "unchanged"
        except (MemoryOperationError, DiscordReadError) as error:
            outcome, reply = error.code, str(error)
        finally:
            logger.info("Memory command action=%s scope=%s id=%s outcome=%s count=%s seconds=%.3f",
                        action, scope, row_id, outcome, result_count, monotonic() - started)

        await package_message(reply, ctx, multi_send=True, suppress_embeds=True, allowed_mentions=AllowedMentions.none())
