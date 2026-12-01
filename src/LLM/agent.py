from asyncio import CancelledError, TimeoutError, create_task, wait_for
from logging import getLogger, INFO, WARNING
from time import monotonic

from openai import APIError

from src.LLM.context import get_output_token_limit
from src.LLM.tools import ToolDispatcher


# discord.py configures this logging hierarchy when the bot starts.
logger = getLogger("discord.karn.agent")


class BudgetExceeded(Exception):
    pass


class Agent:
    def __init__(self, client):
        self.client = client

    async def run(self, session, ctx, build_context):
        if session.status != "pending":
            raise RuntimeError("An agent session can only be run once")

        session.status = "running"
        task = create_task(self.run_loop(session, ctx, build_context))
        try:
            await wait_for(task, timeout=session.remaining_seconds)
        except BudgetExceeded as error:
            session.status, session.detail = "budget_exhausted", str(error)
        except TimeoutError:
            if task.cancelled():
                session.status, session.detail = "budget_exhausted", "duration"
            else:
                session.status, session.detail = "error", "TimeoutError"
        except CancelledError:
            session.status = "cancelled"
            raise
        except APIError as error:
            session.status, session.detail = "api_error", type(error).__name__
        except Exception as error:
            session.status, session.detail = "error", type(error).__name__
        finally:
            session.duration = monotonic() - session.started_at
            self.log_session(session)

    async def run_loop(self, session, ctx, build_context):
        try:
            input_items, input_tokens = await build_context()
        except FileNotFoundError:
            session.status = "context_missing"
            return

        max_output_tokens = get_output_token_limit(input_tokens)
        dispatcher = ToolDispatcher(session.tools)
        seen_call_ids = set()
        previous_response_id = None

        while True:
            if session.request_count >= session.limits.max_requests:
                raise BudgetExceeded("llm_requests")

            async with ctx.typing():
                self.check_duration(session)
                session.request_count += 1
                turn = await self.client.request(session, input_items, max_output_tokens, previous_response_id)

            self.check_duration(session)
            if turn.status != "completed":
                session.status, session.reply = turn.status, turn.text
                return
            if not turn.calls:
                delivered = any(tool.result.delivered for tool in session.tool_history)
                unresolved = any(tool.result.delivery_uncertain or tool.result.side_effect == "uncertain"
                                 or (tool.result.error and not tool.result.delivered) for tool in session.tool_history)
                session.status = "completed" if turn.text.strip() or (delivered and not unresolved) else "blank_response"
                session.reply = turn.text
                return

            call_ids = [call.call_id for call in turn.calls]
            if (any(not isinstance(call_id, str) or not call_id for call_id in call_ids)
                    or len(set(call_ids)) != len(call_ids) or seen_call_ids.intersection(call_ids)
                    or (not session.chat_completion and not turn.response_id)):
                session.status, session.detail = "api_error", "invalid_tool_call_ids"
                return
            seen_call_ids.update(call_ids)

            results = []
            for call in turn.calls:
                self.check_duration(session)
                if len(session.tool_history) >= session.limits.max_tool_calls:
                    raise BudgetExceeded("tool_calls")

                result = await dispatcher.execute(ctx, call, session.tool_history)
                results.append((call.call_id, result))

            input_items, previous_response_id = self.client.continuation(session, input_items, turn, results)

    @staticmethod
    def check_duration(session):
        if not session.remaining_seconds:
            raise BudgetExceeded("duration")

    @staticmethod
    def log_session(session):
        tools = [{"name": tool.name, "seconds": round(tool.duration, 3), "executed": tool.executed,
                  "outcome": tool.result.error["code"] if tool.result.error else "success",
                  "error_type": tool.error_type, "delivered": tool.result.delivered,
                  "side_effect": tool.result.side_effect, "delivery_uncertain": tool.result.delivery_uncertain,
                  "replayed": tool.result.replayed} for tool in session.tool_history]
        level = INFO if session.status in ("completed", "context_missing", "cancelled") else WARNING
        logger.log(level, "Agent %s user=%s guild=%s channel=%s message=%s model=%s api=%s status=%s detail=%s "
                          "seconds=%.3f requests=%d tool_calls=%d tool_executions=%d input_tokens=%d output_tokens=%d "
                          "cached_tokens=%d reasoning_tokens=%d tools=%s",
                   session.invocation_id, session.user_id, session.guild_id, session.channel_id, session.message_id,
                   session.model, "chat_completions" if session.chat_completion else "responses", session.status,
                   session.detail, session.duration, session.request_count, len(tools),
                   sum(tool.executed for tool in session.tool_history), session.usage.input, session.usage.output,
                   session.usage.cached, session.usage.reasoning, tools)
