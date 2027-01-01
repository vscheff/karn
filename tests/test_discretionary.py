import asyncio
from copy import copy
from dataclasses import replace
from json import dumps, loads
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call as mock_call, patch

from discord import ChannelType

from src.LLM.context import DISCRETIONARY_MSG, ENGAGED_MSG, GENESIS_MESSAGE, REQUEST_SCOPE_MSG, SCHEDULED_GENESIS
from src.LLM.discord_access import DiscordInvocation
from src.LLM.session import AgentLimits, AgentSession, ScheduledInvocation
from src.LLM.tools import DISENGAGE_TOOL, SILENCE_TOOL, Tool, ToolCall, ToolDispatcher
from tests.test_ai_cog import PromptTestCase
from tests.test_llm_agent import call, completion, response, typing
from tests.test_native_tools import generated, png, search_call
from tests.test_scheduled_task_tools import TaskConversation
from tests.test_scheduled_tasks import ScheduledFixture
from src.Cogs.AI import ERROR_MESSAGE


def silence(arguments="{}"):
    return call("remain_silent", arguments, "decline")


class ParticipationTests(PromptTestCase):
    def setUp(self):
        super().setUp()
        self.cog.force_discretionary_channel = None
        # Keep repeat deliveries in these probability tests on the ordinary discretionary path.
        self.cog.engagement_seconds = 0
        self.ctx.message.content = self.ctx.message.clean_content = "An ordinary conversation"
        self.ctx.typing = Mock(side_effect=typing)
        self.bot.get_context = AsyncMock(return_value=self.ctx)
        self.sdk.responses.create.return_value = response(silence())
        self.chances = self.cog.reply_chance
        self.roll = self.enterContext(patch("src.Cogs.AI.randint", return_value=1))
        self.voice = self.enterContext(patch("src.Cogs.AI.send_tts_if_in_vc"))
        self.cog.get_rude_messages = Mock(return_value=["shut up"])
        self.cog.get_nice_messages = Mock(return_value=["good job"])

    def message_in(self, channel_id, *, guild=None, kind=ChannelType.text):
        msg = self.message(self.author, "Another interesting discussion", message_id=channel_id + 100)
        msg.channel = copy(self.channel)
        msg.channel.id = channel_id
        msg.channel.type = kind
        msg.channel.guild = msg.guild = guild or self.guild
        self.channels[channel_id] = msg.channel
        return msg

    async def test_channel_guild_and_thread_rolls_and_increment_boundaries(self):
        self.cog.make_llm_request = AsyncMock()
        left, right = self.ctx.message, self.message_in(32)
        remote = self.message_in(33, guild=SimpleNamespace(id=22))
        thread = self.message_in(34, kind=ChannelType.public_thread)
        thread.channel.parent_id = left.channel.id
        self.roll.side_effect = [2, 0, 3, 2, 100, 0, 100, 1, 2, 0, 2, 1]
        for msg in (left, left, right, remote, thread, left, remote):
            await self.cog.send_reply(msg)
        self.assertEqual(self.roll.call_args_list, [
            mock_call(1, 100), mock_call(0, 1), mock_call(1, 100), mock_call(0, 2),
            mock_call(1, 100), mock_call(0, 1), mock_call(1, 100), mock_call(0, 1),
            mock_call(1, 100), mock_call(0, 1), mock_call(1, 100), mock_call(1, 100)])
        self.assertEqual([self.chances.get(i, 1) for i in (31, 32, 33, 34)], [2, 2, 1, 2])
        self.assertEqual([entry.kwargs["selection_chance"] for entry in self.cog.make_llm_request.await_args_list], [2, 1])
        self.assertEqual(self.bot.get_context.await_args_list, [mock_call(left), mock_call(remote)])
        self.chances[31] = 99
        self.roll.side_effect = [100, 0, 100]
        await self.cog.send_reply(left)
        await self.cog.send_reply(left)
        self.assertEqual(self.chances[31], 100)
        self.assertEqual(self.cog.make_llm_request.await_args.kwargs, {"prompted": False, "selection_chance": 100})

    async def test_forced_channel_still_checks_eligibility_and_both_ignore_settings(self):
        self.cog.force_discretionary_channel = "31"
        self.chances[31] = 24
        for text in ("a b", "word", "python++", "(team effort)++", "Karn--", "<@42> <@&44>", "<@!42> <#33>", "@here @everyone"):
            await self.cog.send_reply(self.message(self.author, text))
        self.conn.cursor.assert_not_called()
        cursor = self.conn.cursor.return_value
        cursor.fetchall.side_effect = [[(0,)], [], [(0,)]]
        for _ in range(2):
            await self.cog.send_reply(self.ctx.message)
        self.assertEqual(cursor.close.call_count, 2)
        self.assertEqual(self.chances, {31: 24})
        self.roll.assert_not_called()
        self.bot.get_context.assert_not_awaited()
        self.sdk.responses.create.assert_not_awaited()
        cursor.fetchall.side_effect = None
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.cog.send_reply(self.ctx.message)
        self.assertIn("selection_chance=24 forced=True", str(logs.output))
        self.roll.assert_not_called()
        self.sdk.responses.create.assert_awaited_once()
        self.ctx.send.assert_not_awaited()
        self.assertEqual(self.chances, {31: 24})
        self.roll.side_effect = [99, 0]
        await self.cog.send_reply(self.message_in(32))
        self.assertEqual(self.chances, {31: 24, 32: 2})

    async def test_gateway_keeps_commands_own_messages_bots_games_and_lines_on_existing_routes(self):
        with (patch.dict("os.environ", {"DISCORD_TOKEN": "mock-token", "CHATGPT_TOKEN": "mock-token"}),
              patch("dotenv.load_dotenv"), patch("src.sql.connect_to_sql_database"),
              patch.dict("sys.modules", {"src.cogs": SimpleNamespace(add_cogs=AsyncMock())})):
            module = run_path(str(Path(__file__).resolve().parents[1] / "bot.py"))
        handle = module["on_message"]
        self.bot.command_prefix = "$"
        self.bot.process_commands = AsyncMock()
        games = SimpleNamespace(wordle_listener=AsyncMock(side_effect=[True, False]))
        self.bot.get_cog.side_effect = {"AI": self.cog, "Games": games, "Rating": Mock()}.get
        line = AsyncMock(side_effect=[True, False, False])
        self.cog.send_reply = AsyncMock()
        with patch.dict(handle.__globals__, {"bot": self.bot, "send_line": line}):
            for author, content in ((self.bot_user, "Own scheduled report"), (self.author, ""),
                                    (self.author, "$schedule list"), (self.author, "$prompt Hello"),
                                    (self.author, "$ignore -c"), (self.author, "!custom line"), (self.author, "Wordle result")):
                await handle(self.message(author, content))
            self.cog.send_reply.assert_not_awaited()
            self.assertEqual(self.bot.process_commands.await_count, 3)
            bot_msg = self.message(SimpleNamespace(id=77, bot=True), "Calendar update")
            await handle(bot_msg)
            await handle(self.ctx.message)
            self.assertEqual(self.cog.send_reply.await_args_list, [mock_call(bot_msg), mock_call(self.ctx.message)])
        self.assertEqual(line.await_count, 3)

    async def test_dm_direct_name_and_mention_remain_prompted_and_bot_throttling_is_preserved(self):
        self.sdk.responses.create.return_value = response(text="A direct answer.")
        dm = self.message(self.author, "Hi")
        dm.guild = None
        dm.channel = SimpleNamespace(id=84, guild=None, type=ChannelType.private, recipient=self.author, history=self.channel.history)
        mention = self.message(self.author, "<@12>")
        mention.mentions = [self.bot_user]
        for msg in (dm, mention, self.message(self.author, "Karn, what happened?")):
            ctx = self.context_for(msg)
            ctx.typing = Mock(side_effect=typing)
            self.bot.get_context.return_value = ctx
            self.chances[msg.channel.id] = 18
            await self.cog.send_reply(msg)
            ctx.typing.assert_called_once()
            ctx.send.assert_awaited_once_with("A direct answer.")
            self.assertEqual(self.chances.get(msg.channel.id, 1), 1)
            request = self.sdk.responses.create.await_args.kwargs
            self.assertEqual(request["input"][0], GENESIS_MESSAGE)
            self.assertIn(REQUEST_SCOPE_MSG, request["instructions"])
            self.assertNotIn(DISCRETIONARY_MSG, request["instructions"])
            self.assertNotIn("remain_silent", {tool.get("name") for tool in request["tools"]})
        self.roll.assert_not_called()
        bot_msg = self.message(SimpleNamespace(bot=True, id=44, display_name="Calendar"), "Today at noon")
        self.bot.get_context.return_value = self.context_for(bot_msg)
        self.chances[31] = 23
        with patch.object(self.cog, "check_skip", return_value=True) as skip:
            await self.cog.send_reply(bot_msg)
        skip.assert_called_once()
        self.assertEqual(self.sdk.responses.create.await_count, 3)
        self.assertEqual(self.chances[31], 23)

    async def test_decline_is_a_single_successful_invisible_decision_with_history_and_no_tts(self):
        self.chances.update({31: 17, 90: 25})
        self.cog.agent_limits = AgentLimits(max_requests=1, max_tool_calls=1)
        self.history_messages.append(self.message(self.author, "Private setup for the joke", message_id=40))
        self.sdk.responses.create.return_value = response(silence(), text="This should never be sent.")
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.cog.send_reply(self.ctx.message)
        self.roll.assert_called_once_with(1, 100)
        self.sdk.responses.create.assert_awaited_once()
        request = self.sdk.responses.create.await_args.kwargs
        self.assertIn(DISCRETIONARY_MSG, request["instructions"])
        self.assertNotIn(REQUEST_SCOPE_MSG, request["instructions"])
        self.assertIn("Channel-specific instructions", dumps(request["input"]))
        self.assertIn("Private setup for the joke", dumps(request["input"]))
        tools = {t.get("name"): t for t in request["tools"]}
        self.assertEqual(tools["remain_silent"]["parameters"],
                         {"type": "object", "properties": {}, "required": [], "additionalProperties": False})
        self.assertNotIn("tool_choice", request)
        self.assertTrue(tools.keys().isdisjoint({"save_memory", "execute_command", "schedule_task", "update_reminder",
                                                  "monitor_result", "get_message_history"}))
        self.ctx.typing.assert_not_called()
        self.ctx.send.assert_not_awaited()
        self.voice.assert_not_awaited()
        self.assertEqual(self.chances, {31: 17, 90: 25})
        log = "\n".join(logs.output)
        for expected in ("mode=discretionary", "status=completed detail=remain_silent", "requests=1", "tool_calls=1",
                         "selection_chance=17", "decision=remain_silent delivered=False reset=False"):
            self.assertIn(expected, log)
        for private in ("blank_response", "WARNING", "Private setup for the joke", "This should never be sent.", self.ctx.message.content):
            self.assertNotIn(private, log)

    async def test_read_only_lookup_then_decline_keeps_mode_and_ordinary_dash_text(self):
        self.ctx.message.content = self.ctx.message.clean_content = "Use -c for this and -f examples"
        self.sdk.responses.create.side_effect = [
            response(call("readme", "{}", "inspect"), response_id="docs"), response(search_call(), silence())]
        self.chances[31] = 10
        await self.cog.send_reply(self.ctx.message)
        initial, continuation = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        for request in (initial, continuation):
            self.assertIn(DISCRETIONARY_MSG, request["instructions"])
            self.assertIn("remain_silent", {tool.get("name") for tool in request["tools"]})
        self.assertIn(self.ctx.message.content, dumps(initial["input"]))
        self.assertTrue(loads(continuation["input"][0]["output"])["success"])
        self.assertEqual(continuation["previous_response_id"], "docs")
        self.ctx.typing.assert_not_called()
        self.ctx.send.assert_not_awaited()
        self.sdk.chat.completions.create.assert_not_awaited()
        self.assertEqual(self.chances[31], 10)

    async def test_forced_silence_is_rejected_in_all_other_modes_and_on_mismatched_identity(self):
        scope = DiscordInvocation.from_context(self.cog.discord_settings, self.ctx, self.ctx.message, True)
        scheduled = ScheduledInvocation(1, "Run a task.", self.ctx.message.created_at, self.ctx.message.created_at)
        monitor = ScheduledInvocation(2, "Run a monitor.", self.ctx.message.created_at, self.ctx.message.created_at, monitoring={})
        for options in (dict(discord=scope), dict(discord=scope, chat_completion=True), dict(scheduled=scheduled),
                        dict(scheduled=monitor), dict()):
            session = AgentSession(11, 21, 31, 41, "gpt-6-luna", tools=(SILENCE_TOOL, DISENGAGE_TOOL), engaged=True, **options)
            for tool in session.tools:
                self.assertIsNone(tool.definition(session))
                denied = await ToolDispatcher(session).execute(self.ctx, ToolCall("test", tool.name, "{}"), can_continue=False)
                self.assertEqual(denied.error["code"], "TOOL_UNAVAILABLE")
        scope.prompted = False
        forged = AgentSession(13, 21, 31, 41, "gpt-6-luna", tools=(SILENCE_TOOL,), discord=scope)
        self.assertIsNone(SILENCE_TOOL.definition(forged))
        self.assertFalse((await ToolDispatcher(forged).execute(self.ctx, silence(), can_continue=True)).success)
        self.sdk.responses.create.side_effect = [response(silence()), response(text="Here is your answer.")]
        await self.prompt()
        first, last = [item.kwargs for item in self.sdk.responses.create.await_args_list]
        self.assertNotIn(DISCRETIONARY_MSG, first["instructions"])
        self.assertEqual(loads(last["input"][0]["output"])["error"]["code"], "UNKNOWN_TOOL")
        self.ctx.send.assert_awaited_once_with("Here is your answer.")
        self.assertEqual(self.ctx.typing.call_count, 2)

    async def test_mixed_calls_in_either_order_and_invalid_silence_do_not_dispatch_siblings(self):
        self.chances[31] = 25
        change = call("remind", '{"when":"tomorrow","message":"Ignored"}', "create")
        for turn in (response(change, silence()), response(silence(), change), response(silence('{"why":"because"}'))):
            self.sdk.responses.create.return_value = turn
            with self.assertLogs("discord.karn.agent", level="WARNING") as logs:
                await self.cog.send_reply(self.ctx.message)
            self.assertIn("status=invalid_silence", str(logs.output))
        self.bot.get_cog.assert_not_called()
        self.ctx.send.assert_not_awaited()
        self.assertEqual(self.sdk.responses.create.await_count, 3)
        self.assertEqual(self.chances[31], 25)
        self.sdk.responses.create.return_value = response(generated(png()), silence())
        await self.cog.send_reply(self.ctx.message)
        self.ctx.send.assert_not_awaited()
        self.assertEqual(self.chances[31], 25)

    async def test_prompted_and_discretionary_text_reset_only_after_a_confirmed_send(self):
        reply = "Let me know which side you're on. The other side has all the cookies."
        self.sdk.responses.create.return_value = response(text=reply)
        self.chances.update({31: 11, 32: 7})
        self.ctx.send.side_effect = OSError("Delivery failed.")
        with self.assertLogs("discord.karn.agent", level="INFO") as logs, self.assertRaises(OSError):
            await self.cog.send_reply(self.ctx.message)
        self.assertIn("delivered=False reset=False error=OSError", str(logs.output))
        self.assertEqual(self.chances, {31: 11, 32: 7})
        self.assertFalse(self.cog.discretionary_in_flight)
        self.ctx.send.reset_mock(side_effect=True)
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.cog.send_reply(self.ctx.message)
        self.ctx.send.assert_awaited_once_with(reply)
        self.assertIn("decision=participate delivered=True reset=True", str(logs.output))
        self.assertNotIn(reply, str(logs.output))
        self.assertEqual(self.chances, {32: 7})
        self.chances[31] = 16
        self.ctx.message.content = self.ctx.message.clean_content = "$prompt -c Hello"
        self.sdk.chat.completions.create.return_value = completion("A prompted response.")
        await self.prompt()
        self.assertEqual(self.chances, {32: 7})
        self.ctx.typing.assert_called_once()
        self.assertNotIn("tools", self.sdk.chat.completions.create.await_args.kwargs)

    async def test_partial_multi_message_delivery_resets_even_if_the_next_send_fails(self):
        self.chances[31] = 16
        self.sdk.responses.create.return_value = response(text="First part.\n" + "a" * 1995)
        self.ctx.send.side_effect = [None, OSError()]
        with self.assertRaises(OSError):
            await self.prompt()
        self.assertEqual(self.ctx.send.await_count, 2)
        self.assertEqual(self.chances.get(31, 1), 1)

    async def test_special_conversational_reply_resets_only_after_contribution(self):
        msg = self.message(self.author, "Good job Karn")
        msg.add_reaction = AsyncMock()
        msg.channel.send = AsyncMock(side_effect=[OSError(), None])
        self.chances[31] = 16
        with patch("src.Cogs.AI.get_random_response", return_value="Thanks!"):
            with self.assertRaises(OSError):
                await self.cog.send_reply(msg)
            self.assertEqual(self.chances[31], 16)
            await self.cog.send_reply(msg)
        self.assertEqual(self.chances.get(31, 1), 1)
        self.roll.assert_not_called()
        self.sdk.responses.create.assert_not_awaited()

    async def test_blank_failure_incomplete_and_budget_exhaustion_preserve_chance(self):
        self.chances[31] = 14
        self.cog.agent_limits = AgentLimits(max_requests=1)
        for result, status in ((response(), "blank_response"), (RuntimeError("private error"), "error"),
                               (response(status="incomplete"), "incomplete_response"),
                               (response(call("readme", "{}", "read")), "budget_exhausted")):
            self.sdk.responses.create.side_effect = [result]
            with self.assertLogs("discord.karn.agent", level="WARNING") as logs:
                await self.cog.send_reply(self.ctx.message)
            self.assertIn("status=" + status, str(logs.output))
            self.assertNotIn("private error", str(logs.output))
            self.assertEqual(self.chances[31], 14)
        self.ctx.send.assert_awaited_once_with(ERROR_MESSAGE)
        self.ctx.send.reset_mock()
        self.sdk.responses.create.side_effect = RuntimeError("private error")
        await self.prompt()
        self.ctx.send.assert_awaited_once()
        self.assertEqual(self.chances[31], 14)

    async def test_delivered_tools_reset_immediately_and_late_declines_cannot_hide_them(self):
        async def send_card(send, query):
            await send("A result for " + query)
            return 1, None

        self.bot.get_cog.return_value = SimpleNamespace(send_cards=send_card)
        card = call("card", '{"query":"Lotus"}', "card")
        for last in (response(), response(silence()), RuntimeError("failed follow-up")):
            self.chances[31] = 13
            self.ctx.send.reset_mock()

            async def provide(**request):
                if "previous_response_id" not in request:
                    return response(card, response_id="card_result")
                self.assertEqual(self.chances.get(31, 1), 1)
                self.assertNotIn("remain_silent", {tool.get("name") for tool in request["tools"]})
                self.chances[31] = 2
                if isinstance(last, Exception):
                    raise last
                return last

            self.sdk.responses.create.side_effect = provide
            with self.assertLogs("discord.karn.agent", level="INFO") as logs:
                await self.cog.send_reply(self.ctx.message)
            self.assertEqual(self.chances[31], 2)
            self.ctx.send.assert_awaited_once_with("A result for Lotus")
            self.assertIn("delivered=True reset=True", str(logs.output))
            self.assertNotIn("detail=remain_silent", str(logs.output))

    async def test_native_delivery_and_uncertainty_are_preserved(self):
        self.chances[31] = 6
        self.sdk.responses.create.return_value = response(generated(png()))
        await self.cog.send_reply(self.ctx.message)
        self.ctx.send.assert_awaited_once()
        self.assertIn("file", self.ctx.send.await_args.kwargs)
        self.assertEqual(self.chances.get(31, 1), 1)
        self.ctx.send.reset_mock()
        self.ctx.send.side_effect = [OSError(), None]
        self.chances[31] = 7
        self.sdk.responses.create.side_effect = [response(generated(png()), call("readme", "{}", "docs")), response(silence())]
        await self.cog.send_reply(self.ctx.message)
        self.assertIn("couldn't confirm delivery", self.ctx.send.await_args.args[0])
        self.assertEqual(self.chances[31], 7)

    async def test_silence_cannot_mask_unreported_completed_or_uncertain_changes(self):
        for effect in ("completed", "uncertain"):
            async def change(ctx, execution):
                execution.result.side_effect = effect

            self.ctx.send.reset_mock()
            self.chances[31] = 21
            self.sdk.responses.create.side_effect = [response(call("change", "{}", "effect")), response(silence())]
            with patch("src.Cogs.AI.TOOLS", (Tool("change", "Test change", {}, change, external_effect=True),)):
                await self.cog.send_reply(self.ctx.message)
            self.ctx.send.assert_awaited_once()
            self.assertIn("confirmed changes" if effect == "completed" else "couldn't confirm all actions",
                          self.ctx.send.await_args.args[0])
            self.assertEqual(self.chances[31], 21)

    async def test_burst_guard_is_channel_local_and_never_blocks_a_prompt(self):
        started, release = asyncio.Event(), asyncio.Event()
        self.chances.update({31: 10, 32: 7})
        other = self.context_for(self.message_in(32))
        prompt = self.context_for(self.message(self.author, "Karn, are you there?", message_id=99))
        contexts = {ctx.message.id: ctx for ctx in (self.ctx, other, prompt)}
        self.bot.get_context.side_effect = lambda msg: contexts[msg.id]

        async def provide(**request):
            if DISCRETIONARY_MSG not in request["instructions"]:
                return response(text="I'm here.")
            if not started.is_set():
                started.set()
                await release.wait()
                return response(silence())
            return response(text="Other channel.")

        self.sdk.responses.create.side_effect = provide
        first = asyncio.create_task(self.cog.send_reply(self.ctx.message))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await self.cog.send_reply(self.message(self.author, "Still talking", message_id=88))
            await asyncio.wait_for(self.cog.send_reply(other.message), 2)
            self.assertEqual(self.chances, {31: 10})
            await asyncio.wait_for(self.cog.send_reply(prompt.message), 2)
            self.assertEqual(self.chances, {})
            self.chances[31] = 5
        finally:
            release.set()
            await first
        self.assertEqual(self.roll.call_count, 2)
        self.assertEqual(self.sdk.responses.create.await_count, 3)
        self.ctx.send.assert_not_awaited()
        other.send.assert_awaited_once_with("Other channel.")
        prompt.send.assert_awaited_once_with("I'm here.")
        self.assertEqual(self.chances, {31: 5})
        self.assertFalse(self.cog.discretionary_in_flight)

    async def test_cancelled_evaluation_releases_only_its_own_slot(self):
        self.chances[31] = 9
        self.cog.discretionary_in_flight.add(99)
        self.sdk.responses.create.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.cog.send_reply(self.ctx.message)
        self.assertEqual(self.cog.discretionary_in_flight, {99})
        self.assertEqual(self.chances[31], 9)
        self.sdk.responses.create.side_effect = None
        await self.cog.send_reply(self.ctx.message)
        self.assertEqual(self.sdk.responses.create.await_count, 2)
        self.ctx.send.assert_not_awaited()


