import asyncio
from contextlib import asynccontextmanager
from json import dumps, loads
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from openai.types.chat import ChatCompletionMessage

from src.LLM.agent import Agent
from src.LLM.client import OpenAIClient
from src.LLM.context import TOOL_MSG
from src.LLM.session import AgentLimits, AgentSession
from src.LLM.tools import MAX_TOOL_RESULT_CHARS, Tool, ToolResult, TOOLS


@asynccontextmanager
async def typing():
    yield


def sdk_mock():
    return SimpleNamespace(responses=SimpleNamespace(create=AsyncMock()),
                           chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock())))


def call(name, arguments, call_id):
    return SimpleNamespace(type="function_call", name=name, arguments=arguments, call_id=call_id, status="completed")


def response(*items, response_id="response", text="", status="completed", incomplete_reason=None):
    usage = SimpleNamespace(input_tokens=20, output_tokens=10, input_tokens_details=SimpleNamespace(cached_tokens=5),
                            output_tokens_details=SimpleNamespace(reasoning_tokens=3))
    return SimpleNamespace(id=response_id, output=items, output_text=text, usage=usage, status=status,
                           incomplete_details=SimpleNamespace(reason=incomplete_reason))


def completion(text=None, tool_calls=None):
    message = ChatCompletionMessage(role="assistant", content=text, tool_calls=tool_calls)
    usage = SimpleNamespace(prompt_tokens=15, completion_tokens=4, prompt_tokens_details=None,
                            completion_tokens_details=None)
    choice = SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")
    return SimpleNamespace(choices=[choice], usage=usage)


def make_tool(handler, *, external_effect=False):
    return Tool("example", "Test tool", {"value": {"type": "string", "description": "A value", "maxLength": 50}},
                handler, external_effect=external_effect)


class AgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = sdk_mock()
        self.agent = Agent(OpenAIClient(self.sdk))
        self.context = [{"role": "developer", "content": "Channel instructions"},
                        {"role": "user", "content": "Private conversation text"}]
        self.build_context = AsyncMock(return_value=(self.context, 30))
        self.ctx = SimpleNamespace(typing=typing, send=AsyncMock())

    def session(self, **kwargs):
        return AgentSession(user_id=1, guild_id=2, channel_id=3, message_id=4, model="gpt-6-luna", **kwargs)

    async def test_responses_text_and_summary(self):
        session = self.session(tools=TOOLS)
        self.sdk.responses.create.return_value = response(text="Hello there.")
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.agent.run(session, self.ctx, self.build_context)

        self.assertEqual((session.status, session.reply), ("completed", "Hello there."))
        request = self.sdk.responses.create.call_args.kwargs
        self.assertEqual(request["input"], self.context)
        self.assertEqual(request["reasoning"], {"effort": "low"})
        self.assertEqual(request["text"], {"verbosity": "low"})
        self.assertEqual({tool["name"] for tool in request["tools"]},
                         {"card", "remind", "readme", "configure_response", "stylize"})
        self.assertEqual(session.config_changes, 0)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(session.invocation_id, logs.output[0])
        self.assertIn("requests=1 tool_calls=0 tool_executions=0 input_tokens=20 output_tokens=10", logs.output[0])
        self.assertNotIn("Private conversation text", logs.output[0])

    async def test_responses_continuation_batches_and_later_rounds(self):
        async def handler(ctx, execution, value):
            execution.result.data = {"value": value}
            session.reasoning_effort = "medium"
            session.verbosity = "high"

        session = self.session(tools=(make_tool(handler),))
        self.sdk.responses.create.side_effect = [
            response(SimpleNamespace(type="reasoning", id="reasoning-1"), call("example", '{"value":"first"}', "call-1"),
                     call("example", '{"value":"second"}', "call-2"), response_id="response-1"),
            response(call("example", '{"value":"third"}', "call-3"), response_id="response-2"),
            response(text="Finished.")]

        await self.agent.run(session, self.ctx, self.build_context)

        self.assertEqual((session.status, session.reply), ("completed", "Finished."))
        first, second, third = [request.kwargs for request in self.sdk.responses.create.call_args_list]
        self.assertEqual(first["input"], self.context)
        self.assertNotIn("previous_response_id", first)
        self.assertEqual(second["previous_response_id"], "response-1")
        self.assertEqual(third["previous_response_id"], "response-2")
        self.assertEqual([item["type"] for item in second["input"]], ["function_call_output"] * 2)
        self.assertEqual([item["call_id"] for item in second["input"]], ["call-1", "call-2"])
        self.assertEqual(loads(second["input"][1]["output"])["data"], {"value": "second"})
        self.assertEqual([item["call_id"] for item in third["input"]], ["call-3"])
        self.assertIn("The triggering Discord message ID is 4.", first["instructions"])
        self.assertIn("The requesting Discord user ID is 1.", first["instructions"])
        self.assertTrue(first["instructions"].endswith(TOOL_MSG))
        self.assertEqual(second["instructions"], first["instructions"])
        self.assertEqual(third["instructions"], first["instructions"])
        self.assertEqual(second["reasoning"], {"effort": "medium"})
        self.assertEqual(second["text"], {"verbosity": "high"})
        self.assertEqual(vars(session.usage), {"input": 60, "output": 30, "cached": 15, "reasoning": 9})

    async def test_rejects_unavailable_tools_and_invalid_args_before_dispatch(self):
        handler = AsyncMock()
        image = next(tool for tool in TOOLS if tool.name == "show_search_images")
        session = self.session(tools=(image, make_tool(handler)))
        self.sdk.responses.create.side_effect = [response(
            call("remind", '{}', "1"), call("example", '{', "2"), call("example", '[]', "3"),
            call("example", '{"value":"x","extra":1}', "4"), call("example", '{"value":"  "}', "5"),
            call("show_search_images", '{"count":true}', "6"), call("show_search_images", '{"count":999}', "7")),
            response(text="Couldn't run those calls.")]

        await self.agent.run(session, self.ctx, self.build_context)

        handler.assert_not_awaited()
        self.assertEqual(len(session.tool_history), 7)
        results = [loads(item["output"]) for item in self.sdk.responses.create.call_args.kwargs["input"]]
        self.assertEqual([result["error"]["code"] for result in results], ["UNKNOWN_TOOL", *(["INVALID_ARGUMENT"] * 6)])
        self.assertTrue(all(not item.executed for item in session.tool_history))

    async def test_unknown_mutation_outcome_is_not_retried(self):
        handler = AsyncMock(side_effect=RuntimeError("Private tool error with credentials"))
        session = self.session(tools=(make_tool(handler, external_effect=True),))
        self.sdk.responses.create.side_effect = [
            response(call("example", '{"value":"original"}', "call-1"), response_id="response-1"),
            response(call("example", '{"value":" original "}', "call-2"),
                     call("example", '{"value":"retry with different wording"}', "call-3"), response_id="response-2"),
            response(text="The action could not be confirmed.")]

        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.agent.run(session, self.ctx, self.build_context)

        handler.assert_awaited_once()
        first, replay, blocked = [item.result for item in session.tool_history]
        self.assertFalse(first.success)
        self.assertEqual(first.side_effect, "uncertain")
        self.assertEqual(first.error["code"], "TOOL_FAILED")
        self.assertTrue(replay.replayed)
        self.assertEqual(blocked.error["code"], "UNCONFIRMED_ACTION")
        self.assertEqual(session.status, "completed")
        self.assertIn("RuntimeError", logs.output[0])
        self.assertNotIn("Private tool error", logs.output[0])

    async def test_request_budget_keeps_completed_discord_delivery(self):
        async def handler(ctx, execution, value):
            await execution.send(value)

        session = self.session(tools=(make_tool(handler),), limits=AgentLimits(max_requests=1))
        self.sdk.responses.create.return_value = response(call("example", '{"value":"Delivered output"}', "call-1"))

        await self.agent.run(session, self.ctx, self.build_context)

        self.sdk.responses.create.assert_awaited_once()
        self.ctx.send.assert_awaited_once_with("Delivered output")
        self.assertEqual((session.status, session.detail), ("budget_exhausted", "llm_requests"))
        self.assertTrue(session.tool_history[0].result.delivered)
        with self.assertRaisesRegex(RuntimeError, "can only be run once"):
            await self.agent.run(session, self.ctx, self.build_context)
        self.ctx.send.assert_awaited_once_with("Delivered output")

    async def test_empty_reply_only_accepts_a_matching_direct_correction(self):
        async def post(ctx, execution, target, value):
            result = execution.result
            if value == "invalid":
                return result.fail("INVALID_ARGUMENT", "Choose another value.")
            if value == "denied":
                return result.fail("PERMISSION_DENIED", "Access denied.")
            if value == "uncertain":
                result.side_effect = "uncertain"
                return result.fail("INVALID_ARGUMENT", "Change uncertain.")
            if value == "data":
                result.data = target
                return
            if value == "change":
                result.side_effect = "completed"
                return
            await execution.send(target)
            if value == "partial":
                result.delivery_uncertain = True
            if value == "error":
                result.fail("TOOL_FAILED", "Only an error was posted.")

        fields = {"target": {"type": "string"}, "value": {"type": "string"}}
        tools = tuple(Tool(name, "Post a value", fields, post, retry_key=lambda args: args["target"])
                      for name in ("post", "other"))

        def attempt(value, call_id, target="A", name="post"):
            return call(name, dumps({"target": target, "value": value}), call_id)

        bad, good = attempt("invalid", "bad"), attempt("ok", "ok")
        cases = (
            ("no tools", [], "blank_response"),
            ("read only", [response(attempt("data", "read"))], "blank_response"),
            ("corrected", [response(bad), response(good)], "completed"),
            ("different target", [response(bad), response(attempt("ok", "other", target="B"))], "blank_response"),
            ("different tool", [response(bad), response(attempt("ok", "other", name="other"))], "blank_response"),
            ("same batch", [response(bad, good)], "blank_response"),
            ("unresolved earlier failure", [response(attempt("denied", "a", "B")), response(bad), response(good)], "blank_response"),
            ("unresolved later failure", [response(good), response(bad)], "blank_response"),
            ("replayed delivery", [response(attempt("ok", "first")), response(bad), response(good)], "blank_response"),
            ("denied", [response(attempt("denied", "a")), response(good)], "blank_response"),
            ("uncertain change", [response(attempt("uncertain", "a")), response(good)], "blank_response"),
            ("uncertain delivery", [response(bad), response(attempt("partial", "b"))], "blank_response"),
            ("posted error", [response(bad), response(attempt("error", "b"))], "blank_response"),
            ("unreported change", [response(attempt("change", "a", "B")), response(good)], "blank_response"),
            ("data only", [response(bad), response(attempt("data", "b"))], "blank_response"),
        )
        for label, turns, expected in cases:
            with self.subTest(label=label):
                session = self.session(tools=tools)
                self.sdk.responses.create.side_effect = [*turns, response(text="  ")]
                with self.assertLogs("discord.karn.agent", level="INFO"):
                    await self.agent.run(session, self.ctx, self.build_context)
                self.assertEqual((session.status, session.request_count), (expected, len(turns) + 1))

    async def test_delivery_does_not_hide_provider_failure_or_incomplete_response(self):
        async def handler(ctx, execution, value):
            await execution.send(value)

        sent = response(call("example", '{"value":"delivered"}', "send"))
        provider_error = response()
        provider_error.error = SimpleNamespace(code="server_error")
        incomplete_message = SimpleNamespace(type="message", role="assistant", status="incomplete", content=[])
        for final, expected in ((response(status="failed"), "failed_response"),
                                (provider_error, "failed_response"),
                                (response(status=None), "incomplete_response"),
                                (response(incomplete_message), "incomplete_response"),
                                (response(status="incomplete"), "incomplete_response"),
                                (response(status="incomplete", incomplete_reason="max_output_tokens"), "output_limit")):
            with self.subTest(final=final):
                session = self.session(tools=(make_tool(handler),))
                self.sdk.responses.create.side_effect = [sent, final]
                with self.assertLogs("discord.karn.agent", level="WARNING"):
                    await self.agent.run(session, self.ctx, self.build_context)
                self.assertEqual((session.status, session.request_count), (expected, 2))
                self.assertTrue(session.tool_history[0].result.delivered)

    async def test_tool_budget_stops_partway_through_batch(self):
        handler = AsyncMock()
        session = self.session(tools=(make_tool(handler),), limits=AgentLimits(max_tool_calls=2))
        self.sdk.responses.create.return_value = response(call("unknown", "{}", "call-1"),
                                                          call("example", '{"value":"allowed"}', "call-2"),
                                                          call("example", '{"value":"blocked"}', "call-3"))

        await self.agent.run(session, self.ctx, self.build_context)

        handler.assert_awaited_once()
        self.assertEqual(handler.call_args.kwargs["value"], "allowed")
        self.assertEqual((session.status, session.detail), ("budget_exhausted", "tool_calls"))
        self.assertEqual(len(session.tool_history), 2)

    async def test_deadline_cancels_model_request(self):
        request_cancelled = asyncio.Event()

        async def slow_request(**kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                request_cancelled.set()

        self.sdk.responses.create.side_effect = slow_request
        session = self.session(limits=AgentLimits(max_seconds=0.1))

        await self.agent.run(session, self.ctx, self.build_context)

        self.assertTrue(request_cancelled.is_set())
        self.assertEqual((session.status, session.detail), ("budget_exhausted", "duration"))
        self.assertEqual(session.request_count, 1)

    async def test_cancellation_tracks_unconfirmed_tool_delivery_and_propagates(self):
        sending = asyncio.Event()

        async def send(*args):
            sending.set()
            await asyncio.Event().wait()

        async def handler(ctx, execution, value):
            execution.result.side_effect = "completed"
            await execution.send(value)

        self.ctx.send = send
        session = self.session(tools=(make_tool(handler, external_effect=True),))
        self.sdk.responses.create.return_value = response(call("example", '{"value":"commit"}', "call-1"))
        task = asyncio.create_task(self.agent.run(session, self.ctx, self.build_context))
        await asyncio.wait_for(sending.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        result = session.tool_history[0].result
        self.assertEqual(session.status, "cancelled")
        self.assertEqual(result.side_effect, "completed")
        self.assertTrue(result.delivery_uncertain)
        self.assertFalse(result.delivered)
        self.sdk.responses.create.assert_awaited_once()

    async def test_concurrent_sessions_have_independent_deduplication_and_usage(self):
        both_started = asyncio.Event()
        started = []

        async def handler(ctx, execution, value):
            started.append(ctx)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2)
            await execution.send(value)

        async def reply(**kwargs):
            if "previous_response_id" in kwargs:
                return response()
            return response(call("example", '{"value":"Same request"}', "same-call-id"))

        self.sdk.responses.create.side_effect = reply
        tools = (make_tool(handler),)
        left, right = self.session(tools=tools), self.session(tools=tools)
        other_ctx = SimpleNamespace(typing=typing, send=AsyncMock())

        await asyncio.gather(self.agent.run(left, self.ctx, self.build_context),
                             self.agent.run(right, other_ctx, self.build_context))

        self.assertNotEqual(left.invocation_id, right.invocation_id)
        for session, ctx in ((left, self.ctx), (right, other_ctx)):
            ctx.send.assert_awaited_once_with("Same request")
            self.assertEqual((session.status, session.reply, session.request_count), ("completed", "", 2))
            self.assertEqual(session.usage.input, 40)
            self.assertEqual(len(session.tool_history), 1)

    async def test_chat_completions_correlates_tool_results_with_assistant_turn(self):
        handler = AsyncMock()
        session = self.session(chat_completion=True, reasoning_effort="none", tools=(make_tool(handler),))
        tool_calls = [{"type": "function", "id": "chat-call-1", "function": {"name": "example", "arguments": '{"value":"one"}'}}]
        self.sdk.chat.completions.create.side_effect = [completion(tool_calls=tool_calls), completion("Chat answer")]

        await self.agent.run(session, self.ctx, self.build_context)

        self.assertEqual((session.status, session.reply), ("completed", "Chat answer"))
        first, second = [request.kwargs for request in self.sdk.chat.completions.create.call_args_list]
        self.assertEqual(second["messages"][:len(first["messages"])], first["messages"])
        self.assertNotIn("file-style prompt", first["messages"][1]["content"])
        assistant, result = second["messages"][-2:]
        self.assertEqual(assistant, {"role": "assistant", "tool_calls": tool_calls})
        self.assertEqual((result["role"], result["tool_call_id"]), ("tool", "chat-call-1"))
        self.assertTrue(loads(result["content"])["success"])
        self.assertEqual(result["content"], session.tool_history[0].result.to_json())
        self.assertEqual(first["tools"][0]["function"]["name"], "example")
        self.assertEqual(session.usage.input, 30)
        self.sdk.responses.create.assert_not_awaited()

    async def test_incomplete_response_does_not_execute_partial_calls(self):
        handler = AsyncMock()
        session = self.session(tools=(make_tool(handler),))
        self.sdk.responses.create.return_value = response(call("example", '{"value":"unconfirmed"}', "call-1"),
                                                          status="incomplete", incomplete_reason="max_output_tokens",
                                                          text="Partial answer")

        await self.agent.run(session, self.ctx, self.build_context)

        self.assertEqual((session.status, session.reply), ("output_limit", "Partial answer"))
        handler.assert_not_awaited()

    async def test_duplicate_call_ids_cannot_start_tools(self):
        handler = AsyncMock()
        session = self.session(tools=(make_tool(handler),))
        self.sdk.responses.create.return_value = response(call("example", '{"value":"one"}', "reused"),
                                                          call("example", '{"value":"two"}', "reused"))

        await self.agent.run(session, self.ctx, self.build_context)

        self.assertEqual((session.status, session.detail), ("api_error", "invalid_tool_call_ids"))
        handler.assert_not_awaited()

    def test_configurable_limits_and_bounded_tool_result(self):
        with patch.dict("os.environ", {"AGENT_MAX_REQUESTS": "3", "AGENT_MAX_TOOL_CALLS": "5", "AGENT_MAX_SECONDS": "2.5"}):
            self.assertEqual(AgentLimits.from_env(), AgentLimits(3, 5, 2.5))

        result = ToolResult(success=True, data="🌧" * MAX_TOOL_RESULT_CHARS).to_json()
        self.assertLessEqual(len(result), MAX_TOOL_RESULT_CHARS)
        self.assertTrue(loads(result)["truncated"])

    def test_compact_result_preserves_receipts_and_verbatim_data_with_image(self):
        data = {"stdout": '雪 🐍\n    print("x, y:  z")\n{"a": 1, "b": 2}', "effects": [{"file": "notes", "bytes": 17}]}
        error = {"code": "SEND_FAILED", "message": "Could not confirm delivery."}
        image = {"type": "input_image", "image_url": "https://example.test/image.png"}
        result = ToolResult(data=data, side_effect="completed", delivery_uncertain=True, error=error, replayed=True,
                            content=(image,))
        expected = {"success": False, "data": data, "delivered": False, "side_effect": "completed",
                    "delivery_uncertain": True, "error": error, "replayed": True}
        encoded = dumps(expected, separators=(",", ":"))
        self.assertEqual(result.to_json(), encoded)
        self.assertEqual(result.to_response_output(), [{"type": "input_text", "text": encoded}, image])

    def test_tool_result_limit_applies_to_compact_envelope_before_preview(self):
        result = ToolResult(success=True, data="")
        result.data = "x" * (MAX_TOOL_RESULT_CHARS - len(result.to_json()))
        encoded = result.to_json()
        self.assertEqual(len(encoded), MAX_TOOL_RESULT_CHARS)
        self.assertGreater(len(dumps(loads(encoded))), MAX_TOOL_RESULT_CHARS)
        self.assertEqual(loads(encoded)["data"], result.data)
        self.assertNotIn("truncated", loads(encoded))

        for data in (result.data + "x", '  {"a": 1, "b": 2}\n🌧' * 4000, {"a": [1, 2], "b": result.data}):
            result.data = data
            preview = data if isinstance(data, str) else dumps(data)
            expected = {**loads(encoded), "data": preview[:MAX_TOOL_RESULT_CHARS // 16], "truncated": True}
            self.assertEqual(result.to_json(), dumps(expected, separators=(",", ":")))
