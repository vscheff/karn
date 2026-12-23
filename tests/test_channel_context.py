import asyncio
from json import dumps, loads
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from discord import ChannelType, Permissions
from discord.ext import commands
from mysql.connector.errors import DataError, OperationalError

from tests.test_ai_cog import PromptTestCase
from tests.test_llm_agent import call, response
from src.channel_instructions import Change, InstructionError, MAX_INSTRUCTION_CHARS, MAX_TOTAL_CHARS
from src.help_command import CustomHelpCommand
from src.LLM.channel_context_tools import CHANNEL_CONTEXT_TOOLS, ChannelContextInvocation
from src.LLM.confirmation import ConfirmationLimits
from src.LLM.discord_access import DiscordInvocation
from src.LLM.self_commands import discover_commands
from src.LLM.session import AgentSession
from src.LLM.tools import ToolCall, ToolDispatcher


class ContextCommands(PromptTestCase):
    async def asyncSetUp(self):
        self.client = commands.Bot(command_prefix="$", case_insensitive=True, intents=self.bot.intents,
                                   help_command=CustomHelpCommand())
        self.addAsyncCleanup(self.client.close)
        self.client._connection.user = self.bot_user
        await self.client.add_cog(self.cog)
        self.cursor = self.conn.cursor.return_value

    async def invoke(self, text):
        message = self.message(self.author, text)
        message._state = self.client._connection
        ctx = await self.client.get_context(message)
        ctx.send = AsyncMock()
        await ctx.command.invoke(ctx)
        self.sdk.responses.create.assert_not_called()
        return ctx.send

    async def test_bare_and_view_are_read_only_and_safe(self):
        self.cursor.fetchall.return_value = []
        send = await self.invoke("$context")
        self.assertIn("default personality", send.call_args.args[0])
        self.assertIn("$context set", send.call_args.args[0])
        self.cursor.fetchall.return_value = [("  first\n    line  ",), ("@everyone <@11>",)]
        for command in ("$context", "$context view", "$CONTEXT VIEW"):
            send = await self.invoke(command)
            self.assertIn("1\n  first\n    line  \n\nChannel instruction 2\n@everyone <@11>", send.call_args.args[0])
            self.assertEqual(send.call_args.kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.conn.commit.assert_not_called()
        self.assertTrue(all(c.args[0].startswith("SELECT") for c in self.cursor.execute.call_args_list))

    async def test_invalid_and_missing_arguments_never_write(self):
        for tail in ("unknown", "-c", "clear all", "view extra", "set", "add", "set   ", "add\n\t", "help"):
            send = await self.invoke("$context " + tail)
            self.assertIn("$context", send.call_args.args[0])
        self.conn.cursor.assert_not_called()

    async def test_set_add_clear_raw_text_and_commit_before_success(self):
        instruction = "  -c | --help\n\n    -cut here  "
        for operation in ("set", "add", "clear"):
            self.conn.reset_mock()
            async def check_commit(*args, **kwargs):
                self.conn.commit.assert_called_once()
                self.cursor.close.assert_called_once()
            with patch.object(commands.Context, "send", check_commit):
                message = self.message(self.author, "$context " + operation + ("" if operation == "clear" else " " + instruction))
                message._state = self.client._connection
                ctx = await self.client.get_context(message)
                await ctx.command.invoke(ctx)
            queries = [c.args for c in self.cursor.execute.call_args_list]
            self.assertTrue(queries[0][0].endswith("FOR UPDATE"))
            self.assertEqual(queries[0][1], [31])
            self.assertEqual(("DELETE FROM Genesis WHERE channel_id = %s", [31]) in queries, operation != "add")
            if operation != "clear":
                self.assertEqual(queries[-1], ("INSERT INTO Genesis (channel_id, content) VALUES (%s, %s)", [31, instruction]))
            else:
                self.assertEqual(len(queries), 2)
            self.conn.commit.assert_called_once()

    async def test_slash_and_discovery(self):
        group = self.client.tree.get_command("context")
        self.assertEqual({cmd.name for cmd in group.commands}, {"view", "set", "add", "clear", "help"})
        self.ctx.interaction = object()
        for name in ("add", "set"):
            command = group.get_command(name)
            option, = command.parameters
            self.assertEqual((option.name, option.required), ("instructions", True))
            await command.callback(self.cog, self.ctx, instructions="  keep indentation\n  ")
            self.assertEqual(self.cursor.execute.call_args.args[1], [31, "  keep indentation\n  "])
        self.ctx.bot = self.client
        scope = DiscordInvocation.from_context(self.cog.discord_settings, self.ctx, self.ctx.message, True)
        entries = {e.summary["name"]: e for e in discover_commands(scope)}
        self.assertEqual(set(entries["context set"].summary["invocations"]), {"prefix", "slash"})
        self.assertTrue(entries["context"].summary["invocations"]["slash"]["requires_subcommand"])
        self.assertIn("$context clear", entries["context"].help()["help"])
        self.assertFalse({"set_context", "add_context", "view_context"} & entries.keys())

    async def test_agent_tools_follow_live_registry_and_permissions(self):
        self.client.is_ready = self.bot.is_ready
        self.client.get_guild = self.bot.get_guild
        self.ctx.bot = self.client
        self.channel.permissions_for.return_value = Permissions(view_channel=True, send_messages=True)
        scope = DiscordInvocation.from_context(self.cog.discord_settings, self.ctx, self.ctx.message, True)
        state = ChannelContextInvocation(self.cog.instructions, self.ctx.message.content, ConfirmationLimits())
        session = AgentSession(11, 21, 31, 41, "gpt-6-luna", discord=scope, channel_context=state)
        for tool in CHANNEL_CONTEXT_TOOLS:
            self.assertIsNotNone(tool.definition(session))
        with patch.object(self.client.get_command("context"), "enabled", False):
            for tool in CHANNEL_CONTEXT_TOOLS:
                self.assertIsNone(tool.definition(session))

    async def test_length_limits_and_attachment(self):
        text = "🔥" * MAX_INSTRUCTION_CHARS
        self.cursor.fetchall.return_value = []
        await self.invoke("$context add " + text)
        self.assertEqual(self.cursor.execute.call_args.args[1], [31, text])
        self.conn.reset_mock()
        for op in ("set", "add"):
            send = await self.invoke("$context " + op + " " + text + "x")
            self.assertIn("4,096", send.call_args.args[0])
        self.conn.cursor.assert_not_called()
        self.cursor.fetchall.return_value = [(text,), ("second",)]
        send = await self.invoke("$context")
        self.assertEqual(send.call_args.kwargs["file"].fp.read().decode(), "Channel instruction 1\n" + text
                         + "\n\nChannel instruction 2\nsecond")
        self.assertEqual(send.call_args.kwargs["allowed_mentions"].to_dict()["parse"], [])
        oversized = ("x" * 4096,) * (MAX_TOTAL_CHARS // 4096 + 2)
        self.cursor.fetchall.return_value = [(item,) for item in oversized]
        send = await self.invoke("$context add one")
        self.assertIn("Shorten", send.call_args.args[0])
        self.conn.commit.assert_not_called()
        self.assertEqual(Change("remove", number=2).apply(oversized), oversized[:-1])
        self.assertEqual(Change("edit", "short", 1).apply(oversized), ("short", *oversized[1:]))
        self.assertEqual(Change("clear").apply(oversized), ())
        with self.assertRaises(InstructionError):
            Change("add", "🔥" * 4096).apply((text, text))

    async def test_rollback_after_delete(self):
        self.cursor.execute.side_effect = [None, None, DataError("too long", errno=1406)]
        send = await self.invoke("$context set New")
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()
        self.cursor.close.assert_called_once()
        self.assertIn("too long", send.call_args.args[0])


class ContextTools(PromptTestCase):
    def setUp(self):
        super().setUp()
        self.channel.permissions_for.return_value = Permissions(view_channel=True, read_message_history=True,
                                                                send_messages=True, send_messages_in_threads=True)
        self.bot._checks = self.bot._check_once = []
        self.bot.get_command = lambda name: self.cog.context.get_command(name.removeprefix("context "))
        self.request = "From now on, speak like a pirate here."
        self.ctx.message.content = self.ctx.message.clean_content = self.request
        self.cursor = self.conn.cursor.return_value
        self.cursor.fetchall.return_value = [("Use metric units.", 51), ("Sound medieval.", 52), ("Keep it short.", 53)]
        self.prepare()
        self.change = dict(operation="edit", instructions="  Sound like a pirate.\n", number=2, request_quote=self.request)

    def prepare(self, *, limits=None):
        scope = DiscordInvocation.from_context(self.cog.discord_settings, self.ctx, self.ctx.message, True)
        state = ChannelContextInvocation(self.cog.instructions, self.request, limits or ConfirmationLimits())
        self.session = AgentSession(scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id, "gpt-6-luna",
                                    discord=scope, tools=CHANNEL_CONTEXT_TOOLS, channel_context=state)
        self.dispatcher = ToolDispatcher(self.session)

    async def execute(self, change=None, **options):
        name = "get_channel_context" if change is None else "update_channel_context"
        return await self.dispatcher.execute(self.ctx, ToolCall("call", name, dumps(change or options)), can_continue=True)

    async def test_scope_checked_at_definition_and_execution(self):
        for target, attr, value in ((self.session, "channel_id", 32), (self.session, "message_id", 42),
                                    (self.session, "user_id", 12), (self.session, "guild_id", None),
                                    (self.session, "scheduled", object()), (self.session, "chat_completion", True),
                                    (self.session.discord, "prompted", False), (self.session.discord, "author_is_bot", True),
                                    (self.channel.permissions_for, "return_value", Permissions(view_channel=True))):
            with self.subTest(attr=attr), patch.object(target, attr, value):
                for tool in CHANNEL_CONTEXT_TOOLS:
                    self.assertIsNone(tool.definition(self.session))
                self.assertFalse((await self.execute()).success)
                self.assertFalse((await self.execute(self.change)).success)
        self.assertFalse((await self.execute(channel_id=32)).success)
        self.conn.cursor.assert_not_called()
        self.ctx.send.assert_not_awaited()

    async def test_disabled_command_excluded_from_schema_and_rejected_at_execution(self):
        await self.execute()
        with patch.object(self.cog.context_set, "enabled", False):
            definition = CHANNEL_CONTEXT_TOOLS[1].definition(self.session)
            self.assertEqual(definition["parameters"]["properties"]["operation"]["enum"], ["add", "clear"])
            self.assertFalse((await self.execute(self.change)).success)
        self.ctx.send.assert_not_awaited()
        self.conn.commit.assert_not_called()

    async def test_long_preview_includes_the_whole_change(self):
        await self.execute()
        content = "x" * MAX_INSTRUCTION_CHARS
        self.ctx.send.side_effect = RuntimeError
        result = await self.execute(self.change | {"instructions": content})
        self.assertFalse(result.success)
        options = self.ctx.send.call_args.kwargs
        self.assertIn("attached file", options["embed"].description)
        self.assertEqual(loads(options["file"].fp.read()), {"Your request": self.request,
                                                          "Current instruction": "Sound medieval.", "New instruction": content})
        self.conn.commit.assert_not_called()

    async def test_read_and_current_request_required(self):
        self.assertEqual((await self.execute(self.change)).error["code"], "READ_REQUIRED")
        result = await self.execute()
        self.assertEqual([row["instructions"] for row in result.data["instructions"]],
                         ["Use metric units.", "Sound medieval.", "Keep it short."])
        self.assertNotIn("developer", result.to_json())
        for quote in ("historical request", "  "):
            self.assertFalse((await self.execute(self.change | {"request_quote": quote})).success)
        self.ctx.send.assert_not_awaited()
        self.conn.commit.assert_not_called()

    async def test_paginated_reads_do_not_truncate_unicode(self):
        items = ["🔥" * 4096, "🔥" * 4096]
        self.cursor.fetchall.return_value = [(item,) for item in items]
        first = loads((await self.execute()).to_json())["data"]
        self.assertEqual(first["next_offset"], 1)
        second = loads((await self.execute(offset=1)).to_json())["data"]
        self.assertEqual([page["instructions"][0]["instructions"] for page in (first, second)], items)
        self.assertIsNone(second["next_offset"])

    async def test_requester_only_and_preserved_order(self):
        await self.execute()
        message = SimpleNamespace(id=123, edit=AsyncMock())
        self.ctx.send.return_value = message
        task = asyncio.create_task(self.execute(self.change))
        self.addCleanup(task.cancel)
        await asyncio.sleep(0)
        options = self.ctx.send.call_args.kwargs
        self.assertIn("Sound medieval.", options["embed"].description)
        self.assertIn("Sound like a pirate.", options["embed"].description)
        self.assertEqual(options["allowed_mentions"].to_dict()["parse"], [])
        view = options["view"]
        interaction = SimpleNamespace(user=self.bot_user, message=message, guild_id=21, channel_id=31,
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))
        await view.approve.callback(interaction)
        self.assertFalse(view.decision.done())
        self.conn.commit.assert_not_called()
        interaction.user = self.author
        await view.approve.callback(interaction)
        result = await asyncio.wait_for(task, timeout=2)
        self.assertTrue(result.success, result.to_json())
        self.assertEqual(result.side_effect, "completed")
        self.conn.commit.assert_called_once()
        self.cursor.execute.assert_called_with("UPDATE Genesis SET content = %s WHERE channel_id = %s AND context_id = %s",
                                               [self.change["instructions"], 31, 52])

    async def test_no_write_without_approval_or_on_retry(self):
        for operation in ("remove", "set", "clear", "edit", "add"):
            change = dict(self.change, operation=operation, number=2 if operation in ("edit", "remove") else None,
                          instructions=None if operation in ("remove", "clear") else "new")
            for outcome in ("cancelled", "expired", "delivery_failed", "terminated"):
                self.prepare()
                await self.execute()
                with patch("src.LLM.confirmation.ConfirmationView.ask", return_value=outcome) as ask:
                    result = await self.execute(change)
                    self.assertFalse(result.success)
                    self.assertEqual(result.data["confirmation"], outcome)
                    self.assertFalse((await self.execute(change)).success)
                    ask.assert_awaited_once()
        self.conn.commit.assert_not_called()

    async def test_confirmation_budget_and_delivery_failure(self):
        for limits in (ConfirmationLimits(max_requests=0), ConfirmationLimits(timeout=0.01), ConfirmationLimits()):
            self.prepare(limits=limits)
            self.ctx.send.return_value = SimpleNamespace(id=123, edit=AsyncMock())
            if limits == ConfirmationLimits():
                self.ctx.send.side_effect = RuntimeError
            await self.execute()
            self.assertFalse((await self.execute(self.change)).success)
        self.conn.commit.assert_not_called()

    async def test_stale_or_revoked_approval_and_commit_failure(self):
        for reason in ("stale", "revoked", "database"):
            self.prepare()
            await self.execute()
            with patch("src.LLM.confirmation.ConfirmationView.ask", return_value="approved"):
                if reason == "stale":
                    self.cursor.fetchall.return_value.append(("New instruction",))
                elif reason == "revoked":
                    self.channel.permissions_for.return_value.send_messages = False
                else:
                    self.conn.commit.side_effect = OperationalError("failure")
                result = await self.execute(self.change)
                self.assertFalse(result.success)
                if reason != "database":
                    self.conn.commit.assert_not_called()
                else:
                    self.assertEqual(result.side_effect, "uncertain")
                self.channel.permissions_for.return_value.send_messages = True

    async def test_dm_confirmation_and_thread_scope(self):
        self.channel.type = ChannelType.public_thread
        self.channel.parent_id = 32
        self.channels[32] = SimpleNamespace(id=32, guild=self.guild, type=ChannelType.text)
        self.assertTrue((await self.execute()).success)
        self.assertEqual(self.cursor.execute.call_args.args[1], [31])
        self.ctx.guild = self.ctx.message.guild = None
        self.ctx.channel = self.ctx.message.channel = SimpleNamespace(id=61, type=ChannelType.private, recipient=self.author)
        self.prepare()
        self.assertTrue((await self.execute()).success)
        with patch("src.LLM.confirmation.ConfirmationView.ask", return_value="approved"):
            self.assertTrue((await self.execute(self.change)).success)
        self.assertEqual(self.cursor.execute.call_args.args[1][1], 61)

    async def test_new_invocation_loads_approved_change(self):
        self.sdk.responses.create.side_effect = [
            response(call("get_channel_context", "{}", "read")),
            response(call("update_channel_context", dumps(self.change), "write")),
            response(text="Saved."), response(text="Ahoy!")]
        def persist():
            self.cursor.fetchall.return_value[1] = (self.change["instructions"],)
        self.conn.commit.side_effect = persist
        with patch("src.LLM.confirmation.ConfirmationView.ask", return_value="approved"):
            await self.prompt()
            await self.prompt()
        initial, continued, receipt, later = [c.kwargs for c in self.sdk.responses.create.call_args_list]
        for request in (initial, continued):
            self.assertTrue({t.name for t in CHANNEL_CONTEXT_TOOLS} <= {t.get("name") for t in request["tools"]})
            self.assertIn("applies once", request["instructions"])
        self.assertEqual(initial["input"][2]["content"], "Sound medieval.")
        self.assertTrue(loads(receipt["input"][0]["output"])["data"]["saved"])
        self.assertEqual(later["input"][2]["content"], self.change["instructions"])