class ScheduledParticipationTests(TaskConversation, ScheduledFixture):
    async def test_reports_and_notifications_cannot_decline_or_reset_conversation_chance(self):
        self.runner.ai = self.conversation
        self.conversation.reply_chance[31] = 9
        monitor = replace(self.task, id=2, notification_criteria="A new release is published.")
        report = {"outcome": "notify", "observation": "Released 2.0.", "notification": "Version 2.0 is out."}
        self.sdk.responses.create.side_effect = [
            response(silence(), response_id="task"), response(text="Scheduled report."),
            response(silence(), response_id="monitor"), response(call("monitor_result", dumps(report), "notify")),
        ]
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.runner.execute(self.task)
            await self.runner.execute(monitor)
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertEqual(self.conversation.reply_chance, {31: 9})
        self.assertFalse(self.conversation.engagements)
        for mode in ("scheduled", "monitoring"):
            self.assertIn("mode=" + mode, str(logs.output))
        for index, request in enumerate(self.sdk.responses.create.await_args_list):
            self.assertTrue({"remain_silent", "disengage"}.isdisjoint(tool.get("name") for tool in request.kwargs["tools"]))
            self.assertNotIn(DISCRETIONARY_MSG, request.kwargs["instructions"])
            self.assertNotIn(ENGAGED_MSG, request.kwargs["instructions"])
            instructions = request.kwargs["instructions"]
            for name in ("get_server_settings", "execute_command", "Use card", "Karn posts generated images and files"):
                self.assertNotIn(name, instructions)
            self.assertIn("get_capabilities", instructions)
            self.assertIn("get_version", instructions)
            self.assertIn("respect authorization failures", instructions)
            if index % 2:
                self.assertEqual(loads(request.kwargs["input"][0]["output"])["error"]["code"], "UNKNOWN_TOOL")
            else:
                self.assertEqual(request.kwargs["input"][0], SCHEDULED_GENESIS)
                self.assertNotIn("Your personality is your own", request.kwargs["input"][0]["content"])
                self.assertIn("You have no moderation capabilities", request.kwargs["input"][0]["content"])
                genesis = request.kwargs["input"][0]["content"]
                self.assertNotIn("Discord messages from users are JSON records", genesis)
                self.assertNotIn("Follow channel-specific developer messages", genesis)
                self.assertIn("only when explicitly requested as part of the answer", genesis)
                self.assertIn("authorization, privacy, and tool execution still apply", genesis)
