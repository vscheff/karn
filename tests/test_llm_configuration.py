import asyncio
from json import dumps, loads
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from src.LLM.agent import Agent
from src.LLM.client import OpenAIClient
from src.LLM.session import AgentLimits, AgentSession, LUNA_MODEL
from src.LLM.tools import Tool, ToolDispatcher, TOOLS
from tests.test_llm_agent import call, completion, make_tool, response, sdk_mock, typing


CONFIGURATION_TOOL = next(tool for tool in TOOLS if tool.name == "configure_response")


def configure(call_id, effort=None, verbosity=None, reason="technical investigation"):
    return call("configure_response", dumps({"reasoning_effort": effort, "verbosity": verbosity, "reason": reason}), call_id)


def settings(request):
    return request["reasoning"]["effort"], request["text"]["verbosity"]


def tool_results(request):
    return {item["call_id"]: loads(item["output"]) for item in request["input"]}


class ConfigurationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = sdk_mock()
        self.agent = Agent(OpenAIClient(self.sdk))
        self.ctx = SimpleNamespace(typing=typing, send=AsyncMock())
        self.context = [{"role": "developer", "content": "Channel-specific instructions"},
                        {"role": "user", "content": "Request"}]
        self.build_context = AsyncMock(return_value=(self.context, 40))

    def session(self, *, message_id=4, user_id=1, tools=(CONFIGURATION_TOOL,), model=LUNA_MODEL, **options):
        return AgentSession(user_id=user_id, guild_id=2, channel_id=3, message_id=message_id,
                            model=model, tools=tools, **options)

    async def run_turns(self, session, *turns):
        self.sdk.responses.create.side_effect = turns
        await self.agent.run(session, self.ctx, self.build_context)
        return [request.kwargs for request in self.sdk.responses.create.call_args_list]

    async def test_successive_reasoning_increases_use_existing_continuations(self):
        session = self.session()
        first, second, third = await self.run_turns(
            session, response(configure("medium", "medium"), response_id="first"),
            response(configure("high", "high"), response_id="second"), response(text="Finished."))

        self.assertEqual([settings(request) for request in (first, second, third)],
                         [("low", "low"), ("medium", "low"), ("high", "low")])
        self.assertEqual(first["input"], self.context)
        self.assertEqual((second["previous_response_id"], third["previous_response_id"]), ("first", "second"))
        self.assertEqual(second["input"][0]["type"], "function_call_output")
        self.assertEqual(tool_results(second)["medium"]["data"], {
            "previous": {"reasoning_effort": "low", "verbosity": "low"},
            "current": {"reasoning_effort": "medium", "verbosity": "low"}, "changed": True})
        self.assertEqual(tool_results(third)["high"]["data"]["current"]["reasoning_effort"], "high")
        first_schema = first["tools"][0]["parameters"]
        self.assertEqual(first_schema["required"], ["reasoning_effort", "verbosity", "reason"])
        self.assertFalse(first_schema["additionalProperties"])
        self.assertEqual(first_schema["properties"]["reasoning_effort"]["enum"], ["medium", "high", None])
        self.assertEqual(second["tools"][0]["parameters"]["properties"]["reasoning_effort"]["enum"], ["high", None])
        self.assertNotIn("tools", third)
        self.assertIn("The triggering Discord message ID is 4.", first["instructions"])
        self.assertIn("The requesting Discord user ID is 1.", first["instructions"])
        self.assertIn("Use `configure_response` when it is available", first["instructions"])
        self.assertEqual(second["instructions"], first["instructions"])
        self.assertEqual(third["instructions"], first["instructions"])
        self.assertEqual(third["max_output_tokens"], first["max_output_tokens"])
        self.build_context.assert_awaited_once()
        self.ctx.send.assert_not_awaited()
        self.assertEqual(session.config_changes, 2)
        self.assertEqual((session.status, session.reply), ("completed", "Finished."))
        self.assertEqual(vars(session.usage), {"input": 60, "output": 30, "cached": 15, "reasoning": 9})

    async def test_verbosity_changes_in_either_direction_without_raising_reasoning(self):
        session = self.session()
        turns = await self.run_turns(session, response(configure("detail", verbosity="high", reason="deliverable detail"),
                                                       response_id="first"),
                                     response(configure("brief", verbosity="low", reason="deliverable detail"),
                                              response_id="second"), response(text="Answer."))

        self.assertEqual([settings(request) for request in turns], [("low", "low"), ("low", "high"), ("low", "low")])
        self.assertEqual(session.config_changes, 2)

    async def test_reasoning_cap_and_decrease_reject_whole_change(self):
        session = self.session(reasoning_effort="medium", limits=AgentLimits(max_reasoning_effort="medium"))
        first, second = await self.run_turns(session, response(configure("too-high", "high", "high"),
                                                               configure("decrease", "low", "high")),
                                             response(text="Answer."))

        self.assertEqual(first["tools"][0]["parameters"]["properties"]["reasoning_effort"]["enum"], [None])
        errors = tool_results(second)
        self.assertEqual(errors["too-high"]["error"]["code"], "REASONING_LIMIT_EXCEEDED")
        self.assertEqual(errors["decrease"]["error"]["code"], "REASONING_DECREASE_NOT_ALLOWED")
        self.assertEqual(settings(second), ("medium", "low"))
        self.assertEqual(session.config_changes, 0)

    async def test_invalid_settings_and_unapproved_reason_do_not_apply_or_leak_text(self):
        session = self.session()
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            _, second = await self.run_turns(
                session, response(configure("unsupported", "xhigh", "medium"), configure("bad-verbosity", "high", True),
                                  configure("missing"), configure("bad-reason", "medium", reason="Private user content")),
                response(text="Answer."))

        errors = tool_results(second)
        self.assertEqual([item["error"]["code"] for item in errors.values()],
                         ["INVALID_ARGUMENT", "INVALID_ARGUMENT", "MISSING_CONFIGURATION", "INVALID_ARGUMENT"])
        self.assertEqual(settings(second), ("low", "low"))
        self.assertEqual(session.config_changes, 0)
        self.assertEqual(len(session.tool_history), 4)
        self.assertNotIn("Private user content", str(logs.output))

    async def test_noop_and_multiple_calls_allow_only_one_effective_change_per_response(self):
        session = self.session()
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            _, second = await self.run_turns(
                session, response(configure("same", "low", "low"), configure("change", "high", "medium"),
                                  configure("extra", verbosity="high")), response(text="Answer."))

        results = tool_results(second)
        self.assertTrue(results["same"]["success"])
        self.assertFalse(results["same"]["data"]["changed"])
        self.assertTrue(results["change"]["data"]["changed"])
        self.assertEqual((results["change"]["delivered"], results["change"]["side_effect"]), (False, "none"))
        self.assertEqual(results["extra"]["error"]["code"], "CONFIGURATION_ALREADY_CHANGED")
        self.assertEqual(settings(second), ("high", "medium"))
        self.assertEqual(session.config_changes, 1)
        self.assertEqual(len(session.tool_history), 3)
        self.assertIn("config_changes=1 reasoning_effort=high verbosity=medium", logs.output[0])
        self.assertIn("'reason': 'technical investigation'", logs.output[0])
        self.assertIn("'outcome': 'CONFIGURATION_ALREADY_CHANGED'", logs.output[0])

    async def test_successful_change_allowance_hides_tool_and_rejects_another_change(self):
        session = self.session(limits=AgentLimits(max_config_changes=1))
        _, second, third = await self.run_turns(
            session, response(configure("change", "high"), response_id="first"),
            response(configure("over-limit", verbosity="high"), response_id="second"), response(text="Answer."))

        self.assertNotIn("tools", second)
        self.assertEqual(tool_results(third)["over-limit"]["error"]["code"], "CONFIGURATION_LIMIT_EXCEEDED")
        self.assertEqual(settings(second), ("high", "low"))
        self.assertEqual(settings(third), ("high", "low"))
        self.assertEqual(session.config_changes, 1)

    async def test_explicit_starting_effort_applies_even_above_adaptive_cap(self):
        session = self.session(reasoning_effort="xhigh", limits=AgentLimits(max_reasoning_effort="medium"))
        first, second = await self.run_turns(session, response(configure("verb", verbosity="high", reason="deliverable detail")),
                                             response(text="Answer."))

        self.assertEqual(first["tools"][0]["parameters"]["properties"]["reasoning_effort"]["enum"], [None])
        self.assertEqual(settings(second), ("xhigh", "high"))

    async def test_configuration_rejected_when_request_or_tool_budget_blocks_continuation(self):
        for limits, detail, extra_calls in ((AgentLimits(max_requests=1), "llm_requests", ()),
                                            (AgentLimits(max_tool_calls=1), "tool_calls", (configure("extra", "high"),))):
            with self.subTest(detail=detail):
                self.sdk.responses.create.reset_mock()
                session = self.session(limits=limits)
                first, = await self.run_turns(session, response(configure("change", "medium"), *extra_calls))

                if detail == "llm_requests":
                    self.assertNotIn("tools", first)
                self.assertEqual((session.status, session.detail), ("budget_exhausted", detail))
                self.assertEqual(session.tool_history[0].result.error["code"], "CONFIGURATION_BUDGET_EXHAUSTED")
                self.assertEqual((session.config_changes, session.reasoning_effort), (0, "low"))

    async def test_configuration_can_use_last_tool_slot_when_continuation_fits(self):
        session = self.session(limits=AgentLimits(max_tool_calls=1, max_requests=2))
        _, second = await self.run_turns(session, response(configure("change", "medium")), response(text="Answer."))

        self.assertEqual(settings(second), ("medium", "low"))
        self.assertEqual((session.config_changes, len(session.tool_history)), (1, 1))
        self.assertNotIn("tools", second)

    async def test_configuration_checks_remaining_duration_before_mutating(self):
        session = self.session()
        session.started_at -= session.limits.max_seconds + 1
        result = await ToolDispatcher(session).execute(self.ctx, configure("change", "high"), can_continue=True)

        self.assertEqual(result.error["code"], "CONFIGURATION_BUDGET_EXHAUSTED")
        self.assertEqual((session.config_changes, session.reasoning_effort), (0, "low"))

    async def test_configuration_after_retrieval_preserves_delivered_actions(self):
        async def retrieve(ctx, execution):
            execution.result.data = {"status": "Further investigation required"}

        lookup = AsyncMock(side_effect=retrieve)

        async def deliver(ctx, execution, value):
            await execution.send(value)

        delivery = make_tool(deliver)
        info = Tool("lookup", "Retrieves information", {}, lookup)
        session = self.session(tools=(CONFIGURATION_TOOL, delivery, info))
        first, second, third, fourth = await self.run_turns(
            session, response(call("lookup", "{}", "info"), call("example", '{"value":"Delivered content"}', "delivery"),
                              response_id="first"),
            response(configure("escalate", "high"), call("lookup", "{}", "more-info"), response_id="second"),
            response(call("example", '{"value":"Delivered content"}', "repeat-delivery"), response_id="third"),
            response(text="Answer."))

        self.assertEqual(lookup.await_count, 2)
        self.ctx.send.assert_awaited_once_with("Delivered content")
        self.assertEqual(tool_results(second)["info"]["data"], {"status": "Further investigation required"})
        self.assertTrue(tool_results(second)["delivery"]["delivered"])
        self.assertTrue(tool_results(third)["more-info"]["success"])
        self.assertTrue(tool_results(fourth)["repeat-delivery"]["replayed"])
        self.assertEqual([settings(request) for request in (first, second, third, fourth)],
                         [("low", "low"), ("low", "low"), ("high", "low"), ("high", "low")])
        self.assertEqual([request["previous_response_id"] for request in (second, third, fourth)], ["first", "second", "third"])
        self.build_context.assert_awaited_once()

    async def test_configuration_isolated_across_overlapping_and_later_invocations(self):
        requests = {4: [], 5: [], 6: []}
        both_waiting = asyncio.Event()

        async def create(**kwargs):
            instructions = kwargs["instructions"]
            message_id = next(i for i in requests if f"message ID is {i}." in instructions)
            requests[message_id].append(kwargs)
            if message_id == 6 or "previous_response_id" in kwargs:
                return response(text="Answer.")
            if requests[4] and requests[5]:
                both_waiting.set()
            await asyncio.wait_for(both_waiting.wait(), timeout=2)
            effort, verbosity = ("high", None) if message_id == 4 else (None, "high")
            return response(configure("configure", effort, verbosity), response_id=f"response-{message_id}")

        self.sdk.responses.create.side_effect = create
        left, right, later = self.session(), self.session(message_id=5, user_id=2), self.session(message_id=6)
        await asyncio.gather(self.agent.run(left, self.ctx, self.build_context), self.agent.run(right, self.ctx, self.build_context))
        await self.agent.run(later, self.ctx, self.build_context)

        self.assertEqual([settings(request) for request in requests[4]], [("low", "low"), ("high", "low")])
        self.assertEqual([settings(request) for request in requests[5]], [("low", "low"), ("low", "high")])
        self.assertEqual([settings(request) for request in requests[6]], [("low", "low")])
        self.assertEqual([session.config_changes for session in (left, right, later)], [1, 1, 0])

    async def test_unverified_model_does_not_receive_tool_or_model_parameters(self):
        session = self.session(model="gpt-4o")
        first, second = await self.run_turns(session, response(configure("change", "high")), response(text="Answer."))

        for request in (first, second):
            self.assertNotIn("tools", request)
            self.assertNotIn("reasoning", request)
            self.assertNotIn("text", request)
        self.assertEqual(tool_results(second)["change"]["error"]["code"], "CONFIGURATION_UNAVAILABLE")

    async def test_adaptive_configuration_tool_is_unavailable_in_chat_completions(self):
        session = self.session(chat_completion=True)
        mock_call = configure("configure", "high")
        self.sdk.chat.completions.create.side_effect = [completion(tool_calls=[{"type": "function", "id": mock_call.call_id,
                                                                               "function": {"name": mock_call.name,
                                                                                            "arguments": mock_call.arguments}}]),
                                                       completion("Answer.")]

        await self.agent.run(session, self.ctx, self.build_context)

        first, second = [request.kwargs for request in self.sdk.chat.completions.create.call_args_list]
        self.assertNotIn("tools", first)
        result = loads(second["messages"][-1]["content"])
        self.assertEqual(result["error"]["code"], "CONFIGURATION_UNAVAILABLE")
        self.assertEqual((second["reasoning_effort"], second["verbosity"]), ("low", "low"))
        self.assertEqual(session.config_changes, 0)

    async def test_environment_can_disable_adaptation(self):
        with patch.dict("os.environ", {"AGENT_MAX_REASONING_EFFORT": "medium", "AGENT_MAX_CONFIG_CHANGES": "0"}):
            limits = AgentLimits.from_env()
        session = self.session(limits=limits)
        first, = await self.run_turns(session, response(text="Answer."))

        self.assertEqual((limits.max_reasoning_effort, limits.max_config_changes), ("medium", 0))
        self.assertNotIn("tools", first)
        self.assertNotIn("configure_response", first["instructions"])
