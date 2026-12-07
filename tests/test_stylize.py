import asyncio
from json import dumps, loads
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from httpx2 import AsyncClient, MockTransport, Request, Response
from openai import APIConnectionError, AsyncOpenAI

from src.LLM.agent import Agent
from src.LLM.client import OpenAIClient
from src.LLM.discord_access import DiscordReadError
from src.LLM.session import AgentLimits, AgentSession, LUNA_MODEL
from src.LLM.stylize import REWRITE_INSTRUCTIONS, reply_structure
from src.LLM.tools import STYLIZE_TOOL, ToolDispatcher
from tests.test_ai_cog import PromptTestCase
from tests.test_llm_agent import call, make_tool, response, sdk_mock, typing
from tests.test_native_tools import citation, message, search_call, text


DRAFT = "The draft recommends waiting 3 days. Run `check --dry-run` first."
STYLE = "Write as a dry harbor mechanic."
REWRITE = "Give it 3 days in the yard. First run `check --dry-run`."


def stylize(response_text=DRAFT, directions=STYLE, call_id="style"):
    return call("stylize", dumps({"response": response_text, "instructions": directions}), call_id)


class StylizationExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = sdk_mock()
        self.agent = Agent(OpenAIClient(self.sdk))
        self.ctx = SimpleNamespace(send=AsyncMock(), typing=typing)
        self.build_context = AsyncMock(return_value=([{"role": "user", "content": "Private history"}], 40))

    def session(self, **options):
        return AgentSession(1, 2, 3, 4, LUNA_MODEL, **{"tools": (STYLIZE_TOOL,), **options})

    async def test_registration_and_validation(self):
        schema = STYLIZE_TOOL.definition(self.session())
        self.assertTrue(schema["strict"])
        self.assertEqual(schema["parameters"]["required"], ["response", "instructions"])
        self.assertFalse(schema["parameters"]["additionalProperties"])
        chat = self.session(chat_completion=True)
        self.assertIsNone(STYLIZE_TOOL.definition(chat))
        blocked = await ToolDispatcher(chat).execute(self.ctx, stylize(), can_continue=True)
        self.assertEqual(blocked.error["code"], "STYLIZE_UNAVAILABLE")
        invalid = ('{"response":"Draft"}', '{"response":"  ","instructions":"Style"}',
                   '{"response":"Draft","instructions":""}', dumps({"response": "a" * 12_001, "instructions": STYLE}))
        for arguments in invalid:
            with self.subTest(length=len(arguments)):
                session = self.session()
                result = await ToolDispatcher(session).execute(self.ctx, call("stylize", arguments, "invalid"),
                                                               can_continue=True)
                self.assertEqual(result.error["code"], "INVALID_ARGUMENT")
                self.assertIsNone(result.prepared_reply)
        self.sdk.responses.create.assert_not_awaited()

    async def test_success_stops_after_the_isolated_request_and_accounts_for_usage(self):
        session = self.session(reasoning_effort="high", verbosity="high", limits=AgentLimits(max_requests=2, max_tool_calls=1))
        self.sdk.responses.create.side_effect = [response(stylize()), response(text=REWRITE)]
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.agent.run(session, self.ctx, self.build_context)
        self.assertEqual((session.status, session.reply, session.reply_source), ("completed", REWRITE, "stylized"))
        self.assertEqual(session.request_count, 2)
        self.assertEqual((session.reasoning_effort, session.verbosity), ("high", "high"))
        self.assertEqual(vars(session.usage), {"input": 40, "output": 20, "cached": 10, "reasoning": 6})
        telemetry = session.tool_history[0].stylization
        self.assertEqual(telemetry["usage"], {"input": 20, "output": 10, "cached": 5, "reasoning": 3})
        self.assertEqual((telemetry["outcome"], telemetry["model"], telemetry["reasoning_effort"], telemetry["verbosity"]),
                         ("success", LUNA_MODEL, "none", "medium"))
        self.assertGreaterEqual(telemetry["seconds"], 0)
        self.assertNotIn(DRAFT, logs.output[0])
        self.assertNotIn(STYLE, logs.output[0])
        self.assertNotIn("Private history", logs.output[0])
        self.assertNotIn(DRAFT, session.tool_history[0].result.to_json())
        self.assertNotIn(STYLE, session.tool_history[0].result.to_json())
        self.sdk.chat.completions.create.assert_not_awaited()
        self.ctx.send.assert_not_awaited()

    def test_explicit_source_links_can_be_rewritten_without_moving_to_another_claim(self):
        first = "[first source](https://example.test/first)"
        second = "[second source](https://example.test/second)"
        draft = f"The first period is 3 days. {first}\n\nThe second period is 5 days. {second}"
        revised = f"Give the first period 3 days in the yard. {first}\n\nGive the second 5 days. {second}"
        moved = f"Give the first period 3 days in the yard. {second}\n\nGive the second 5 days. {first}"
        self.assertEqual(reply_structure(draft, researched=True), reply_structure(revised, researched=True))
        self.assertNotEqual(reply_structure(draft, researched=True), reply_structure(moved, researched=True))

    async def test_failure_or_invalid_rewrite_uses_original_without_a_continuation(self):
        outcomes = [
            ("api_error", APIConnectionError(request=Request("POST", "https://example.test"))),
            ("empty_response", response(text="  ")),
            ("incomplete_response", response(text=REWRITE, status="incomplete", incomplete_reason="max_output_tokens")),
            ("invalid_response", response(stylize(call_id="recursive"), text=REWRITE)),
            ("invalid_response", response(text="x" * 12_001)),
            ("changed_structure", response(text=REWRITE.replace("3 days", "5 days"))),
            ("changed_structure", response(text=REWRITE.replace("--dry-run", "--apply"))),
            ("changed_structure", response(text=REWRITE + " @everyone")),
        ]
        for reason, outcome in outcomes:
            with self.subTest(reason=reason):
                self.sdk.responses.create.reset_mock()
                self.sdk.responses.create.side_effect = [response(stylize()), outcome]
                session = self.session()
                await self.agent.run(session, self.ctx, self.build_context)
                self.assertEqual((session.status, session.reply_source, session.reply), ("completed", "prepared", DRAFT))
                self.assertEqual(session.tool_history[0].stylization["reason"], reason)
                self.assertEqual(self.sdk.responses.create.await_count, 2)

    async def test_insufficient_request_or_time_budget_delivers_prepared_reply(self):
        for limits, reason in ((AgentLimits(max_requests=1), "request_budget"), (AgentLimits(max_seconds=1), "time_budget")):
            with self.subTest(reason=reason):
                self.sdk.responses.create.reset_mock()
                self.sdk.responses.create.return_value = response(stylize())
                session = self.session(limits=limits)
                await self.agent.run(session, self.ctx, self.build_context)
                self.assertEqual((session.status, session.reply_source, session.reply), ("completed", "prepared", DRAFT))
                self.assertEqual(session.tool_history[0].stylization,
                                 {"outcome": "fallback", "reason": reason, "api_called": False})
                self.sdk.responses.create.assert_awaited_once()

    async def test_rewrite_timeout_preserves_time_for_fallback(self):
        async def create(**kwargs):
            if "store" in kwargs:
                await asyncio.Event().wait()
            return response(stylize())

        self.sdk.responses.create.side_effect = create
        session = self.session(limits=AgentLimits(max_seconds=0.7))
        with patch("src.LLM.stylize.MIN_REWRITE_SECONDS", 0):
            await self.agent.run(session, self.ctx, self.build_context)
        self.assertEqual((session.status, session.reply), ("completed", DRAFT))
        self.assertEqual(session.tool_history[0].stylization["reason"], "timeout")
        self.assertEqual(session.request_count, 2)

    async def test_cancellation_propagates_without_a_fallback_reply(self):
        started = asyncio.Event()

        async def create(**kwargs):
            if "store" in kwargs:
                started.set()
                await asyncio.Event().wait()
            return response(stylize())

        self.sdk.responses.create.side_effect = create
        session = self.session()
        task = asyncio.create_task(self.agent.run(session, self.ctx, self.build_context))
        self.addCleanup(task.cancel)
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual((session.status, session.reply, session.reply_source), ("cancelled", "", None))
        self.assertEqual(session.tool_history[0].stylization["outcome"], "cancelled")
        self.ctx.send.assert_not_awaited()

    async def test_multiple_stylize_calls_are_rejected_and_a_later_standalone_call_can_finish(self):
        session = self.session()
        self.sdk.responses.create.side_effect = [
            response(stylize(call_id="one"), stylize(call_id="two"), response_id="mixed"),
            response(stylize(call_id="three")),
            response(text=REWRITE),
        ]
        await self.agent.run(session, self.ctx, self.build_context)
        requests = [request.kwargs for request in self.sdk.responses.create.await_args_list]
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[1]["previous_response_id"], "mixed")
        self.assertEqual([loads(item["output"])["error"]["code"] for item in requests[1]["input"]],
                         ["STYLIZE_MIXED_CALLS", "STYLIZE_MIXED_CALLS"])
        self.assertEqual(sum(bool(tool.stylization["api_called"]) for tool in session.tool_history), 1)
        self.assertEqual(session.reply, REWRITE)

    async def test_uncertain_action_blocks_stylization(self):
        async def uncertain(ctx, execution, value):
            execution.result.side_effect = "uncertain"
            execution.result.fail("UNCONFIRMED_ACTION", "Unknown outcome.")

        session = self.session(tools=(STYLIZE_TOOL, make_tool(uncertain, external_effect=True)))
        self.sdk.responses.create.side_effect = [
            response(call("example", '{"value":"write"}', "effect")),
            response(stylize()),
            response(text="The write could not be confirmed."),
        ]
        await self.agent.run(session, self.ctx, self.build_context)
        last = self.sdk.responses.create.await_args.kwargs
        self.assertEqual(loads(last["input"][0]["output"])["error"]["code"], "STYLIZE_ACTION_PENDING")
        self.assertFalse(session.tool_history[1].stylization["api_called"])
        self.assertEqual(session.reply, "The write could not be confirmed.")

    async def test_rewrite_remains_subject_to_the_final_source_access_check(self):
        scope = SimpleNamespace(
            enabled=False, used=True, sources={31}, retrieved_data=True, pending_interpreter_files=[], result_tokens=98,
            verify_sources=AsyncMock(side_effect=[None, None, DiscordReadError("RESOURCE_UNAVAILABLE", "Access changed.")]),
            summary=lambda: {"used": True},
        )
        session = self.session(discord=scope)
        self.sdk.responses.create.side_effect = [response(stylize()), response(text=REWRITE)]
        await self.agent.run(session, self.ctx, self.build_context)
        self.assertEqual((session.status, session.detail, session.reply), ("discord_access_unverified", "delivery_check", ""))
        self.assertEqual(scope.verify_sources.await_count, 3)
        self.ctx.send.assert_not_awaited()

    async def test_concurrent_sessions_keep_their_own_rewrite_and_usage(self):
        sessions = [AgentSession(i, 2, i + 10, i + 20, LUNA_MODEL, tools=(STYLIZE_TOOL,)) for i in (1, 2)]
        received = []
        both_started = asyncio.Event()

        async def create(**kwargs):
            if "store" not in kwargs:
                return response(stylize(kwargs["input"][0]["content"], call_id="shared"), response_id="shared")
            source = loads(kwargs["input"][0]["content"])["response"]
            received.append(source)
            if len(received) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2)
            return response(text=f"Rewritten {source}")

        async def run(session, source):
            async def context():
                return [{"role": "user", "content": source}], 12
            await self.agent.run(session, self.ctx, context)

        self.sdk.responses.create.side_effect = create
        await asyncio.gather(run(sessions[0], "Left channel."), run(sessions[1], "Right channel."))
        self.assertCountEqual(received, ["Left channel.", "Right channel."])
        self.assertEqual([session.reply for session in sessions], ["Rewritten Left channel.", "Rewritten Right channel."])
        self.assertEqual([session.usage.output for session in sessions], [20, 20])


