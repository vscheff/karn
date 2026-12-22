import asyncio
from copy import copy
from json import dumps, loads
from os import environ
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call as mock_call, patch

from discord import ChannelType
from httpx2 import AsyncClient, MockTransport, Response
from openai import AsyncOpenAI

from src.LLM.client import OpenAIClient
from src.LLM.context import DISCRETIONARY_MSG, ENGAGED_MSG, GENESIS_MESSAGE, REQUEST_SCOPE_MSG
from src.LLM.discord_access import DiscordInvocation
from src.LLM.session import AgentLimits, AgentSession
from src.LLM.tools import DISENGAGE_TOOL, Tool, ToolDispatcher
from tests.test_ai_cog import AI, PromptTestCase, Reminders
from tests.test_llm_agent import call, completion, response, typing
from tests.test_native_tools import generated, png


def decision(name="disengage", arguments="{}"):
    return call(name, arguments, "decision")


class EngagementTests(PromptTestCase):
    def setUp(self):
        with patch.dict(environ, {"AGENT_ENGAGEMENT_SECONDS": "", "AGENT_FORCE_DISCRETIONARY_CHANNEL_ID": ""}):
            super().setUp()
        self.clock = self.enterContext(patch("src.Cogs.AI.monotonic", return_value=100.0))
        self.roll = self.enterContext(patch("src.Cogs.AI.randint", return_value=1))
        self.voice = self.enterContext(patch("src.Cogs.AI.send_tts_if_in_vc"))
        self.responses = self.sdk.responses.create
        self.responses.return_value = response(decision("remain_silent"))
        self.windows = self.cog.engagements
        self.chances = self.cog.reply_chance
        self.other = SimpleNamespace(id=13, bot=False, display_name="Eva")
        self.contexts = {}
        self.bot.get_context = AsyncMock(side_effect=lambda msg: self.contexts[msg.id])
        self.cog.get_nice_messages = Mock(return_value=["good job"])
        self.cog.get_rude_messages = Mock(return_value=["shut up"])

    def context(self, content, *, author=None, channel=None):
        message = self.message(author or self.author, content, message_id=50 + len(self.contexts))
        if channel:
            message.channel, message.guild = channel, channel.guild
        ctx = self.context_for(message)
        ctx.typing = Mock(side_effect=typing)
        self.contexts[message.id] = ctx
        return ctx

    async def send(self, content, **kwargs):
        ctx = self.context(content, **kwargs)
        await self.cog.send_reply(ctx.message)
        return ctx

    def test_duration_configuration_and_validation(self):
        self.assertEqual(self.cog.engagement_seconds, 180)
        with patch.dict(environ), patch("src.Cogs.AI.OpenAIClient"):
            environ.pop("AGENT_ENGAGEMENT_SECONDS", None)
            self.assertEqual(AI(self.bot, self.conn).engagement_seconds, 180)
            for value in ("0", "60", "1.5"):
                environ["AGENT_ENGAGEMENT_SECONDS"] = value
                self.assertEqual(AI(self.bot, self.conn).engagement_seconds, float(value))
            for value in ("-1", "nan", "inf", "bad"):
                environ["AGENT_ENGAGEMENT_SECONDS"] = value
                with self.assertRaises(ValueError):
                    AI(self.bot, self.conn)

    async def test_prompt_followup_and_refresh_start_at_delivery_with_fresh_requester_and_history(self):
        async def posted(*args, **kwargs):
            self.assertFalse(self.windows)
            self.clock.return_value = 110

        self.ctx.send.side_effect = posted
        self.chances[31] = 20
        self.responses.side_effect = [response(text="Indexes help reads."), response(text="Writes update the index.")]
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.prompt()
            self.assertEqual(self.windows[31].expires_at, 290)
            self.assertFalse(self.chances)
            self.clock.return_value = 230
            self.history_messages.insert(0, self.message(self.bot_user, "Indexes help reads.", message_id=45))
            follow = self.context("What about writes?", author=self.other)
            follow.send.side_effect = lambda *args, **kwargs: setattr(self.clock, "return_value", 240)
            await self.cog.send_reply(follow.message)
        self.assertEqual(self.windows[31].expires_at, 420)
        self.roll.assert_not_called()
        follow.typing.assert_not_called()
        follow.send.assert_awaited_once_with("Writes update the index.")
        first, second = [entry.kwargs for entry in self.responses.await_args_list]
        self.assertIn(REQUEST_SCOPE_MSG, first["instructions"])
        self.assertIn(ENGAGED_MSG, second["instructions"])
        self.assertNotIn("previous_response_id", second)
        self.assertIn("requesting Discord user ID is 13", second["instructions"])
        self.assertIn("Indexes help reads.", dumps(second["input"]))
        self.assertIn("Channel-specific instructions", dumps(second["input"]))
        self.assertEqual(first["reasoning"], second["reasoning"])
        trigger = loads(second["input"][-1]["content"][0]["text"])
        self.assertEqual((trigger["triggering_request"], trigger["author_id"]), (True, "13"))
        for field in ("engagement=established", "engagement=refreshed", "mode=engaged", "remaining_seconds=60.000",
                      "engagement_active=True", "probability_bypassed=True", "engagement_seconds=180"):
            self.assertIn(field, str(logs.output))
        self.assertNotIn("Indexes help reads.", str(logs.output))

    async def test_discretionary_delivery_engages_and_exact_expiry_resumes_normal_rolls(self):
        self.responses.side_effect = [response(text="A new thought."), response(decision("remain_silent"))]
        await self.send("A discussion starts")
        self.assertEqual(self.windows[31].expires_at, 280)
        first = self.responses.await_args.kwargs
        self.assertIn(DISCRETIONARY_MSG, first["instructions"])
        self.assertNotIn("disengage", {item.get("name") for item in first["tools"]})
        self.chances[31] = 8
        self.clock.return_value = 279.99
        await self.send("No.")
        self.assertEqual(self.windows[31].expires_at, 280)
        self.clock.return_value = 280
        await self.send("How?")
        self.assertFalse(self.windows)
        self.assertEqual(self.chances[31], 8)
        self.roll.side_effect = [9, 0]
        await self.send("Another topic")
        self.assertEqual(self.roll.call_args_list, [mock_call(1, 100), mock_call(1, 100), mock_call(0, 8)])
        self.assertEqual(self.chances[31], 9)
        self.assertEqual(self.responses.await_count, 2)

    async def test_disabled_keeps_ordinary_routes_and_explicit_precedence(self):
        self.cog.engagement_seconds = 0
        self.responses.return_value = response(text="Answer.")
        await self.prompt()
        await self.send("Why?")
        await self.send("Two words")
        self.roll.assert_called_once_with(1, 100)
        self.assertEqual(self.responses.await_count, 2)
        self.assertFalse(self.windows)
        self.assertIn(DISCRETIONARY_MSG, self.responses.await_args.kwargs["instructions"])

    async def test_explicit_invocations_skip_engagement_and_refresh_once_even_if_ignored(self):
        self.cog.contribution_delivered(31)
        self.conn.cursor.return_value.fetchall.return_value = [(0,)]
        self.cog.read_channel_context = Mock(return_value=[])
        self.responses.return_value = response(text="Here.")
        self.clock.return_value = 115
        addressed = await self.send("Karn, are you there?")
        mentioned = self.context("<@12>", author=self.other)
        mentioned.message.mentions = [self.bot_user]
        await self.cog.send_reply(mentioned.message)
        for ctx in (addressed, mentioned):
            ctx.typing.assert_called_once()
            ctx.send.assert_awaited_once_with("Here.")
        self.assertEqual(self.responses.await_count, 2)
        for request in self.responses.await_args_list:
            self.assertIn(REQUEST_SCOPE_MSG, request.kwargs["instructions"])
            self.assertNotIn(ENGAGED_MSG, request.kwargs["instructions"])
            self.assertTrue({"remain_silent", "disengage"}.isdisjoint(tool.get("name") for tool in request.kwargs["tools"]))
        self.assertEqual(self.windows[31].expires_at, 295)
        self.clock.return_value = 120
        self.ctx.message.content = self.ctx.message.clean_content = "$prompt -c Hello"
        self.sdk.chat.completions.create.return_value = completion("Hi!")
        await self.prompt()
        self.sdk.chat.completions.create.assert_awaited_once()
        self.assertEqual(self.windows[31].expires_at, 300)
        self.roll.assert_not_called()

    async def test_short_messages_qualify_but_opt_out_votes_and_tags_are_still_excluded(self):
        self.cog.contribution_delivered(31)
        window = self.windows[31]
        self.clock.return_value = 130
        self.chances[31] = 12
        for content in ("python++", "(team effort)--", "Karn++", "<@13>", "<@&81> <#12>", "@here", "   "):
            await self.send(content)
        self.conn.cursor.assert_not_called()
        cursor = self.conn.cursor.return_value
        cursor.fetchall.side_effect = [[(0,)], [], [(0,)]]
        await self.send("How?")
        await self.send("No.")
        self.responses.assert_not_awaited()
        cursor.fetchall.side_effect = None
        for content in ("No.", "Why?", "?", "Continue.", "a b"):
            await self.send(content)
        self.assertEqual(self.responses.await_count, 5)
        self.assertIs(self.windows[31], window)
        self.assertEqual(self.chances[31], 12)
        self.roll.assert_not_called()

    async def test_serialized_participation_guidance_and_persona_across_modes_and_continuations(self):
        persona = "Speak like a pirate. Work your treasure map into every reply."
        self.cog.read_channel_context = Mock(return_value=[persona])
        self.history_messages.insert(0, self.message(self.bot_user, "TCP provides ordered delivery.", message_id=43))
        requests = []
        settings = {"reasoning_effort": None, "verbosity": "high", "reason": "deliverable detail"}
        calls = iter([("configure_response", settings), ("remain_silent", {}),
                      ("configure_response", settings), ("disengage", {})])

        def provider(request):
            requests.append(loads(request.content))
            action = next(calls, None)
            if action:
                name, arguments = action
                item = {"type": "function_call", "name": name, "arguments": dumps(arguments),
                        "call_id": f"call_{len(requests)}", "status": "completed"}
            else:
                item = {"type": "message", "role": "assistant", "id": "msg_answer", "status": "completed",
                        "content": [{"type": "output_text", "text": "Aye, here's the map.", "annotations": []}]}
            return Response(200, json={"id": f"resp_{len(requests)}", "status": "completed", "output": [item]})

        async with AsyncOpenAI(api_key="mock-karn-key", base_url="https://example.test/v1", max_retries=0,
                               http_client=AsyncClient(transport=MockTransport(provider))) as sdk:
            self.cog.agent.client = OpenAIClient(sdk)
            invitation = await self.send("Anyone playing tonight?", author=self.other)
            self.assertEqual(len(requests), 2)
            self.cog.contribution_delivered(31)
            follow = await self.send("Anyone playing tonight?", author=self.other)
            self.assertEqual(len(requests), 4)
            self.assertFalse(self.windows)
            await self.prompt()

        invitation.send.assert_not_awaited()
        follow.send.assert_not_awaited()
        self.ctx.send.assert_awaited_once_with("Aye, here's the map.")
        self.assertEqual(len(requests), 5)
        ordinary, continued, engaged, follow_up, prompted = requests
        for first in (ordinary, engaged, prompted):
            self.assertNotIn("previous_response_id", first)
            self.assertEqual(first["input"][1], {"role": "developer", "content": persona})
        self.assertEqual(prompted["input"][0], GENESIS_MESSAGE)
        self.assertNotIn("Decide whether to speak", prompted["input"][0]["content"])
        self.assertIn(REQUEST_SCOPE_MSG, prompted["instructions"])
        self.assertNotIn(DISCRETIONARY_MSG, prompted["instructions"])
        self.assertNotIn(ENGAGED_MSG, prompted["instructions"])
        self.assertTrue({"remain_silent", "disengage"}.isdisjoint(tool.get("name") for tool in prompted["tools"]))

        self.assertEqual(continued["previous_response_id"], "resp_1")
        self.assertEqual(follow_up["previous_response_id"], "resp_3")
        for first, last, guidance in ((ordinary, continued, DISCRETIONARY_MSG), (engaged, follow_up, ENGAGED_MSG)):
            general = first["input"][0]["content"]
            self.assertTrue(general.endswith(prompted["input"][0]["content"]))
            prefix = " ".join(general.split())
            self.assertTrue(prefix.startswith("Decide whether to speak before applying reply and persona instructions"))
            self.assertIn("Have enough self-respect to stand up for yourself.", prefix)
            self.assertIn("respect clear requests to stop", prefix)
            self.assertIn("A running joke alone isn't a reason to join in", prefix)
            self.assertNotIn("engage with what they brought up", prefix)
            for request in (first, last):
                self.assertIn(guidance, request["instructions"])
                self.assertIn("Confirm created reminders from verified results", request["instructions"])
                self.assertNotIn("tool_choice", request)
                tools = {tool.get("name"): tool for tool in request["tools"]}
                self.assertIn("engagement window unchanged", tools["remain_silent"]["description"])
                if guidance == ENGAGED_MSG:
                    self.assertIn("who's talking to whom", request["instructions"])
                    self.assertIn("make plans among themselves", request["instructions"])
                    self.assertIn("return to normal selection", tools["disengage"]["description"])
                else:
                    self.assertNotIn(ENGAGED_MSG, request["instructions"])
                    self.assertNotIn("disengage", tools)

    async def test_silent_choices_are_terminal_after_read_only_work(self):
        self.cog.contribution_delivered(31)
        self.cog.agent_limits = AgentLimits(max_requests=2, max_tool_calls=2)
        self.chances[31] = 11
        self.clock.return_value = 150
        self.responses.side_effect = [
            response(call("readme", "{}", "inspect"), response_id="docs"),
            response(decision("remain_silent"), text="Do not post this."),
            response(decision(), text="No goodbye."),
        ]
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            first = await self.send("Really?")
            self.assertEqual(self.windows[31].expires_at, 280)
            last = await self.send("Thanks.")
        self.assertFalse(self.windows)
        for ctx in (first, last):
            ctx.send.assert_not_awaited()
            ctx.typing.assert_not_called()
        self.voice.assert_not_awaited()
        self.roll.assert_not_called()
        self.assertEqual(self.chances[31], 11)
        self.assertEqual(self.responses.await_count, 3)
        for i, entry in enumerate(self.responses.await_args_list):
            request = entry.kwargs
            self.assertEqual(request.get("previous_response_id"), "docs" if i == 1 else None)
            self.assertIn(ENGAGED_MSG, request["instructions"])
            self.assertNotIn(DISCRETIONARY_MSG, request["instructions"])
            tools = {t.get("name"): t for t in request["tools"]}
            for name in ("remain_silent", "disengage"):
                self.assertEqual(tools[name]["parameters"], {"type": "object", "additionalProperties": False,
                                                           "properties": {}, "required": []})
        for field in ("status=completed detail=disengage", "decision=remain_silent", "engagement=preserved",
                      "decision=disengage delivered=False reset=False", "engagement=terminated stale=False"):
            self.assertIn(field, str(logs.output))
        self.roll.side_effect = [100, 1]
        await self.send("No.")
        await self.send("What next?")
        self.assertEqual(self.roll.call_args_list, [mock_call(1, 100), mock_call(0, 11)])

    async def test_forced_disengage_requires_matching_engaged_trigger_at_execution(self):
        scope = DiscordInvocation.from_context(self.cog.discord_settings, self.ctx, self.ctx.message, False)
        for engaged, user in ((False, 11), (True, 13)):
            session = AgentSession(user, 21, 31, 41, "gpt-6-luna", discord=scope, engaged=engaged, tools=(DISENGAGE_TOOL,))
            self.assertIsNone(DISENGAGE_TOOL.definition(session))
            denied = await ToolDispatcher(session).execute(self.ctx, decision(), can_continue=True)
            self.assertEqual(denied.error["code"], "TOOL_UNAVAILABLE")
        self.responses.return_value = response(decision())
        with self.assertLogs("discord.karn.agent", level="WARNING") as logs:
            await self.send("An ordinary conversation")
        self.assertIn("status=invalid_silence detail=UNKNOWN_TOOL", str(logs.output))

    async def test_conflicts_and_bad_arguments_cannot_disengage_or_execute_siblings(self):
        self.cog.contribution_delivered(31)
        window = self.windows[31]
        change = call("remind", '{"when":"tomorrow","message":"Do not send"}', "change")
        for turn in (response(change, decision()), response(decision(), change),
                     response(decision(), call("remain_silent", "{}", "second")), response(decision(arguments='{"reason":"x"}'))):
            self.responses.return_value = turn
            with self.assertLogs("discord.karn.agent", level="WARNING") as logs:
                ctx = await self.send("Really?")
            ctx.send.assert_not_awaited()
            self.assertIn("status=invalid_silence", str(logs.output))
            self.assertIs(self.windows[31], window)
        self.bot.get_cog.assert_not_called()
        self.assertEqual(self.responses.await_count, 4)

    async def test_completed_or_uncertain_effects_require_a_report_even_with_disengage(self):
        self.cog.contribution_delivered(31)
        window = self.windows[31]
        for effect in ("completed", "uncertain"):
            async def change(ctx, execution):
                execution.result.side_effect = effect

            self.responses.side_effect = [response(call("change", "{}", "action")), response(decision())]
            with patch("src.Cogs.AI.TOOLS", (Tool("change", "Test change", {}, change, external_effect=True),)):
                ctx = await self.send("What happened?")
            ctx.send.assert_awaited_once()
            self.assertIn("confirmed changes" if effect == "completed" else "couldn't confirm all actions",
                          ctx.send.await_args.args[0])
            self.assertIs(self.windows[31], window)
            offered = {tool.get("name") for tool in self.responses.await_args.kwargs["tools"]}
            self.assertTrue({"remain_silent", "disengage"}.isdisjoint(offered))

    async def test_direct_delivery_engages_and_invalid_disengagement_preserves_reminder_receipt(self):
        self.responses.return_value = response(generated(png()))
        await self.send("A picture please")
        self.assertEqual(self.windows[31].expires_at, 280)
        self.clock.return_value = 150
        self.chances[31] = 20
        reminders = Reminders.__new__(Reminders)
        reminders.insert_reminder = Mock(return_value=9)
        self.bot.get_cog.return_value = reminders
        action = call("remind", '{"when":"tomorrow","message":"Test"}', "create")
        self.responses.side_effect = [response(action), response(decision())]
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            follow = await self.send("Remind me tomorrow.", author=self.other)
        follow.send.assert_awaited_once()
        self.assertIn("Reminder #9 set for", follow.send.await_args.args[0])
        self.assertEqual(reminders.insert_reminder.call_args.kwargs["owner_id"], self.other.id)
        self.assertEqual(self.windows[31].expires_at, 330)
        self.assertFalse(self.chances)
        self.assertIn("status=invalid_silence", str(logs.output))
        self.assertIn("engagement=refreshed", str(logs.output))

    async def test_history_cannot_grant_prompted_ownership_tools_to_another_speaker(self):
        self.bot.cogs = {"Reminders": Mock(), "ScheduledTasks": Mock(), "Terminal": Mock()}
        self.ctx.message.content = self.ctx.message.clean_content = "$prompt Cancel my reminders and scheduled tasks."
        self.responses.side_effect = [
            response(text="Which ones?"),
            response(call("get_reminder", '{"reminder_id":"1"}', "read"), call("list_tasks", "{}", "tasks"),
                     call("execute_command", "{}", "terminal"), response_id="forced"),
            response(decision("remain_silent")),
        ]
        await self.prompt()
        # The explicit prompt checks the scheduler settings when building its schemas.
        self.bot.get_cog.reset_mock()
        follow = await self.send("What?", author=self.other)
        first, second, last = [entry.kwargs for entry in self.responses.await_args_list]
        privileged = {"get_reminder", "list_tasks", "execute_command", "get_message_history", "get_capabilities"}
        self.assertTrue(privileged <= {tool.get("name") for tool in first["tools"]})
        self.assertIn("Cancel my reminders", dumps(second["input"]))
        for request in (second, last):
            self.assertIn(ENGAGED_MSG, request["instructions"])
            self.assertTrue(privileged.isdisjoint(tool.get("name") for tool in request["tools"]))
        self.assertEqual([loads(item["output"])["error"]["code"] for item in last["input"]],
                         ["REMINDER_ACCESS_DENIED", "UNKNOWN_TOOL", "UNKNOWN_TOOL"])
        self.bot.get_cog.assert_not_called()
        follow.send.assert_not_awaited()

    async def test_engagement_respects_bot_throttling_and_does_not_grant_reminder_creation(self):
        self.cog.contribution_delivered(31)
        author = SimpleNamespace(id=44, bot=True, display_name="Calendar")
        with patch.object(self.cog, "check_skip", side_effect=[True, False]):
            await self.send("Hello", author=author)
            self.responses.assert_not_awaited()
            await self.send("Hello", author=author)
        self.responses.assert_awaited_once()
        request = self.responses.await_args.kwargs
        self.assertIn(ENGAGED_MSG, request["instructions"])
        self.assertNotIn("remind", {tool.get("name") for tool in request["tools"]})
        self.roll.assert_not_called()

    async def test_blank_errors_limits_and_failed_delivery_preserve_expiry(self):
        self.responses.side_effect = [response(), RuntimeError(), response(text="Unsent")]
        await self.prompt()
        await self.prompt()
        self.ctx.send.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.prompt()
        self.assertFalse(self.windows)
        self.cog.contribution_delivered(31)
        window = self.windows[31]
        self.clock.return_value = 160
        self.chances[31] = 11
        self.cog.agent_limits = AgentLimits(max_requests=1)
        for turn, status in ((response(), "blank_response"), (TimeoutError(), "error"), (RuntimeError(), "error"),
                             (response(status="incomplete"), "incomplete_response"),
                             (response(call("readme", "{}", "read")), "budget_exhausted")):
            self.responses.side_effect = [turn]
            with self.assertLogs("discord.karn.agent", level="WARNING") as logs:
                ctx = await self.send("Explain.")
            self.assertIn("status=" + status, str(logs.output))
            self.assertEqual(ctx.send.await_count, int(status == "blank_response"))
            self.assertIs(self.windows[31], window)
        self.responses.side_effect = [response(text="Not posted.")]
        ctx = self.context("Hi")
        ctx.send.side_effect = OSError()
        with self.assertRaises(OSError):
            await self.cog.send_reply(ctx.message)
        self.assertIs(self.windows[31], window)
        self.assertEqual(self.chances[31], 11)
        self.assertFalse(self.cog.discretionary_in_flight)

    async def test_expiration_while_deciding_does_not_revive_a_window_or_count_as_a_close(self):
        self.cog.contribution_delivered(31)
        self.chances[31] = 7

        async def provide(**request):
            self.clock.return_value = 280
            return response(decision())

        self.responses.side_effect = provide
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.send("Thanks.")
        self.assertIn("engagement=expired stale=True", str(logs.output))
        self.assertFalse(self.windows)
        self.assertEqual(self.chances[31], 7)

    async def test_partial_post_establishes_engagement_and_each_confirmed_chunk_refreshes_it(self):
        async def post(*args, **kwargs):
            attempt = self.ctx.send.await_count
            self.clock.return_value = 100 + 10 * attempt
            if attempt == 3:
                raise OSError()

        self.ctx.send.side_effect = post
        self.responses.return_value = response(text="x" * 4500)
        with self.assertLogs("discord.karn.agent", level="INFO") as logs, self.assertRaises(OSError):
            await self.prompt()
        self.assertEqual(self.windows[31].expires_at, 300)
        self.assertIn("engagement=established", str(logs.output))
        self.assertIn("delivered=True reset=True error=OSError", str(logs.output))

    async def test_independent_channels_threads_and_guilds_and_cleanup_after_refresh(self):
        self.cog.contribution_delivered(31)
        for identifier in (32, 33, 34):
            channel = copy(self.channel)
            channel.id = identifier
            if identifier == 33:
                channel.type, channel.parent_id = ChannelType.public_thread, 31
            if identifier == 34:
                channel.guild = SimpleNamespace(id=22)
            self.channels[identifier] = channel
            await self.send("Why?", channel=channel)
            self.responses.assert_not_awaited()
            self.clock.return_value += 10
            self.cog.contribution_delivered(identifier)
        self.assertEqual(list(self.windows), [31, 32, 33, 34])
        self.cog.contribution_delivered(31)
        self.clock.return_value = 300
        await self.send("How?")
        self.responses.assert_awaited_once()
        self.assertEqual(list(self.windows), [34, 31])
        self.clock.return_value = 310
        await self.send("How?")
        self.assertFalse(self.windows)
        self.roll.assert_not_called()

    async def test_stale_disengage_after_prompt_on_same_clock_tick_and_parallel_channel(self):
        started, release = asyncio.Event(), asyncio.Event()
        self.cog.contribution_delivered(31)
        old = self.windows[31]
        channel = copy(self.channel)
        channel.id = 32
        self.channels[32] = channel
        self.cog.contribution_delivered(32)

        async def provide(**request):
            if REQUEST_SCOPE_MSG in request["instructions"]:
                return response(text="New contribution.")
            if not started.is_set():
                started.set()
                await release.wait()
            return response(decision())

        self.responses.side_effect = provide
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            first = asyncio.create_task(self.send("Thanks."))
            try:
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(self.send("Bye.", channel=channel), 2)
                self.assertNotIn(32, self.windows)
                prompt = await asyncio.wait_for(self.send("Karn, another question.", author=self.other), 2)
                prompt.send.assert_awaited_once_with("New contribution.")
                new = self.windows[31]
                self.assertIsNot(old, new)
                self.assertEqual(old.expires_at, new.expires_at)
            finally:
                release.set()
                await first
        self.assertIs(self.windows[31], new)
        self.assertIn("engagement=preserved stale=True", str(logs.output))
        self.assertEqual(self.responses.await_count, 3)
        self.roll.assert_not_called()

    async def test_burst_retains_latest_eligible_followup_and_rechecks_ignore(self):
        self.cog.contribution_delivered(31)
        for ignored in (False, True):
            started, release = asyncio.Event(), asyncio.Event()

            async def provide(**request):
                if not started.is_set():
                    started.set()
                    await release.wait()
                    return response(decision("remain_silent"))
                return response(text="Here is why.")

            self.responses.reset_mock()
            self.responses.side_effect = provide
            first = asyncio.create_task(self.send("Interesting."))
            try:
                await asyncio.wait_for(started.wait(), 2)
                early = await self.send("Wait.")
                follow = await self.send("Why?", author=self.other)
                await self.send("python++")
                self.responses.assert_awaited_once()
                if ignored:
                    self.conn.cursor.return_value.fetchall.return_value = [(0,)]
            finally:
                release.set()
                await first
            early.send.assert_not_awaited()
            if ignored:
                self.responses.assert_awaited_once()
                follow.send.assert_not_awaited()
            else:
                self.assertEqual(self.responses.await_count, 2)
                follow.send.assert_awaited_once_with("Here is why.")
                self.assertIn("requesting Discord user ID is 13", self.responses.await_args.kwargs["instructions"])
            self.assertFalse(self.cog.pending_engaged)
            self.assertFalse(self.cog.discretionary_in_flight)
        self.roll.assert_not_called()

    async def test_cancellation_discards_pending_message_and_releases_channel(self):
        self.cog.contribution_delivered(31)
        window = self.windows[31]
        started = asyncio.Event()

        async def provide(**request):
            started.set()
            await asyncio.Event().wait()

        self.responses.side_effect = provide
        first = asyncio.create_task(self.send("How?"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await self.send("Yes.")
            self.assertIn(31, self.cog.pending_engaged)
        finally:
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
        self.assertFalse(self.cog.pending_engaged)
        self.assertFalse(self.cog.discretionary_in_flight)
        self.assertIs(self.windows[31], window)
        self.responses.side_effect = None
        await self.send("Why?")
        self.assertEqual(self.responses.await_count, 2)
