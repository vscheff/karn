import asyncio
from json import dumps, loads
from os import link
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from discord import Permissions
from discord.ext import commands

# The fixture loads the Discord cogs using dummy API credentials.
from tests.test_ai_cog import PromptTestCase

from src.Cogs.Terminal import Terminal
from src.functions.terminal import rm, tee
from src.LLM.confirmation import ConfirmationLimits
from src.LLM.discord_access import DiscordInvocation
from src.LLM.self_tools import SELF_TOOLS, SelfDiscovery
from src.LLM.session import AgentLimits, AgentSession
from src.LLM.terminal_tools import TERMINAL_TOOL, TerminalInvocation, group_removal_calls
from src.LLM.tools import TOOLS, ToolCall, ToolDispatcher
from src.pipeline import run_pipeline
from src.response_strings import NO_DM_SUPPORT
from src.virtual_files import MAX_AGENT_FILE_BYTES, MAX_OPERATION_FILES, FileApproval, PlannedFiles, VirtualFileError, stamp
from tests.test_llm_agent import call, completion, response
from tests.test_native_tools import search_call


class TerminalToolTests(PromptTestCase):
    async def asyncSetUp(self):
        original = self.bot
        self.bot = commands.Bot(command_prefix='$', case_insensitive=True, intents=original.intents)
        self.addAsyncCleanup(self.bot.close)
        self.bot._connection.user = self.bot_user
        self.bot.is_ready = original.is_ready
        self.bot.get_guild = original.get_guild
        self.bot.get_channel = original.get_channel
        self.cog.bot = self.bot
        self.ctx.bot = self.bot
        self.bot.tree.add_command(self.cog.generate_menu)
        await self.bot.add_cog(self.cog)
        await self.bot.add_cog(Terminal())
        self.channel.permissions_for.return_value = Permissions(view_channel=True, read_message_history=True, send_messages=True)

        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.guild_files = self.root / str(self.guild.id)
        self.guild_files.mkdir()
        self.other_files = self.root / "23"
        self.other_files.mkdir()
        for module in ("src.virtual_files", "src.functions.terminal", "src.functions.find", "src.utils", "src.Cogs.AI"):
            patcher = patch(f"{module}.FILE_ROOT_DIR", str(self.root))
            patcher.start()
            self.addCleanup(patcher.stop)

        self.pending = asyncio.Queue()
        self.messages = []
        self.ctx.send.side_effect = self.send
        self.call_id = 0
        self.reset()

    def reset(self, *, confirmations=None):
        self.state = TerminalInvocation(confirmations or ConfirmationLimits(), reserved_files=("descriptor",))
        scope = DiscordInvocation.from_context(self.cog.discord_settings, self.ctx, self.ctx.message, True)
        self.session = AgentSession(self.author.id, self.guild.id, self.channel.id, self.ctx.message.id, "gpt-6-luna",
                                    discord=scope, terminal=self.state, tools=TOOLS + SELF_TOOLS + (TERMINAL_TOOL,),
                                    self_discovery=SelfDiscovery({}, self.cog.read_channel_settings))
        self.dispatcher = ToolDispatcher(self.session)

    async def send(self, *args, **kwargs):
        if "view" not in kwargs:
            return None
        message = SimpleNamespace(id=200 + len(self.messages), edit=AsyncMock())
        self.messages.append(message)
        self.pending.put_nowait((kwargs["view"], message, kwargs["embed"].copy(), kwargs["allowed_mentions"]))
        return message

    def write_file(self, name, text):
        (self.guild_files / f"{name}.txt").write_text(text)

    def read_file(self, name):
        return (self.guild_files / f"{name}.txt").read_text()

    def exists(self, name):
        return (self.guild_files / f"{name}.txt").exists()

    async def tool(self, name, arguments, *, can_continue=True):
        self.call_id += 1
        return await self.dispatcher.execute(self.ctx, ToolCall(f"c{self.call_id}", name, dumps(arguments)),
                                             can_continue=can_continue)

    async def execute(self, command, stdin=None, *, can_continue=True):
        return await self.tool("execute_command", {"command": command, "stdin": stdin}, can_continue=can_continue)

    async def prompt_for(self, command):
        task = asyncio.create_task(self.execute(command))
        self.addCleanup(task.cancel)
        view, message, embed, mentions = await asyncio.wait_for(self.pending.get(), timeout=2)
        return task, view, message, embed, mentions

    def interaction(self, message, *, user_id=None, guild_id=None, channel_id=None):
        return SimpleNamespace(user=SimpleNamespace(id=self.author.id if user_id is None else user_id),
                               guild_id=self.guild.id if guild_id is None else guild_id,
                               channel_id=self.channel.id if channel_id is None else channel_id, message=message,
                               response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))

    async def decide(self, view, message, name="Approve", *, user_id=None):
        interaction = self.interaction(message, user_id=user_id)
        button = next(child for child in view.children if child.label == name)
        await button.callback(interaction)
        return interaction

    async def test_reads_pipeline_aliases_stdin_and_command_exit_codes(self):
        self.write_file("notes", "gamma\nalpha\nbeta\n")
        self.bot.all_commands["read"] = self.bot.get_command("cat")
        read = await self.execute("$read notes | sort | head -n 2")
        self.assertTrue(read.success)
        self.assertEqual(read.data["stdout"], "alpha\nbeta")
        self.assertEqual(read.data["exit_code"], 0)
        self.assertEqual(self.session.tool_history[-1].terminal["commands"], ["cat", "sort", "head"])
        quoted = await self.execute('echo "red | blue" | head -n 1')
        self.assertEqual(quoted.data["stdout"], '"red | blue"')
        stdin = await self.execute("cat", "  leading\ntrailing  ")
        self.assertEqual(stdin.data["stdout"], "  leading\ntrailing  ")
        empty = await self.execute("echo | sort")
        self.assertEqual(empty.data["stdout"], "")
        raw = await self.execute("echo What's that?")
        self.assertEqual(raw.data["stdout"], "What's that?")
        no_match = await self.execute("grep notes unknown")
        self.assertTrue(no_match.success)
        self.assertEqual(no_match.data["exit_code"], 3)
        self.assertIn("No matches", no_match.data["stderr"])
        self.write_file("different", "other\n")
        difference = await self.execute("diff notes different")
        self.assertTrue(difference.success, difference.to_json())
        self.assertEqual(difference.data["exit_code"], 1)
        self.assertEqual(difference.side_effect, "none")
        self.ctx.send.assert_not_awaited()

    async def test_grep_explicit_filenames_and_discord_pipeline(self):
        self.write_file("notes", "Play  Minecraft\n")
        self.write_file("rules", "Play  Minecraft")
        self.write_file("guide", "Play Minecraft\n")

        command = self.bot.get_command("grep")
        await command.callback(command.cog, self.ctx,
                               arguments=r'--files ./notes rules notes guide -- "Play  \bMinecraft\b"')
        self.ctx.send.assert_awaited_once_with("```text\nnotes:Play  Minecraft\nrules:Play  Minecraft\n```")

        result = await run_pipeline(self.ctx, r"$find -name notes | grep --files-from-stdin -l \bMinecraft\b")
        self.assertTrue(result.succeeded)
        self.assertEqual(result.stdout, "notes")

        dm = SimpleNamespace(guild=None)
        result = await run_pipeline(dm, "$echo notes | grep --files-from-stdin -l Minecraft")
        self.assertEqual(result.stderr, NO_DM_SUPPORT)
        result = await run_pipeline(dm, "$echo Minecraft | grep Minecraft")
        self.assertEqual(result.stdout, "Minecraft")

    async def test_find_and_grep_search_29_files_in_one_terminal_call(self):
        for index in range(29):
            contents = "Minecraft\nMinecraft again\n" if index in (0, 28) else "Minecrafting\n"
            self.write_file(f"file_{index}", contents)

        result = await self.execute(r"$find | grep --files-from-stdin -l '\bMinecraft\b'")
        self.assertTrue(result.success, result.to_json())
        self.assertEqual(result.data["exit_code"], 0, result.to_json())
        self.assertCountEqual(result.data["stdout"].splitlines(), ["file_0", "file_28"])
        self.assertEqual(result.side_effect, "none")
        self.assertEqual(len(self.session.tool_history), 1)
        self.assertEqual(self.session.tool_history[0].terminal["commands"], ["find", "grep"])

        missing = await self.execute(r"find -name absent | grep --files-from-stdin -l \bMinecraft\b")
        self.assertEqual(missing.data["exit_code"], 3)

    async def test_grep_quoted_patterns_preserve_spaces_and_literal_quotes(self):
        self.write_file("notes", "Play  Minecraft\nPlay Minecraft\nPlay  Minecrafting\nJava\n'Java'\n'Bedrock'\n")
        for command, expected in (
            (r"grep notes 'Play  \bMinecraft\b'", "Play  Minecraft\n"),
            (r'cat notes | grep "Play  \bMinecraft\b"', "Play  Minecraft\n"),
            ("grep notes \"'Java'\"", "'Java'\n"),
            ("grep notes 'Java'|'Bedrock'", "'Java'\n'Bedrock'\n"),
        ):
            with self.subTest(command=command):
                result = await self.execute(command)
                self.assertTrue(result.success, result.to_json())
                self.assertEqual(result.data["exit_code"], 0, result.to_json())
                self.assertEqual(result.data["stdout"], expected)

    async def test_grep_file_lists_reject_paths_and_report_incomplete_searches(self):
        self.write_file("notes", "Minecraft")
        self.write_file("rules", "Minecraft")
        (self.other_files / "secret.txt").write_text("Minecraft")
        invalid = await self.execute("grep --files-from-stdin -l Minecraft", "notes\n./../23/secret")
        self.assertEqual(invalid.data["exit_code"], 1)
        self.assertEqual(invalid.data["stdout"], "")

        missing = await self.execute("grep --files -l notes secret -- Minecraft")
        self.assertEqual(missing.error["code"], "RESOURCE_UNAVAILABLE")
        self.assertIn("`secret` after checking 1 of 2 files", missing.error["message"])
        with patch("src.virtual_files.MAX_AGENT_READ_BYTES", len("Minecraft")):
            limited = await self.execute("grep --files -l notes rules -- Minecraft")
        self.assertEqual(limited.error["code"], "EXECUTION_LIMIT_EXCEEDED")
        self.assertIn("`rules` after checking 1 of 2 files", limited.error["message"])

    async def test_bot_terminal_is_read_only_in_discovery_parsing_and_execution(self):
        self.author.bot = self.members[self.author.id].bot = True
        self.reset()
        self.write_file("notes", "gamma\nalpha\n")
        self.bot.all_commands["write"] = self.bot.get_command("tee")
        for command, available in (("cat", True), ("tee", False), ("cp", False), ("mv", False), ("rm", False)):
            help_result = await self.tool("get_command_help", {"command": command})
            self.assertEqual(help_result.data["agent_terminal_available"], available)
        read = await self.execute("cat < notes | sort")
        self.assertEqual(read.data["stdout"], "alpha\ngamma\n")
        self.assertEqual((await self.execute('echo "rm notes > file"')).data["stdout"], '"rm notes > file"')
        with patch("src.LLM.terminal_tools.prepare") as prepare:
            for command in ("tee new data", "tee notes data", "$write -o notes changed", "cp notes new", "mv notes new",
                            "rm notes", "rm notes new", "cat notes | tee new", "echo x > new", "sort < notes >> notes"):
                with self.subTest(command=command):
                    denied = await self.execute(command)
                    self.assertEqual((denied.error["code"], denied.side_effect), ("PERMISSION_DENIED", "none"))
            prepare.assert_not_awaited()

        # Even a misclassified handler cannot commit a planned effect.
        with patch("src.LLM.terminal_tools.terminal_policy", return_value="read"):
            self.assertEqual((await self.execute("tee new data")).error["code"], "PERMISSION_DENIED")
        self.assertEqual((self.state.mutation_attempts, self.state.confirmation_requests, self.state.write_bytes), (0, 0, 0))
        self.assertEqual(self.read_file("notes"), "gamma\nalpha\n")
        self.assertFalse(self.exists("new"))
        self.ctx.send.assert_not_awaited()

    async def test_safe_writes_preserve_input_and_repeat_append(self):
        self.assertTrue((await self.execute("tee notes", "  leading ")).success)
        self.assertEqual(self.read_file("notes"), "  leading \n")
        for _ in range(2):
            result = await self.execute("tee notes extra")
            self.assertEqual(result.data["effects"], [{"effect": "append", "file": "notes"}])
            self.assertEqual(result.side_effect, "completed")
        self.assertEqual(self.read_file("notes"), "  leading \nextra\nextra\n")
        copy = await self.execute("cp notes backup")
        self.assertEqual(copy.data["effects"], [{"effect": "create", "file": "backup", "source": "notes"}])
        move = await self.execute("mv backup archived")
        self.assertTrue(move.success)
        self.assertFalse(self.exists("backup"))
        self.assertEqual(self.read_file("archived"), self.read_file("notes"))
        self.ctx.send.assert_not_awaited()

    async def test_input_and_append_redirection_use_real_virtual_files(self):
        self.write_file("notes", "gamma\nalpha\n")
        result = await self.execute("sort < notes > sorted")
        self.assertTrue(result.success)
        self.assertEqual(self.read_file("sorted"), "alpha\ngamma\n")
        result = await self.execute("echo final >> sorted")
        self.assertTrue(result.success)
        self.assertEqual(self.read_file("sorted"), "alpha\ngamma\nfinal")
        self.assertEqual((await self.execute("cat < notes", "other")).error["code"], "UNSUPPORTED_OPERATION")
        self.assertEqual((await self.execute("echo final >")).error["code"], "INVALID_COMMAND")
        self.write_file("empty", "")
        result = await self.execute("sort < empty > empty_copy")
        self.assertTrue(result.success, result.to_json())
        self.assertEqual(self.read_file("empty_copy"), "")
        self.ctx.send.assert_not_awaited()

    async def test_read_output_and_command_budgets_are_bounded(self):
        self.write_file("big", "x" * 25000)
        result = await self.execute("cat big")
        self.assertTrue(result.success, result.to_json())
        self.assertTrue(result.data["truncated"])
        self.assertLess(len(result.to_json()), 12500)
        self.write_file("huge", "x" * (MAX_AGENT_FILE_BYTES + 1))
        self.assertEqual((await self.execute("cat huge")).error["code"], "EXECUTION_LIMIT_EXCEEDED")
        self.assertEqual((await self.execute("nl -w 90000 big")).error["code"], "EXECUTION_LIMIT_EXCEEDED")
        self.assertEqual((await self.execute("ls", can_continue=False)).error["code"], "EXECUTION_LIMIT_EXCEEDED")
        with patch("src.virtual_files.BoundedPattern.search", side_effect=TimeoutError):
            self.assertEqual((await self.execute("grep big x")).error["code"], "EXECUTION_LIMIT_EXCEEDED")

    async def test_reviewed_registry_and_scope_gate_commands(self):
        for command in ("shell dir", "dig example.test", "purge 1", "echo x | rm notes", "tee scratch x | head",
                        "tee scratch x > other", "echo first | | echo second"):
            with self.subTest(command=command):
                result = await self.execute(command)
                self.assertFalse(result.success)
        self.assertFalse(self.exists("scratch"))
        self.assertEqual((await self.tool("execute_command", {"command": "ls", "stdin": None,
                                                             "guild_id": "23"})).error["code"], "INVALID_ARGUMENT")
        self.assertEqual((await self.execute("tee descriptor value")).error["code"], "COMMAND_NOT_ALLOWED")
        self.bot.get_command("cat").enabled = False
        self.assertEqual((await self.execute("cat notes")).error["code"], "COMMAND_NOT_ALLOWED")
        self.session.chat_completion = True
        self.assertIsNone(TERMINAL_TOOL.definition(self.session))
        self.assertEqual((await self.execute("ls")).error["code"], "PERMISSION_DENIED")

    async def test_paths_links_and_cross_guild_content_stay_unavailable(self):
        foreign = self.other_files / "secret.txt"
        foreign.write_text("other guild only")
        link(foreign, self.guild_files / "alias.txt")
        for command in ("cat alias", "head ../23/secret", "cat < ../23/secret", "rm alias", "tee CON data",
                        "grep --files -l alias -- other"):
            with self.subTest(command=command):
                result = await self.execute(command)
                self.assertFalse(result.success)
                self.assertNotIn("other guild only", result.to_json())
                self.assertNotIn(str(self.root), result.to_json())
        self.assertEqual((await self.execute("find")).data["stdout"], "")
        self.assertTrue(foreign.exists())
        self.assertNotIn("alias", (await self.execute("ls")).data["stdout"])
        self.ctx.send.assert_not_awaited()

    async def test_unprompted_responses_cannot_write_virtual_files(self):
        self.ctx.message.content = self.ctx.message.clean_content = "Those three lines in my notes look right."
        self.sdk.responses.create.side_effect = [
            response(call("execute_command", dumps({"command": "tee unauthorized added", "stdin": None}), "write"),
                     response_id="resp_write"),
            response(text="Understood."),
        ]
        await self.cog.make_llm_request(self.ctx, prompted=False)

        first, second = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        self.assertNotIn("execute_command", {tool.get("name") for tool in first["tools"]})
        result = loads(second["input"][0]["output"])
        self.assertEqual(result["error"]["code"], "UNKNOWN_TOOL")
        self.assertFalse(self.exists("unauthorized"))

    async def test_confirmation_batches_exactly_the_displayed_files(self):
        self.write_file("first", "one")
        self.write_file("second", "two")
        task, view, message, embed, mentions = await self.prompt_for("rm first second")
        self.assertTrue(self.exists("first"))
        self.assertTrue(self.exists("second"))
        self.assertIn("`first`", embed.description)
        self.assertIn("`second`", embed.description)
        self.assertIn("Files deleted: **2**", embed.description)
        self.assertFalse(mentions.everyone)
        outsider = await self.decide(view, message, user_id=300)
        self.assertTrue(outsider.response.send_message.await_args.kwargs["ephemeral"])
        wrong_destination = self.interaction(message, channel_id=99)
        await view.approve.callback(wrong_destination)
        wrong_destination.response.send_message.assert_awaited_once()
        owner = await self.decide(view, message)
        owner.response.defer.assert_awaited_once()
        duplicate = await self.decide(view, message)
        duplicate.response.defer.assert_not_awaited()
        self.assertTrue((await task).success)
        self.assertFalse(self.exists("first"))
        self.assertFalse(self.exists("second"))
        self.assertEqual(self.state.confirmation_requests, 1)
        self.assertTrue(all(button.disabled for button in view.children))
        self.assertEqual(message.edit.await_args.kwargs["embed"].footer.text, "Operation completed.")

    async def test_split_removals_after_invalid_filename_share_one_confirmation(self):
        filenames = ("agentbatchone", "agentbatchtwo", "agentbatchthree")
        for filename in filenames:
            self.write_file(filename, filename)
        request = "Karn Delete the files agentbatchone, agentbatchtwo, and agentbatchthree."
        self.ctx.message.content = self.ctx.message.clean_content = request
        self.bot.get_context = AsyncMock(return_value=self.ctx)
        self.cog.agent_limits = AgentLimits(max_tool_calls=5)
        self.sdk.responses.create.side_effect = [
            response(call("get_command_help", dumps({"command": "rm"}), "help"), response_id="resp_help"),
            response(call("execute_command", dumps({"command": "rm agentbatchone, agentbatchtwo, and agentbatchthree",
                                                    "stdin": None}), "invalid"), response_id="resp_invalid"),
            response(*(call("execute_command", dumps({"command": f"rm {name}", "stdin": None}), name)
                       for name in filenames), response_id="resp_removals"),
            response(text="Deleted all three files."),
        ]

        with self.assertLogs("discord.karn.agent", "INFO") as logs:
            invoke = asyncio.create_task(self.cog.send_reply(self.ctx.message))
            self.addCleanup(invoke.cancel)
            view, message, embed, _ = await asyncio.wait_for(self.pending.get(), timeout=2)
            self.assertIn("rm agentbatchone agentbatchtwo agentbatchthree", embed.description)
            self.assertIn("Files deleted: **3**", embed.description)
            for filename in filenames:
                self.assertIn(f"Delete `{filename}`", embed.description)
                self.assertTrue(self.exists(filename))
            await self.decide(view, message)
            await asyncio.wait_for(invoke, timeout=3)

        self.assertEqual(len(self.messages), 1)
        self.assertFalse(any(self.exists(filename) for filename in filenames))
        self.assertIn("tool_calls=5 tool_executions=3", logs.output[0])
        _, second, third, fourth = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        self.assertIn("rm file_one file_two file_three", loads(second["input"][0]["output"])["data"]["help"])
        error = loads(third["input"][0]["output"])["error"]
        self.assertEqual(error["code"], "INVALID_FILENAME")
        self.assertIn("space-separated filename list", error["message"])
        outputs = {item["call_id"]: loads(item["output"]) for item in fourth["input"]}
        self.assertEqual(tuple(outputs), filenames)
        self.assertEqual(outputs[filenames[0]]["data"]["effects"],
                         [{"effect": "delete", "file": name} for name in filenames])
        for filename in filenames[1:]:
            self.assertEqual(outputs[filename]["data"]["batch_call_id"], filenames[0])
            self.assertEqual(outputs[filename]["data"]["confirmation"], "approved")
            self.assertNotIn("effects", outputs[filename]["data"])

    async def test_cancelling_grouped_removals_blocks_later_individual_retries(self):
        for filename in ("first", "second"):
            self.write_file(filename, filename)
        self.sdk.responses.create.side_effect = [
            response(call("execute_command", dumps({"command": "rm first", "stdin": None}), "first"),
                     call("execute_command", dumps({"command": "rm second", "stdin": None}), "second"),
                     response_id="resp_grouped"),
            response(call("execute_command", dumps({"command": "rm second", "stdin": None}), "retry"),
                     response_id="resp_retry"),
            response(text="Deletion cancelled."),
        ]
        invoke = asyncio.create_task(self.prompt())
        self.addCleanup(invoke.cancel)
        view, message, embed, _ = await asyncio.wait_for(self.pending.get(), timeout=2)
        self.assertIn("Files deleted: **2**", embed.description)
        await self.decide(view, message, "Cancel")
        await asyncio.wait_for(invoke, timeout=3)

        self.assertEqual(len(self.messages), 1)
        self.assertTrue(self.exists("first"))
        self.assertTrue(self.exists("second"))
        _, second, third = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        self.assertEqual([loads(item["output"])["error"]["code"] for item in second["input"]],
                         ["USER_DENIED_OPERATION", "USER_DENIED_OPERATION"])
        self.assertEqual(loads(third["input"][0]["output"])["error"]["code"], "OPERATION_PREVIOUSLY_DENIED")

    def test_removal_groups_preserve_intervening_commands_and_file_limit(self):
        commands = [f"rm file_{index}" for index in range(MAX_OPERATION_FILES + 1)] + ["ls", "rm last_a", "rm last_b"]
        calls = [ToolCall(str(index), TERMINAL_TOOL.name, dumps({"command": command, "stdin": None}))
                 for index, command in enumerate(commands)]
        groups = list(group_removal_calls(self.session, calls))

        self.assertEqual([loads(call.arguments)["command"] for call, _ in groups],
                         ["rm " + " ".join(f"file_{index}" for index in range(MAX_OPERATION_FILES)),
                          f"rm file_{MAX_OPERATION_FILES}", "ls", "rm last_a last_b"])
        self.assertEqual([call.call_id for call in calls],
                         [member.call_id for call, grouped in groups for member in (call, *grouped)])

    async def test_cancel_and_expiration_block_alternate_destructive_effects(self):
        self.write_file("notes", "original")
        task, view, message, _, _ = await self.prompt_for("rm notes")
        await self.decide(view, message, "Cancel")
        self.assertEqual((await task).error["code"], "USER_DENIED_OPERATION")
        for command in ("rm NOTES", "echo > notes", "echo text | tee -o notes", "mv notes elsewhere"):
            self.assertEqual((await self.execute(command)).error["code"], "OPERATION_PREVIOUSLY_DENIED")
        self.assertEqual(self.read_file("notes"), "original")
        self.assertTrue((await self.execute("tee separate permitted")).success)
        self.reset(confirmations=ConfirmationLimits(timeout=0.02))
        expired = await self.execute("rm notes")
        self.assertEqual(expired.error["code"], "CONFIRMATION_EXPIRED")
        self.assertEqual((await self.execute("rm notes")).error["code"], "OPERATION_PREVIOUSLY_DENIED")
        self.assertTrue(self.exists("notes"))

    async def test_pipeline_overwrite_truncation_and_move_each_require_exact_approval(self):
        self.write_file("target", "old data")
        for command, after in (("echo new | tee -o target", "new\n"),
                               ("echo > target", "")):
            before = self.read_file("target")
            task, view, message, _, _ = await self.prompt_for(command)
            self.assertEqual(self.read_file("target"), before)
            await self.decide(view, message)
            self.assertEqual((await task).data["confirmation"], "approved")
            self.assertEqual(self.read_file("target"), after)
        self.write_file("source", "moved")
        task, view, message, embed, _ = await self.prompt_for("mv -f source target")
        self.assertIn("`source`", embed.description)
        await self.decide(view, message)
        self.assertTrue((await task).success)
        self.assertEqual(self.read_file("target"), "moved")
        self.assertFalse(self.exists("source"))

    async def test_preflight_failure_has_no_partial_writes_or_confirmation(self):
        self.write_file("notes", "original")
        result = await self.execute("rm notes missing")
        self.assertEqual(result.data["exit_code"], 2)
        self.assertEqual(result.data["effects"], [])
        self.assertEqual(self.read_file("notes"), "original")
        result = await self.execute("rm notes NOTES")
        self.assertEqual(result.error["code"], "UNSUPPORTED_OPERATION")
        result = await self.execute("cat missing | tee -o notes")
        self.assertEqual(result.data["exit_code"], 2)
        self.assertEqual(self.read_file("notes"), "original")
        self.ctx.send.assert_not_awaited()

    async def test_manual_mutation_during_wait_invalidates_approval(self):
        self.write_file("notes", "original")
        task, view, message, _, _ = await self.prompt_for("tee -o notes requested")
        self.assertTrue(tee(self.guild.id, "-o notes manual change").succeeded)
        await self.decide(view, message)
        result = await task
        self.assertEqual(result.error["code"], "FILESYSTEM_STATE_CHANGED")
        self.assertEqual(result.side_effect, "none")
        self.assertEqual(self.read_file("notes"), "manual change\n")
        self.assertIn("invalidated", message.edit.await_args.kwargs["embed"].footer.text)

    async def test_content_changes_invalidate_approval_even_with_matching_metadata(self):
        self.write_file("notes", "no\n")
        self.write_file("other", "unchanged\n")
        # Model a filesystem that retains the same size and timestamps after a rewrite.
        with patch("src.virtual_files.stamp", side_effect=lambda record: (*stamp(record)[:5], 0, 0)):
            task, view, message, embed, _ = await self.prompt_for("rm notes other")
            self.assertEqual(embed.fields, [])
            self.assertTrue(tee(self.guild.id, "-o notes go").succeeded)
            await self.decide(view, message)
            self.assertEqual((await task).error["code"], "FILESYSTEM_STATE_CHANGED")
            self.assertEqual(self.read_file("notes"), "go\n")

            retry, view, message, embed, _ = await self.prompt_for("rm notes other")
            self.assertEqual(embed.title, "Confirm updated terminal operation")
            notice, = embed.fields
            self.assertEqual(notice.name, "Why Approval Is Needed Again")
            self.assertIn("The contents of `notes` changed since your previous confirmation.", notice.value)
            self.assertIn("Your earlier approval was invalidated", notice.value)
            self.assertNotIn("`other`", notice.value)
            self.assertIn("Delete `other`", embed.description)
            self.assertTrue(self.exists("notes"))
            self.assertTrue(self.exists("other"))
            await self.decide(view, message)
            self.assertEqual((await retry).data["confirmation"], "approved")
        self.assertFalse(self.exists("notes"))
        self.assertFalse(self.exists("other"))

    async def test_recreated_destination_invalidates_fresh_approval(self):
        self.write_file("source", "new")
        self.write_file("target", "old")
        task, view, message, _, _ = await self.prompt_for("cp source target")
        self.assertTrue(rm(self.guild.id, "target").succeeded)
        await self.decide(view, message)
        self.assertEqual((await task).error["code"], "FILESYSTEM_STATE_CHANGED")

        task, view, message, embed, _ = await self.prompt_for("cp source target")
        self.assertIn("Create `target`", embed.description)
        self.assertIn("The file state changed or could not be verified", embed.fields[0].value)
        self.assertIn("Your earlier approval was invalidated", embed.fields[0].value)
        self.assertTrue(tee(self.guild.id, "target manual").succeeded)
        await self.decide(view, message)
        self.assertEqual((await task).error["code"], "FILESYSTEM_STATE_CHANGED")
        self.assertEqual(self.read_file("target"), "manual\n")

    async def test_concurrent_requesters_get_independent_approvals(self):
        self.write_file("notes", "original")
        left, view_left, message_left, _, _ = await self.prompt_for("tee -o notes first")
        other = SimpleNamespace(id=22, bot=False, display_name="Other")
        other_ctx = self.context_for(self.message(other, "$prompt Overwrite notes", message_id=42))
        other_ctx.send.side_effect = self.send
        other_scope = DiscordInvocation.from_context(self.cog.discord_settings, other_ctx, other_ctx.message, True)
        other_state = TerminalInvocation(ConfirmationLimits())
        other_session = AgentSession(other.id, self.guild.id, self.channel.id, 42, "gpt-6-luna",
                                     discord=other_scope, terminal=other_state, tools=(TERMINAL_TOOL,))
        other_dispatcher = ToolDispatcher(other_session)
        command = ToolCall("c1", "execute_command", dumps({"command": "tee -o notes second", "stdin": None}))
        right = asyncio.create_task(other_dispatcher.execute(other_ctx, command, can_continue=True))
        self.addCleanup(right.cancel)
        view_right, message_right, _, _ = await asyncio.wait_for(self.pending.get(), timeout=2)
        wrong_user = await self.decide(view_left, message_left, user_id=other.id)
        self.assertTrue(wrong_user.response.send_message.await_args.kwargs["ephemeral"])
        self.assertEqual(self.read_file("notes"), "original")

        await self.decide(view_left, message_left)
        self.assertTrue((await left).success)
        self.assertFalse(right.done())
        await self.decide(view_right, message_right, user_id=other.id)
        self.assertEqual((await right).error["code"], "FILESYSTEM_STATE_CHANGED")
        self.assertEqual(self.read_file("notes"), "first\n")
        self.assertEqual((self.state.confirmation_requests, other_state.confirmation_requests), (1, 1))

    async def test_source_recreation_and_changed_permissions_cancel_approved_plans(self):
        self.write_file("source", "same content")
        self.write_file("target", "original")
        task, view, message, _, _ = await self.prompt_for("cp source target")
        self.assertTrue(rm(self.guild.id, "source").succeeded)
        self.write_file("source", "same content")
        await self.decide(view, message)
        self.assertEqual((await task).error["code"], "FILESYSTEM_STATE_CHANGED")
        task, view, message, _, _ = await self.prompt_for("rm target")
        self.channel.permissions_for.return_value = Permissions(view_channel=True, read_message_history=True)
        await self.decide(view, message)
        self.assertEqual((await task).error["code"], "PERMISSION_DENIED")
        self.assertEqual(self.read_file("target"), "original")

    async def test_delivery_failure_and_invocation_cancellation_close_views(self):
        self.write_file("notes", "original")
        self.ctx.send.side_effect = RuntimeError("external send error")
        failed = await self.execute("rm notes")
        self.assertEqual(failed.error["code"], "CONFIRMATION_DELIVERY_FAILED")
        self.assertTrue(self.exists("notes"))
        self.reset()
        self.ctx.send.side_effect = self.send
        task, view, message, _, _ = await self.prompt_for("rm notes")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(all(button.disabled for button in view.children))
        self.assertIn("Invocation ended", message.edit.await_args.kwargs["embed"].footer.text)
        await self.decide(view, message)
        self.assertTrue(self.exists("notes"))

    async def test_batch_failure_reports_completed_failed_and_unattempted_effects(self):
        for name in ("one", "two", "three"):
            self.write_file(name, name)
        task, view, message, _, _ = await self.prompt_for("rm one two three")
        original = PlannedFiles.apply_effect

        def fail_middle(files, effect):
            if effect.target == "two":
                raise OSError("private path")
            return original(files, effect)

        with patch.object(PlannedFiles, "apply_effect", fail_middle):
            await self.decide(view, message)
            result = await task
        self.assertEqual(result.error["code"], "FILE_OPERATION_FAILED")
        self.assertEqual(result.side_effect, "uncertain")
        self.assertEqual(result.data["effects"], [{"effect": "delete", "file": "one"}])
        self.assertEqual(result.data["failed_effect"]["file"], "two")
        self.assertEqual(result.data["unattempted_effects"][0]["file"], "three")
        self.assertNotIn("private path", result.to_json())
        self.assertEqual((await self.execute("cat two")).data["stdout"], "two")
        self.assertEqual((await self.execute("rm two")).error["code"], "OPERATION_UNCERTAIN")

    async def test_confirmation_count_limit_is_independent_of_terminal_reads(self):
        self.reset(confirmations=ConfirmationLimits(max_requests=1))
        self.write_file("one", "a")
        self.write_file("two", "b")
        task, view, message, _, _ = await self.prompt_for("rm one")
        await self.decide(view, message)
        self.assertTrue((await task).success)
        self.assertEqual((await self.execute("rm two")).error["code"], "CONFIRMATION_LIMIT_EXCEEDED")
        self.assertEqual((await self.execute("cat two")).data["stdout"], "b")
        self.assertEqual(self.state.confirmation_requests, 1)

    async def test_confirmations_cannot_exceed_the_cumulative_wait_allowance(self):
        self.reset(confirmations=ConfirmationLimits(timeout=1, max_wait=0.04))
        self.write_file("one", "a")
        self.write_file("two", "b")
        first = await asyncio.wait_for(self.execute("rm one"), timeout=0.5)
        self.assertEqual(first.error["code"], "CONFIRMATION_EXPIRED")
        with self.session.pause_for_confirmation():
            await asyncio.sleep(0.06)
        second = await self.execute("rm two")
        self.assertEqual(second.error["code"], "CONFIRMATION_LIMIT_EXCEEDED")
        self.assertTrue(self.exists("one"))
        self.assertTrue(self.exists("two"))

    async def test_approval_pause_keeps_the_same_model_invocation(self):
        self.cog.agent_limits = AgentLimits(max_seconds=1.25)
        self.cog.confirmation_limits = ConfirmationLimits(timeout=4, max_wait=5)
        self.write_file("notes", "original")
        self.sdk.responses.create.side_effect = [
            response(call("execute_command", dumps({"command": "rm notes", "stdin": None}), "delete"), response_id="resp_delete"),
            response(text="Removed notes."),
        ]
        with self.assertLogs("discord.karn.agent", "INFO") as logs:
            invoke = asyncio.create_task(self.prompt())
            self.addCleanup(invoke.cancel)
            view, message, _, _ = await asyncio.wait_for(self.pending.get(), timeout=2)
            await asyncio.sleep(1.3)
            self.assertFalse(invoke.done())
            self.assertTrue(self.exists("notes"))
            await self.decide(view, message)
            await asyncio.wait_for(invoke, timeout=3)
        self.assertFalse(self.exists("notes"))
        second = self.sdk.responses.create.await_args.kwargs
        self.assertEqual(second["previous_response_id"], "resp_delete")
        self.assertEqual(loads(second["input"][0]["output"])["data"]["confirmation"], "approved")
        self.assertIn("confirmation_wait=", logs.output[0])
        self.assertNotIn("rm notes", logs.output[0])

    async def test_adaptive_discovery_native_and_terminal_continuations(self):
        self.write_file("notes", "real notes\n")
        self.sdk.responses.create.side_effect = [
            response(search_call(), call("get_command_help", dumps({"command": "cat"}), "help"), response_id="resp_help"),
            response(call("execute_command", dumps({"command": "cat notes", "stdin": None}), "read"),
                     call("configure_response", dumps({"reasoning_effort": "medium", "verbosity": None,
                                                       "reason": "analysis or synthesis"}), "adapt"), response_id="resp_read"),
            response(call("get_channel_info", dumps({"channel_id": None}), "channel"), response_id="resp_channel"),
            response(text="Read the requested file."),
        ]
        await self.prompt()
        first, second, third, fourth = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        self.assertIn("execute_command", {tool.get("name") for tool in first["tools"]})
        self.assertEqual(first["max_tool_calls"], 16)
        self.assertEqual(second["max_tool_calls"], 15)
        self.assertTrue(loads(second["input"][0]["output"])["data"]["agent_terminal_available"])
        self.assertEqual(loads(third["input"][0]["output"])["data"]["stdout"], "real notes\n")
        self.assertEqual(third["reasoning"]["effort"], "medium")
        self.assertNotIn("web_search", {tool["type"] for tool in third["tools"]})
        self.assertIn("triggering Discord message ID is 41", fourth["instructions"])
        self.ctx.send.assert_awaited_once()

    async def test_mixed_stylization_cannot_bypass_file_removal_confirmation(self):
        self.ctx.message.content = self.ctx.message.clean_content = "$prompt Please delete notes"
        self.write_file("notes", "unchanged")
        self.sdk.responses.create.side_effect = [
            response(call("stylize", dumps({"response": "Removed notes.", "instructions": "Be terse."}), "style"),
                     call("execute_command", dumps({"command": "rm notes", "stdin": None}), "delete"),
                     response_id="resp_mixed"),
            response(text="The removal was cancelled."),
        ]
        invoke = asyncio.create_task(self.prompt())
        self.addCleanup(invoke.cancel)
        view, message, _, _ = await asyncio.wait_for(self.pending.get(), timeout=2)
        self.assertTrue(self.exists("notes"))
        self.sdk.responses.create.assert_awaited_once()
        await self.decide(view, message, "Cancel")
        await asyncio.wait_for(invoke, timeout=3)
        self.assertTrue(self.exists("notes"))
        self.assertEqual(self.sdk.responses.create.await_count, 2)
        continuation = self.sdk.responses.create.await_args.kwargs
        self.assertEqual(continuation["previous_response_id"], "resp_mixed")
        errors = {item["call_id"]: loads(item["output"])["error"]["code"] for item in continuation["input"]}
        self.assertEqual(errors, {"style": "STYLIZE_MIXED_CALLS", "delete": "USER_DENIED_OPERATION"})

    async def test_denial_continues_and_blocks_a_model_selected_substitute(self):
        self.ctx.message.content = self.ctx.message.clean_content = "$prompt Please delete notes"
        self.write_file("notes", "unchanged")
        self.sdk.responses.create.side_effect = [
            response(call("execute_command", dumps({"command": "rm notes", "stdin": None}), "delete"),
                     response_id="resp_delete"),
            response(call("execute_command", dumps({"command": "echo > notes", "stdin": None}), "truncate"),
                     response_id="resp_truncate"),
            response(call("execute_command", dumps({"command": "cat notes", "stdin": None}), "read"),
                     response_id="resp_read"),
            response(text="The operation was cancelled. Notes are intact."),
        ]
        invoke = asyncio.create_task(self.prompt())
        self.addCleanup(invoke.cancel)
        view, message, _, _ = await asyncio.wait_for(self.pending.get(), timeout=2)
        await self.decide(view, message, "Cancel")
        await asyncio.wait_for(invoke, timeout=3)
        _, second, third, fourth = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        self.assertEqual(second["previous_response_id"], "resp_delete")
        self.assertEqual(loads(second["input"][0]["output"])["error"]["code"], "USER_DENIED_OPERATION")
        self.assertEqual(loads(third["input"][0]["output"])["error"]["code"], "OPERATION_PREVIOUSLY_DENIED")
        self.assertEqual(loads(fourth["input"][0]["output"])["data"]["stdout"], "unchanged")
        self.assertEqual(len(self.messages), 1)

    async def test_name_addressed_request_creates_and_reads_back_file_without_flag(self):
        request = ("Karn create a new file named agentcreated containing three lines: Alpha, Beta, and Gamma. "
                   "Read it back afterward to verify its contents.")
        self.ctx.message.content = self.ctx.message.clean_content = request
        self.bot.get_context = AsyncMock(return_value=self.ctx)
        contents = "Alpha\nBeta\nGamma"
        reply = "Created and verified `agentcreated`."
        self.sdk.responses.create.side_effect = [
            response(call("execute_command", dumps({"command": "tee agentcreated", "stdin": contents}), "create"),
                     response_id="resp_create"),
            response(call("execute_command", dumps({"command": "cat agentcreated", "stdin": None}), "read"),
                     response_id="resp_read"),
            response(text=reply),
        ]

        await self.cog.send_reply(self.ctx.message)

        self.bot.get_context.assert_awaited_once_with(self.ctx.message)
        first, second, third = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        self.assertIn("execute_command", {tool.get("name") for tool in first["tools"]})
        created = loads(second["input"][0]["output"])["data"]
        self.assertEqual(created["effects"], [{"effect": "create", "file": "agentcreated"}])
        self.assertEqual(created["confirmation"], "not_required")
        verified = loads(third["input"][0]["output"])["data"]
        self.assertEqual(verified["stdout"], f"{contents}\n")
        self.assertEqual(self.read_file("agentcreated"), f"{contents}\n")
        self.assertEqual(self.messages, [])
        self.assertEqual(self.ctx.send.await_args.args[0], reply)

    async def test_name_addressed_overwrite_waits_for_confirmation_and_replaces_contents(self):
        self.write_file("agenttest", "existing contents\n")
        request = "Karn Overwrite agenttest with the text 'new content'."
        self.ctx.message.content = self.ctx.message.clean_content = request
        self.bot.get_context = AsyncMock(return_value=self.ctx)
        self.sdk.responses.create.side_effect = [
            response(call("execute_command", dumps({"command": "tee -o agenttest", "stdin": "new content"}), "overwrite"),
                     response_id="resp_overwrite"),
            response(text="Replaced the contents of agenttest."),
        ]

        invoke = asyncio.create_task(self.cog.send_reply(self.ctx.message))
        self.addCleanup(invoke.cancel)
        view, message, embed, _ = await asyncio.wait_for(self.pending.get(), timeout=2)
        first = self.sdk.responses.create.await_args_list[0].kwargs
        self.assertIn("use tee -o FILE with the replacement text in stdin", first["instructions"])
        terminal = next(tool for tool in first["tools"] if tool.get("name") == "execute_command")
        self.assertIn("tee -o FILE", terminal["parameters"]["properties"]["command"]["description"])
        self.assertIn("tee -o agenttest", embed.description)
        self.assertIn("Overwrite `agenttest`", embed.description)
        self.assertEqual(self.read_file("agenttest"), "existing contents\n")

        await self.decide(view, message)
        await asyncio.wait_for(invoke, timeout=3)
        result = loads(self.sdk.responses.create.await_args.kwargs["input"][0]["output"])
        self.assertEqual(result["data"]["confirmation"], "approved")
        self.assertEqual(result["data"]["effects"], [{"effect": "overwrite", "file": "agenttest"}])
        self.assertEqual(self.read_file("agenttest"), "new content\n")
        self.assertEqual(len(self.messages), 1)

    async def test_legacy_write_flag_is_accepted_and_duplicate_call_id_does_not_append_twice(self):
        self.ctx.message.content = self.ctx.message.clean_content = "$prompt -w Append to notes"
        self.write_file("notes", "original\n")
        append = call("execute_command", dumps({"command": "tee notes appended", "stdin": None}), "same_call")
        self.sdk.responses.create.side_effect = [response(append, response_id="resp_1"), response(append, response_id="resp_2")]
        await self.prompt()
        self.assertEqual(self.read_file("notes"), "original\nappended\n")
        self.sdk.chat.completions.create.return_value = completion("answer")
        await self.cog.make_llm_request(self.ctx, inp_prompt="-w -c explain")
        self.assertNotIn("tools", self.sdk.chat.completions.create.await_args.kwargs)


