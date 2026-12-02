import asyncio
from inspect import cleandoc
from json import dumps, loads
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, call as mock_call, patch

from discord import ChannelType, Object, Permissions, app_commands
from discord.ext import commands

# The prompt fixture initializes the cogs with dummy API credentials.
from tests.test_ai_cog import PromptTestCase

from src.LLM.discord_access import DiscordInvocation
from src.LLM.discord_tools import DISCORD_TOOLS
from src.LLM.native_tools import NativeInvocation, NativeSettings
from src.LLM.self_tools import SELF_TOOLS, SelfDiscovery, build_metadata
from src.LLM.session import AgentLimits, AgentSession
from src.LLM.tools import MAX_TOOL_RESULT_CHARS, TOOLS, ToolCall, ToolDispatcher
from tests.test_llm_agent import call, completion, response
from tests.test_native_tools import search_call

from src.Cogs.Terminal import Terminal
from src.help_command import CustomHelpCommand, SlashHelp
from src.help_messages import FIND_FULL
from src.pipeline import PIPELINE_COMMANDS, PipelineCommand, run_pipeline
from src.response_strings import NO_DM_SUPPORT


class SelfDiscoveryTests(PromptTestCase):
    async def asyncSetUp(self):
        original = self.bot
        self.bot = commands.Bot(command_prefix='$', case_insensitive=True, intents=original.intents,
                                help_command=CustomHelpCommand(), owner_id=self.author.id)
        self.addAsyncCleanup(self.bot.close)
        self.bot._connection.user = self.bot_user
        self.bot.is_ready = original.is_ready
        self.bot.get_guild = original.get_guild
        self.bot.get_channel = original.get_channel
        self.cog.bot = self.bot
        self.ctx.bot = self.bot
        self.bot.tree.add_command(self.cog.generate_menu)
        await self.bot.add_cog(self.cog)
        await self.bot.add_cog(SlashHelp(self.bot))
        await self.bot.add_cog(Terminal())
        self.unexpected_execution = AsyncMock()

        @self.bot.hybrid_command(aliases=["alias"], help="First line\n\tIndented option.\n```sh\n$demo hello\n```",
                                 brief="A distinctive brief")
        async def demo(ctx, value: str):
            await self.unexpected_execution(ctx)

        self.demo = demo
        self.reset_scope()

    def reset_scope(self, ctx=None, *, limits=None):
        ctx = ctx or self.ctx
        scope = DiscordInvocation.from_context(self.cog.discord_settings, ctx, ctx.message, True)
        self.discovery = SelfDiscovery(self.cog.build_metadata, self.cog.read_channel_settings)
        self.session = AgentSession(user_id=ctx.author.id, guild_id=getattr(ctx.guild, "id", None), channel_id=ctx.channel.id,
                                    message_id=ctx.message.id, model="gpt-6-luna", tools=TOOLS + DISCORD_TOOLS + SELF_TOOLS,
                                    discord=scope, self_discovery=self.discovery,
                                    native=NativeInvocation(NativeSettings(), AsyncMock()), limits=limits or AgentLimits())
        self.dispatcher = ToolDispatcher(self.session)

    async def discover(self, name, *, can_continue=True, **arguments):
        tool = next(tool for tool in SELF_TOOLS if tool.name == name)
        values = {key: arguments.get(key) for key in tool.properties} | arguments
        return await self.dispatcher.execute(self.ctx, ToolCall(name, name, dumps(values)), can_continue=can_continue)

    def dm_context(self, author=None):
        author = author or self.author
        channel = SimpleNamespace(id=61, type=ChannelType.private, recipient=author, history=self.channel.history)
        trigger = SimpleNamespace(**(vars(self.ctx.message) | {"channel": channel, "guild": None, "author": author}))
        return self.context_for(trigger)

    async def test_live_registries_merge_hybrids_help_and_pipeline_forms(self):
        data = (await self.discover("list_commands", limit=100)).data
        named = {row["name"]: row for row in data["commands"]}
        self.assertEqual(len(named), data["returned_count"])
        self.assertEqual(set(named["help"]["invocations"]), {"prefix", "slash"})
        self.assertEqual(set(named["find"]["invocations"]), {"prefix", "slash", "pipeline"})
        self.assertEqual(named["find"]["category"], "Terminal")
        self.assertNotIn("pipeline", named["cp"]["invocations"])
        self.assertEqual(named["Generate image"]["command_type"], "context_menu")
        self.assertEqual(named["Generate image"]["invocations"]["context_menu"]["availability"], "registered")
        self.assertEqual(named["generate"]["invocations"]["slash"], {"availability": "registered", "names": ["/generate"]})
        self.assertEqual(named["demo"]["aliases"], ["alias"])
        self.assertTrue(named["sort"]["invocations"]["pipeline"]["accepts_stdin"])
        self.assertFalse(named["echo"]["invocations"]["pipeline"]["accepts_stdin"])

    async def test_category_alias_brief_and_pagination_filters(self):
        page = (await self.discover("list_commands", category="terminal", command_type="pipeline", limit=3)).data
        more = (await self.discover("list_commands", category="Terminal", command_type="pipeline", limit=3,
                                    offset=page["next_offset"])).data
        self.assertEqual(page["returned_count"], 3)
        self.assertEqual(page["total_matches"], len(PIPELINE_COMMANDS))
        self.assertTrue({r["id"] for r in page["commands"]}.isdisjoint(r["id"] for r in more["commands"]))
        for query in ("ALIAS", "distinctive", "demo"):
            self.assertEqual([r["name"] for r in (await self.discover("list_commands", query=query)).data["commands"]], ["demo"])
        self.assertEqual((await self.discover("list_commands", limit=101)).error["code"], "INVALID_ARGUMENT")

    async def test_pipeline_only_metadata_and_removed_commands_are_live(self):
        stage = AsyncMock()
        with patch.dict(PIPELINE_COMMANDS, {"stage_only": PipelineCommand(stage, "allowed")}):
            data = (await self.discover("get_command_help", command="stage_only")).data
            self.assertEqual(data["id"], "pipeline:stage_only")
            self.assertFalse(data["help_available"])
            self.assertEqual(set(data["invocations"]), {"pipeline"})
        stage.assert_not_awaited()
        self.bot.remove_command("demo")
        self.assertEqual((await self.discover("get_command_help", command="demo")).error["code"], "COMMAND_NOT_FOUND")

    async def test_help_conserves_exact_registered_format_and_never_calls_command(self):
        for spelling in ("demo", "$demo", "ALIAS", "$alias", "/demo", "prefix:demo"):
            with self.subTest(spelling=spelling):
                result = await self.discover("get_command_help", command=spelling)
                self.assertTrue(result.success)
                self.assertEqual(result.data["help"], self.demo.help)
                self.assertEqual(result.data["prefix_parameters"], [{"name": "value", "required": True}])
                self.assertEqual(result.data["slash_options"][0]["name"], "value")
        self.unexpected_execution.assert_not_awaited()
        self.ctx.send.assert_not_awaited()
        find = (await self.discover("get_command_help", command="find")).data
        self.assertEqual(find["help"], cleandoc(FIND_FULL))
        self.assertIn("-iregex", find["help"])
        self.assertNotIn("-type", find["help"])
        self.assertFalse((await self.discover("get_command_help", command="Generate image")).data["help_available"])

    async def test_group_aliases_qualified_names_and_ambiguous_leaves(self):
        @self.bot.group(aliases=["g"])
        async def group(ctx):
            await self.unexpected_execution(ctx)

        @group.command(name="demo", aliases=["d"], help="Nested help")
        async def nested(ctx):
            await self.unexpected_execution(ctx)

        @self.bot.tree.command(name="demo", guild=Object(id=self.guild.id), description="Separate slash command")
        async def standalone(interaction):
            await self.unexpected_execution(interaction)

        result = await self.discover("get_command_help", command="demo")
        self.assertEqual(result.error["code"], "AMBIGUOUS_COMMAND")
        self.assertCountEqual([row["id"] for row in result.data["commands"]], ["prefix:demo", "prefix:group demo", "slash:demo"])
        self.assertEqual((await self.discover("get_command_help", command="$g d")).data["help"], "Nested help")
        self.assertEqual((await self.discover("get_command_help", command="/demo")).data["help"], "Separate slash command")
        self.assertEqual((await self.discover("get_command_help", command="group demo")).data["id"], "prefix:group demo")

    async def test_hidden_disabled_and_preexisting_permission_checks(self):
        @self.bot.hybrid_command(hidden=True, help="hidden documentation")
        async def hidden(ctx):
            await self.unexpected_execution(ctx)

        @self.bot.hybrid_command(help="restricted documentation")
        @commands.has_permissions(manage_messages=True)
        async def restricted(ctx):
            await self.unexpected_execution(ctx)

        self.demo.enabled = False
        disabled = (await self.discover("get_command_help", command="demo")).data
        self.assertTrue(all(v["availability"] == "unavailable" for v in disabled["invocations"].values()))
        missing = (await self.discover("get_command_help", command="missing")).to_json()
        for name in ("hidden", "/hidden", "restricted", "/restricted"):
            self.assertEqual((await self.discover("get_command_help", command=name)).to_json(), missing)

        self.channel.permissions_for.return_value = Permissions.all()
        self.assertEqual((await self.discover("get_command_help", command="restricted")).to_json(), missing)
        self.guild.default_role.permissions = Permissions(view_channel=True, manage_messages=True)
        self.assertEqual((await self.discover("get_command_help", command="$restricted")).data["help"], "restricted documentation")
        self.unexpected_execution.assert_not_awaited()

    async def test_unknown_checks_require_explicit_public_help_and_never_run(self):
        check = AsyncMock(side_effect=RuntimeError("must not run"))

        @self.bot.command(help="public docs", extras={"public_help": True})
        @commands.check(check)
        async def conditional(ctx):
            await self.unexpected_execution(ctx)

        @self.bot.command(help="unknown private docs")
        @commands.check(check)
        async def unclassified(ctx):
            await self.unexpected_execution(ctx)

        @self.bot.tree.command(extras={"public_help": True}, description="Public slash help")
        @app_commands.check(check)
        async def conditional_slash(interaction):
            await self.unexpected_execution(interaction)

        visible = (await self.discover("get_command_help", command="conditional")).data
        self.assertEqual(visible["invocations"]["prefix"]["availability"], "unknown")
        slash = (await self.discover("get_command_help", command="/conditional_slash")).data
        self.assertEqual(slash["invocations"]["slash"]["availability"], "unknown")
        self.assertEqual((await self.discover("get_command_help", command="unclassified")).error["code"], "COMMAND_NOT_FOUND")
        check.assert_not_called()

    async def test_group_and_slash_administrator_requirements_cannot_be_bypassed(self):
        @self.bot.group()
        @commands.has_guild_permissions(administrator=True)
        async def admin(ctx):
            await self.unexpected_execution(ctx)

        @admin.command(help="Restricted child")
        async def child(ctx):
            await self.unexpected_execution(ctx)

        @self.bot.tree.command(description="Restricted slash command")
        @app_commands.default_permissions()
        async def admin_slash(interaction):
            await self.unexpected_execution(interaction)

        self.members[self.author.id].guild_permissions = Permissions(administrator=True)
        for name in ("$admin child", "/admin_slash"):
            self.assertEqual((await self.discover("get_command_help", command=name)).error["code"], "COMMAND_NOT_FOUND")
        self.guild.default_role.permissions = Permissions(administrator=True)
        self.assertEqual((await self.discover("get_command_help", command="$admin child")).data["help"], "Restricted child")
        self.assertEqual((await self.discover("get_command_help", command="/admin_slash")).data["help"], "Restricted slash command")
        self.unexpected_execution.assert_not_awaited()

    async def test_owner_only_visibility_and_dm_terminal_availability(self):
        self.bot.is_owner = AsyncMock(side_effect=RuntimeError("must not fetch"))

        @self.bot.command(help="owner docs")
        @commands.is_owner()
        async def owner_task(ctx):
            await self.unexpected_execution(ctx)

        self.assertEqual((await self.discover("get_command_help", command="owner_task")).error["code"], "COMMAND_NOT_FOUND")
        self.reset_scope(self.dm_context())
        self.assertEqual((await self.discover("get_command_help", command="owner_task")).data["help"], "owner docs")
        find = (await self.discover("get_command_help", command="find")).data
        self.assertTrue(all(v["availability"] == "unavailable" for v in find["invocations"].values()))
        self.assertEqual((await self.discover("get_command_help", command="cat")).data["invocations"]["pipeline"]["availability"],
                         "requires_stdin")
        other = SimpleNamespace(id=108, bot=False, display_name="Other")
        self.reset_scope(self.dm_context(other))
        self.assertEqual((await self.discover("get_command_help", command="owner_task")).error["code"], "COMMAND_NOT_FOUND")
        self.bot.is_owner.assert_not_awaited()

    async def test_application_registration_is_guild_scoped(self):
        @self.bot.tree.command(name="local_help", guild=Object(id=self.guild.id), description="Guild-specific description")
        async def local_help(interaction):
            await self.unexpected_execution(interaction)

        self.assertEqual((await self.discover("get_command_help", command="/local_help")).data["help"],
                         "Guild-specific description")
        self.reset_scope(self.dm_context())
        self.assertEqual((await self.discover("get_command_help", command="/local_help")).error["code"], "COMMAND_NOT_FOUND")

    async def test_conventional_prefix_and_concurrent_slash_help_use_registered_text(self):
        helper = self.bot.help_command.copy()
        helper.context = self.ctx
        helper.get_destination = lambda: self.ctx
        await helper.send_command_help(self.demo)
        self.ctx.send.assert_awaited_once_with(f"# demo\n{self.demo.help}")

        original_context = self.bot.help_command.context
        slash = self.bot.get_cog("SlashHelp")
        left, right = Mock(), Mock()
        for interaction in (left, right):
            interaction.guild = self.guild
            interaction.channel = self.channel
            interaction.user = self.author
            interaction.response.is_done.return_value = False
            interaction.response.send_message = AsyncMock()
        await asyncio.gather(
            slash.help_slash.callback(slash, left, "demo"),
            slash.help_slash.callback(slash, right, "echo"),
        )
        left.response.send_message.assert_awaited_once_with(f"# demo\n{self.demo.help}")
        right.response.send_message.assert_awaited_once()
        self.assertTrue(right.response.send_message.await_args.args[0].startswith("# echo\n"))
        self.assertIs(self.bot.help_command.context, original_context)
        left.response.send_message.reset_mock()
        await slash.help_slash.callback(slash, left, "Terminal")
        self.assertTrue(left.response.send_message.await_args.args[0].startswith("# Terminal\n"))

    async def test_capabilities_use_live_definitions_and_keep_application_commands_separate(self):
        data = (await self.discover("get_capabilities")).data
        names = {tool["name"] for tool in data["custom_tools"]}
        self.assertTrue({"readme", "configure_response", "get_member_info", "get_command_help"} <= names)
        self.assertTrue({"find", "echo", "card", "remind"}.isdisjoint(names))
        self.assertEqual(data["native_tools"], ["web_search", "image_search", "image_generation", "code_interpreter"])
        self.assertTrue(data["application"]["virtual_filesystem"])
        self.assertFalse(data["application"]["agent_command_execution"])
        self.session.discord.retrieved_data = True
        data = (await self.discover("get_capabilities")).data
        self.assertEqual(data["native_tools"], ["code_interpreter"])
        self.assertNotIn("show_search_images", {tool["name"] for tool in data["custom_tools"]})
        self.session.native.settings = NativeSettings(max_calls=0)
        self.assertEqual((await self.discover("get_capabilities", category="native")).data["native_tools"], [])

    async def test_capabilities_respect_cog_registration_api_mode_and_remaining_rounds(self):
        class Reminders(commands.Cog):
            pass

        await self.bot.add_cog(Reminders())
        self.reset_scope(limits=AgentLimits(max_requests=2))
        self.session.request_count = 1
        names = {tool["name"] for tool in (await self.discover("get_capabilities", category="custom")).data["custom_tools"]}
        self.assertIn("remind", names)
        self.assertNotIn("configure_response", names)
        self.assertNotIn("get_message", names)
        await self.bot.remove_cog("Reminders")
        names = {tool["name"] for tool in (await self.discover("get_capabilities", category="custom")).data["custom_tools"]}
        self.assertNotIn("remind", names)
        self.reset_scope(self.dm_context())
        names = {tool["name"] for tool in (await self.discover("get_capabilities", category="custom")).data["custom_tools"]}
        self.assertIn("get_message", names)
        self.assertNotIn("get_member_info", names)
        self.session.chat_completion = True
        self.assertEqual((await self.discover("get_capabilities")).error["code"], "RESOURCE_UNAVAILABLE")

    async def test_version_uses_only_deployment_stamp_and_non_sensitive_runtime(self):
        with patch.dict("os.environ", {"KARN_VERSION": "v2.4.1", "KARN_BUILD_COMMIT": "a" * 40,
                                       "KARN_BUILD_TIMESTAMP": "2026-12-02T10:00:00-05:00", "KARN_RELEASE": "stable-42",
                                       "HOSTNAME": "private-host", "DISCORD_TOKEN": "private-token"}, clear=True):
            self.discovery.build = build_metadata()
        with patch("subprocess.run") as subprocess:
            result = await self.discover("get_version")
        self.assertEqual(result.data["application_version"], "v2.4.1")
        self.assertEqual(result.data["commit"], "a" * 40)
        self.assertEqual(result.data["build_timestamp"], "2026-12-02T15:00:00+00:00")
        self.assertEqual(result.data["model"], "gpt-6-luna")
        self.assertEqual(result.data["release"], "stable-42")
        self.assertNotIn("private-", result.to_json())
        subprocess.assert_not_called()

    async def test_invalid_or_missing_build_strings_are_unavailable(self):
        with patch.dict("os.environ", {"KARN_VERSION": r"C:\host\directory", "KARN_BUILD_COMMIT": "HEAD",
                                       "KARN_BUILD_TIMESTAMP": "2026-13-80T10:01:00Z", "KARN_RELEASE": "ssh://build.example/"}, clear=True):
            self.discovery.build = build_metadata()
        result = (await self.discover("get_version")).data
        self.assertEqual(result["build_information"], "unavailable")
        self.assertTrue(all(result[field] is None for field in ("commit", "application_version", "release", "build_timestamp")))

    async def test_settings_allowlist_queries_current_channel_and_only_existence(self):
        cursor = self.conn.cursor.return_value
        cursor.fetchall.return_value = [(0,)]
        cursor.fetchone.return_value = (1,)
        result = await self.discover("get_server_settings")
        self.assertTrue(result.success)
        self.assertEqual(result.data, {"commands": {"prefixes": ["$"], "slash_prefix": "/", "line_response_prefix": "#"},
                                       "channel": {"unprompted_replies_enabled": False, "custom_context_configured": True}})
        self.assertEqual(cursor.execute.call_args_list, [
            mock_call("SELECT respond FROM Channels WHERE channel_id = %s", [self.channel.id]),
            mock_call("SELECT EXISTS(SELECT 1 FROM Genesis WHERE channel_id = %s)", [self.channel.id]),
        ])
        cursor.close.assert_called_once()
        self.conn.commit.assert_not_called()
        self.assertIn(self.channel.id, self.session.discord.sources)
        self.assertTrue(self.session.discord.retrieved_data)

    async def test_settings_output_discards_arbitrary_fields_and_non_boolean_values(self):
        self.discovery.read_channel_settings = Mock(return_value={"unprompted_replies_enabled": True,
                                                                    "custom_context_configured": "sensitive developer prompt",
                                                                    "database_url": "private credentials"})
        result = await self.discover("get_server_settings", category="channel")
        self.assertEqual(result.data, {"channel": {"unprompted_replies_enabled": True, "custom_context_configured": None}})
        self.assertNotIn("sensitive", result.to_json())
        self.assertNotIn("private", result.to_json())

    async def test_settings_reject_target_overrides_and_do_not_read_unauthorized_or_dm_channels(self):
        self.assertEqual((await self.discover("get_server_settings", category="anything")).error["code"], "INVALID_ARGUMENT")
        self.assertEqual((await self.discover("get_server_settings", category="channel", guild_id="999")).error["code"],
                         "INVALID_ARGUMENT")
        self.channel.permissions_for.return_value = Permissions.none()
        self.assertEqual((await self.discover("get_server_settings", category="channel")).error["code"], "RESOURCE_UNAVAILABLE")
        self.reset_scope(self.dm_context())
        result = (await self.discover("get_server_settings")).data
        self.assertIsNone(result["channel"])
        self.assertIsNone(result["commands"]["line_response_prefix"])
        self.assertEqual((await self.discover("get_server_settings", category="channel")).error["code"], "RESOURCE_UNAVAILABLE")
        self.conn.cursor.assert_not_called()

    async def test_detailed_help_output_is_bounded_and_marks_truncation(self):
        self.demo.help = "a line of help\n" * 10_000
        self.discovery.result_chars = MAX_TOOL_RESULT_CHARS - 2_500
        result = await self.discover("get_command_help", command="demo")
        self.assertTrue(result.data["truncated"])
        self.assertTrue(result.data["help"].endswith("\n"))
        self.assertLess(len(result.to_json()), 2_500)
        self.assertEqual((await self.discover("get_version", can_continue=False)).error["code"], "RESULT_LIMIT")

    async def test_agent_continuation_combines_native_discord_and_detailed_command_help(self):
        self.sdk.responses.create.side_effect = [
            response(search_call(), call("list_commands", dumps({"query": "find", "category": None, "command_type": None,
                                                                  "limit": 1, "offset": None}), "list"), response_id="resp_list"),
            response(call("get_command_help", dumps({"command": "$find"}), "detail"),
                     call("get_channel_info", dumps({"channel_id": None}), "channel"), response_id="resp_detail"),
            response(text="Use `$find -name test`."),
        ]
        with self.assertLogs("discord.karn.agent", "INFO") as logs:
            await self.prompt()
        first, second, third = [req.kwargs for req in self.sdk.responses.create.await_args_list]
        self.assertIn("Use list_commands", first["instructions"])
        self.assertNotIn(FIND_FULL, first["instructions"])
        self.assertIn("triggering Discord message ID is 41", third["instructions"])
        self.assertEqual(second["previous_response_id"], "resp_list")
        self.assertEqual(third["previous_response_id"], "resp_detail")
        self.assertEqual(loads(second["input"][0]["output"])["data"]["commands"][0]["name"], "find")
        self.assertEqual(loads(third["input"][0]["output"])["data"]["help"], cleandoc(FIND_FULL))
        self.assertEqual(loads(third["input"][1]["output"])["data"]["id"], str(self.channel.id))
        self.assertLess(second["max_output_tokens"], first["max_output_tokens"])
        self.assertNotIn("web_search", {t["type"] for t in third["tools"]})
        self.assertIn("get_command_help", logs.output[0])
        self.assertNotIn(FIND_FULL, logs.output[0])
        self.ctx.send.assert_awaited_once()

    async def test_default_tool_budget_covers_terminal_documentation_audit(self):
        terminal_commands = self.bot.get_cog("Terminal").get_commands()
        help_calls = [call("get_command_help", dumps({"command": f"${command.name}"}), f"help_{command.name}")
                      for command in terminal_commands]
        list_arguments = {"query": None, "category": None, "command_type": None, "limit": None, "offset": None}
        reply = "I compared the README to all terminal command help."
        self.cog.agent_limits = AgentLimits()
        self.sdk.responses.create.side_effect = [
            response(call("readme", "{}", "readme"),
                     call("list_commands", dumps(list_arguments | {"category": "Terminal"}), "terminal"),
                     response_id="resp_readme"),
            response(*help_calls[:11],
                     call("list_commands", dumps(list_arguments | {"command_type": "terminal"}), "terminal_type"),
                     call("list_commands", dumps(list_arguments | {"command_type": "pipeline"}), "pipelines"),
                     response_id="resp_first_help"),
            response(*help_calls[11:], response_id="resp_remaining_help"),
            response(text=reply),
        ]

        await self.prompt()

        self.ctx.send.assert_awaited_once_with(reply)
        requests = self.sdk.responses.create.await_args_list
        self.assertEqual(len(requests), 4)
        results = {item["call_id"]: loads(item["output"]) for request in requests[1:] for item in request.kwargs["input"]}
        for call_id, result in results.items():
            self.assertTrue(result["success"], f"{call_id}: {result['error']}")
        self.assertIn("### Terminal", results["readme"]["data"])
        for command in terminal_commands:
            with self.subTest(command=command.name):
                self.assertEqual(results[f"help_{command.name}"]["data"]["help"], cleandoc(command.help))

    async def test_parallel_invocations_bind_settings_to_their_own_channels(self):
        # Distinct bot contexts share a live registry but have separate trusted origins.
        second_channel = SimpleNamespace(**(vars(self.channel) | {"id": 32, "name": "other"}))
        self.channels[32] = second_channel
        left = self.ctx
        right_message = self.message(self.author, "$prompt settings", message_id=42)
        right_message.channel = second_channel
        right = self.context_for(right_message)
        ready = asyncio.Event()
        calls_by_message = {}

        async def create(**kwargs):
            left_request = "message ID is 41." in kwargs["instructions"]
            message = 41 if left_request else 42
            if "previous_response_id" not in kwargs:
                calls_by_message[message] = None
                if len(calls_by_message) == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), timeout=2)
                return response(call("get_server_settings", dumps({"category": "channel"}), "settings"),
                                response_id=f"resp_{message}")
            calls_by_message[message] = loads(kwargs["input"][0]["output"])["data"]["channel"]["custom_context_configured"]
            return response(text=str(calls_by_message[message]))

        self.sdk.responses.create.side_effect = create
        with patch.object(self.cog, "read_channel_settings", side_effect=lambda channel_id: {
            "unprompted_replies_enabled": True, "custom_context_configured": channel_id == 31,
        }) as settings:
            await asyncio.gather(self.cog.make_llm_request(left), self.cog.make_llm_request(right))
        self.assertEqual(calls_by_message, {41: True, 42: False})
        self.assertCountEqual(settings.call_args_list, [mock_call(31), mock_call(32)])

    async def test_chat_completions_does_not_advertise_discovery_in_flags(self):
        self.sdk.chat.completions.create.return_value = completion("answer")
        await self.cog.make_llm_request(self.ctx, inp_prompt="-c help")
        request = self.sdk.chat.completions.create.await_args.kwargs
        self.assertNotIn("tools", request)
        self.assertNotIn("list_commands", dumps(request))