class StylizationDeliveryTests(PromptTestCase):
    async def test_explicit_research_links_allow_a_terminal_rewrite(self):
        source_link = "[Official policy](https://example.test/policy)"
        draft = f"The support window is 5 years. {source_link}"
        styled = f"Give it 5 years on the support calendar. {source_link}"
        self.sdk.responses.create.side_effect = [response(search_call(), stylize(draft)), response(text=styled)]

        await self.prompt()

        self.sdk.responses.create.assert_awaited()
        self.assertEqual(self.sdk.responses.create.await_count, 2)
        self.ctx.send.assert_awaited_once_with(styled, suppress_embeds=True)

    async def test_serialized_rewrite_preserves_a_hosted_citation_and_delivers_once(self):
        claim = "The published specification gives the limit."
        url = "https://example.test/spec"
        code = "```text\ncheck --dry-run\n```"
        draft = f"Here is the result.\n\n{claim}\n\n{code}"
        cited = f"{claim} [1](<{url}>)"
        source = draft.replace(claim, cited)
        styled = source.replace("Here is the result.", "The inspection is in.")
        requests = []

        def provider(request):
            body = loads(request.content)
            requests.append(body)
            if body.get("store") is False:
                return Response(200, json={"id": "rewrite", "status": "completed", "output": [
                    message(text(styled)).model_dump(exclude_none=True),
                ]})
            if "previous_response_id" not in body:
                return Response(200, json={"id": "adapt", "status": "completed", "output": [
                    {"type": "function_call", "name": "configure_response", "call_id": "effort", "status": "completed",
                     "arguments": dumps({"reasoning_effort": "high", "verbosity": "high", "reason": "technical investigation"})},
                ]})
            return Response(200, json={"id": "draft", "status": "completed", "output": [
                search_call().model_dump(exclude_none=True),
                message(text(draft, citation(url, draft.index(claim) + len(claim)))).model_dump(exclude_none=True),
                {"type": "function_call", "name": "stylize", "call_id": "style", "status": "completed",
                 "arguments": dumps({"response": draft, "instructions": STYLE})},
            ]})

        async with AsyncOpenAI(api_key="mock-karn-key", base_url="https://example.test/v1", max_retries=0,
                               http_client=AsyncClient(transport=MockTransport(provider))) as sdk:
            self.cog.agent.client = OpenAIClient(sdk)
            with self.assertLogs("discord.karn.agent", level="INFO") as logs:
                await self.prompt()

        initial, continued, isolated = requests
        self.assertIn("stylize", {tool.get("name") for tool in initial["tools"]})
        self.assertIn("Use stylize as an optional final step", initial["instructions"])
        self.assertEqual(continued["previous_response_id"], "adapt")
        self.assertEqual(continued["reasoning"], {"effort": "high"})
        self.assertEqual(continued["text"], {"verbosity": "high"})
        self.assertEqual(set(isolated), {"model", "instructions", "input", "tool_choice", "store", "reasoning",
                                        "text", "max_output_tokens"})
        self.assertEqual(isolated["instructions"], REWRITE_INSTRUCTIONS)
        self.assertEqual(isolated["model"], initial["model"])
        self.assertEqual(isolated["tool_choice"], "none")
        self.assertEqual(isolated["reasoning"], {"effort": "none"})
        self.assertEqual(isolated["text"], {"verbosity": "medium"})
        item, = isolated["input"]
        self.assertEqual(item["role"], "user")
        self.assertEqual(loads(item["content"]), {"response": source, "instructions": STYLE})
        self.ctx.send.assert_awaited_once_with(styled, suppress_embeds=True)
        self.assertIn("final reply delivered source=stylized", logs.output[-1])

    async def test_missing_existing_citations_rejects_terminal_delivery(self):
        claim = "The source established this fact."
        link = "https://example.test/source"
        self.sdk.responses.create.side_effect = [
            response(search_call(), message(text(claim, citation(link, len(claim)))), stylize()),
            response(text="That is the relevant finding."),
        ]
        await self.prompt()
        continuation = self.sdk.responses.create.await_args.kwargs
        self.assertEqual(loads(continuation["input"][0]["output"])["error"]["code"], "STYLIZE_CITATIONS_MISSING")
        self.assertIn(link, self.ctx.send.await_args.args[0])
        self.assertEqual(self.sdk.responses.create.await_count, 2)

    async def test_changed_cited_claim_delivers_original_once(self):
        claim = "The source established this fact."
        link = "https://example.test/source"
        original = f"{claim} [1](<{link}>)"
        self.sdk.responses.create.side_effect = [
            response(search_call(), message(text(claim, citation(link, len(claim)))), stylize(claim), text=claim),
            response(text=original.replace("established", "disproved")),
        ]
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.prompt()
        self.ctx.send.assert_awaited_once_with(original, suppress_embeds=True)
        self.assertIn("changed_structure", logs.output[0])
        self.assertIn("final reply delivered source=prepared", logs.output[-1])