class StorageApprovalTests(IsolatedAsyncioTestCase):
    def test_approval_cannot_cover_new_effects_added_after_issuance(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp) / "21"
            directory.mkdir()
            for name in ("first", "second"):
                (directory / f"{name}.txt").write_text(name)
            plan = PlannedFiles(21, deadline=monotonic() + 10, root=temp)
            plan.remove("first")
            authority = ("invocation", 1)
            approved = FileApproval(plan, authority)
            plan.remove("second")
            with self.assertRaisesRegex(VirtualFileError, "requires approval"):
                plan.commit(allow_writes=True, authority=authority, approval=approved)
            self.assertTrue((directory / "first.txt").exists())
            self.assertTrue((directory / "second.txt").exists())

    def test_commit_requires_bound_single_use_approval(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp) / "21"
            directory.mkdir()
            file = directory / "notes.txt"
            file.write_text("old")
            plan = PlannedFiles(21, deadline=monotonic() + 10, root=temp)
            plan.remove("notes")
            self.assertTrue(file.exists())
            with self.assertRaisesRegex(VirtualFileError, "requires approval"):
                plan.commit(allow_writes=True, authority=("invocation", 1))
            approved = FileApproval(plan, ("invocation", 1))
            with self.assertRaises(VirtualFileError):
                plan.commit(allow_writes=True, authority=("other", 1), approval=approved)
            completed, failed, _ = plan.commit(allow_writes=True, authority=("invocation", 1), approval=approved)
            self.assertIsNone(failed)
            self.assertEqual(len(completed), 1)
            self.assertFalse(file.exists())
            with self.assertRaises(VirtualFileError):
                plan.commit(allow_writes=True, authority=("invocation", 1), approval=approved)

    def test_active_and_absolute_deadlines_are_independent(self):
        state = TerminalInvocation(ConfirmationLimits(timeout=3, max_requests=2, max_wait=5))
        now = 101.0
        with patch("src.LLM.session.monotonic", side_effect=lambda: now):
            session = AgentSession(1, 2, 3, 4, "gpt-6-luna", limits=AgentLimits(max_seconds=4), terminal=state, started_at=100.0)
            self.assertEqual(session.remaining_seconds, 3)
            with session.pause_for_confirmation():
                now += 3
                self.assertEqual(session.remaining_seconds, 3)
            self.assertEqual(session.confirmation_wait, 3)
            self.assertEqual(session.remaining_confirmation_wait, 2)
            now += 2
            self.assertEqual(session.remaining_seconds, 1)
            with session.pause_for_confirmation():
                now += 3
                self.assertEqual(session.remaining_lifetime, 0)
                self.assertEqual(session.remaining_seconds, 0)
        self.assertEqual(AgentLimits().max_seconds, 240)
        self.assertEqual(AgentLimits().max_tool_calls, 32)