class PipelineRegistryTests(IsolatedAsyncioTestCase):
    async def test_existing_pipeline_parser_and_execution_still_compose(self):
        ctx = SimpleNamespace(guild=None)
        result = await run_pipeline(ctx, '$echo "red | blue" | head -n 1')
        self.assertTrue(result.succeeded)
        self.assertIn("red | blue", result.stdout)
        result = await run_pipeline(ctx, "$echo red | wc -l")
        self.assertFalse(result.succeeded)
        self.assertEqual(result.stderr, NO_DM_SUPPORT)
        result = await run_pipeline(ctx, "$echo red | cp copy")
        self.assertEqual(result.stderr, "`cp` does not have pipeline support.")

    async def test_registered_find_syntax_and_virtual_files_work(self):
        ctx = SimpleNamespace(guild=SimpleNamespace(id=21))
        with TemporaryDirectory() as path:
            directory = Path(path) / "21"
            directory.mkdir()
            (directory / "notes.txt").write_text("content", encoding="utf-8")
            (directory / "other.txt").write_text("other", encoding="utf-8")
            with patch("src.functions.find.FILE_ROOT_DIR", path):
                result = await run_pipeline(ctx, "$find -name notes | head -n 1")
        self.assertTrue(result.succeeded)
        self.assertIn("./notes", result.stdout)
        self.assertNotIn("other", result.stdout)
