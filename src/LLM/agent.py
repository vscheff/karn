from asyncio import CancelledError, TimeoutError, timeout, wait_for
from contextlib import nullcontext
from logging import getLogger, INFO, WARNING
from time import monotonic

from openai import APIError

from src.LLM.context import get_output_token_limit
from src.LLM.discord_access import DiscordReadError
from src.LLM.stylize import finish_stylization
from src.LLM.tools import SILENT_DECISIONS, ToolDispatcher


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
        timer = timeout(session.remaining_seconds)
        try:
            async with timer:
                session.execution_timer = timer
                await self.run_loop(session, ctx, build_context)
        except BudgetExceeded as error:
            session.status, session.detail = "budget_exhausted", str(error)
        except TimeoutError:
            if timer.expired():
                session.status, session.detail = "budget_exhausted", "duration"
            else:
                session.status, session.detail = "error", "TimeoutError"
        except CancelledError:
            session.status = "cancelled"
            raise
        except APIError as error:
            session.status, session.detail = "api_error", type(error).__name__
        except DiscordReadError as error:
            session.status, session.detail, session.reply = "discord_access_unverified", error.code, ""
        except Exception as error:
            session.status, session.detail = "error", type(error).__name__
        finally:
            session.execution_timer = None
            try:
                if session.native:
                    await session.native.cleanup(self.client.sdk, session)
                if session.reminder_confirmations and session.status not in ("completed", "cancelled", "discord_access_unverified"):
                    # Replace any partial answer before the final access check. Replays never add a receipt.
                    session.reply = "\n".join(session.reminder_confirmations.values())
                    session.reply_source = "reminder_confirmations"
                if ((session.reply or session.monitor_result) and session.discord
                        and (session.discord.sources or session.discord.retrieved_data)
                        and session.status not in ("cancelled", "discord_access_unverified")):
                    try:
                        if session.reply_source == "reminder_confirmations":
                            # At the deadline, cached checks can still complete without waiting on Discord.
                            async with timeout(session.remaining_seconds):
                                await session.discord.verify_sources()
                        else:
                            await wait_for(session.discord.verify_sources(), timeout=session.remaining_seconds)
                    except (DiscordReadError, TimeoutError):
                        session.status, session.detail, session.reply = "discord_access_unverified", "delivery_check", ""
            finally:
                session.duration = monotonic() - session.started_at
                self.log_session(session)

    async def run_loop(self, session, ctx, build_context):
        try:
            if session.native:
                await session.native.upload_inputs(self.client.sdk, session)
            if session.memory:
                session.memory.embedding_usage.parent = session.invocation_id
                session.memory.embedding_usage.mode = session.invocation_mode
            input_items, input_tokens = await build_context()
        except FileNotFoundError:
            session.status = "context_missing"
            return

        discord = session.discord
        unsolicited = session.unsolicited
        dispatcher = ToolDispatcher(session, self.client.sdk)
        terminal = session.terminal
        if terminal:
            from src.LLM.terminal_tools import group_removal_calls, grouped_removal_results

        seen_call_ids = set()
        previous_response_id = None

        while True:
            if session.request_count >= session.limits.max_requests:
                raise BudgetExceeded("llm_requests")

            async with nullcontext() if unsolicited else ctx.typing():
                if discord:
                    await discord.verify_sources()
                    if discord.pending_interpreter_files:
                        for file_id in discord.pending_interpreter_files:
                            await session.native.add_interpreter_file(self.client.sdk, session, file_id)
                        discord.pending_interpreter_files.clear()
                        await discord.verify_sources()
                self.check_duration(session)
                session.request_count += 1
                discord_tokens = discord.result_tokens if discord else 0
                discovery_tokens = session.self_discovery.result_tokens if session.self_discovery else 0
                terminal_tokens = session.terminal.result_tokens if session.terminal else 0
                memory_tokens = session.memory.result_tokens if session.memory else 0
                max_output_tokens = get_output_token_limit(input_tokens + discord_tokens + discovery_tokens + terminal_tokens + memory_tokens)
                turn = await self.client.request(session, input_items, max_output_tokens, previous_response_id)

            if discord:
                await discord.verify_sources()
            silence = next((call for call in turn.calls if call.name in SILENT_DECISIONS), None) if unsolicited else None
            rendered_text = ""
            if session.native:
                rendered_text, substantive = await session.native.process_output(self.client.sdk, session, turn,
                                                                                 allow_delivery=silence is None)
                if turn.status == "output_limit" or (turn.status == "completed" and (not turn.calls or substantive)):
                    session.reply = self.merge_text(session.reply, rendered_text)

            self.check_duration(session)
            if not session.native and (turn.status != "completed" or not turn.calls):
                session.reply = turn.text
            if turn.status != "completed":
                session.status = turn.status
                return
            if not turn.calls:
                if session.scheduled and session.scheduled.monitoring is not None:
                    session.status, session.reply = "missing_monitor_result", ""
                    return
                # Text accumulated before a reminder was created cannot acknowledge it.
                final = rendered_text if session.reminder_confirmations and session.native else session.reply
                session.status = "completed" if final.strip() or self.can_finish_silently(session) else "blank_response"
                return

            call_ids = [call.call_id for call in turn.calls]
            if (any(not isinstance(call_id, str) or not call_id for call_id in call_ids)
                    or len(set(call_ids)) != len(call_ids) or seen_call_ids.intersection(call_ids)
                    or (not session.chat_completion and not turn.response_id)):
                session.status, session.detail = "api_error", "invalid_tool_call_ids"
                return
            seen_call_ids.update(call_ids)

            # Check for a conflicting batch before any sibling tool can post or change state.
            if silence:
                if len(session.tool_history) >= session.limits.max_tool_calls:
                    raise BudgetExceeded("tool_calls")
                result = await dispatcher.execute(ctx, silence, can_continue=False, standalone=len(turn.calls) == 1)
                session.reply = ""
                if result.success:
                    session.status, session.detail = "completed", silence.name
                else:
                    session.status, session.detail = "invalid_silence", result.error["code"]
                return

            results = []
            # Continuation needs space for every tool result in this response and one more model request.
            can_continue = (session.request_count < session.limits.max_requests
                            and len(session.tool_history) + len(turn.calls) <= session.limits.max_tool_calls)
            groups = (group_removal_calls(session, turn.calls) if terminal and can_continue
                      else ((call, ()) for call in turn.calls))
            for call, grouped_calls in groups:
                self.check_duration(session)
                if len(session.tool_history) >= session.limits.max_tool_calls:
                    raise BudgetExceeded("tool_calls")

                result = await dispatcher.execute(ctx, call, can_continue=can_continue, standalone=len(turn.calls) == 1)
                if call.name == "monitor_result" and session.scheduled and session.scheduled.monitoring is not None:
                    session.reply = ""
                    session.status = "completed" if result.success and session.monitor_result else "invalid_monitor_result"
                    return
                if result.prepared_reply is not None and await finish_stylization(
                        self.client, session, session.tool_history[-1], turn.text, rendered_text):
                    return
                results.append((call.call_id, result))
                if grouped_calls:
                    results.extend(grouped_removal_results(session, ctx.send, call, grouped_calls, result))

            input_items, previous_response_id = self.client.continuation(session, input_items, turn, results)

    @staticmethod
    def can_finish_silently(session):
        history = session.tool_history
        if any(tool.result.delivery_uncertain or tool.result.side_effect == "uncertain"
               or (tool.result.side_effect == "completed" and not tool.result.delivered and tool.memory is None)
               for tool in history):
            return False

        failures = [tool for tool in history if tool.result.error and not tool.result.delivered]
        if not failures:
            return (any(tool.result.delivered for tool in history) or bool(session.native and session.native.delivered)
                    or bool(session.memory and session.memory.completed_write))

        # Only a fresh, matching final delivery can resolve a rejected input. Keep the failed attempt in the audit log.
        if len(failures) != 1 or len(history) < 2 or failures[0] is not history[-2]:
            return False
        rejected, retry = history[-2:]
        return (rejected.retry_key is not None and rejected.retry_key == retry.retry_key
                and rejected.result.side_effect == "none" and rejected.result.error["code"].startswith("INVALID_")
                and retry.result.success and retry.result.delivered and not retry.result.replayed
                and all(tool.result.success for tool in history[:-2]))

    @staticmethod
    def check_duration(session):
        if not session.remaining_seconds:
            raise BudgetExceeded("duration")

    @staticmethod
    def merge_text(previous, current):
        if not current.strip() or (previous and current.strip() in previous):
            return previous
        if not previous or previous.strip() in current:
            return current
        return f"{previous}\n\n{current}"

    @staticmethod
    def log_session(session):
        tools = []
        for tool in session.tool_history:
            details = {"name": tool.name, "seconds": round(tool.duration, 3), "executed": tool.executed,
                       "outcome": tool.result.error["code"] if tool.result.error else "success",
                       "error_type": tool.error_type, "delivered": tool.result.delivered,
                       "side_effect": tool.result.side_effect, "delivery_uncertain": tool.result.delivery_uncertain,
                       "replayed": tool.result.replayed}
            if tool.configuration is not None:
                details["configuration"] = tool.configuration
            if tool.terminal is not None:
                details["terminal"] = tool.terminal
            if tool.memory is not None:
                details["memory"] = tool.memory
            if tool.stylization is not None:
                details["stylization"] = tool.stylization
            if isinstance(tool.result.data, dict) and tool.result.data.get("truncated") is True:
                details["truncated"] = True
            tools.append(details)

        level = INFO if session.status in ("completed", "context_missing", "cancelled") else WARNING
        logger.log(level, "Agent %s origin=%s task=%s user=%s guild=%s channel=%s message=%s model=%s api=%s status=%s detail=%s "
                          "seconds=%.3f requests=%d tool_calls=%d tool_executions=%d input_tokens=%d output_tokens=%d "
                          "cached_tokens=%d reasoning_tokens=%d config_changes=%d reasoning_effort=%s verbosity=%s tools=%s native=%s "
                          "discord=%s terminal=%s memory=%s active_seconds=%.3f confirmation_wait=%.3f mode=%s usage_coverage=%s",
                   session.invocation_id, "scheduled" if session.scheduled else "conversation",
                   session.scheduled.task_id if session.scheduled else None,
                   session.user_id, session.guild_id, session.channel_id, session.message_id,
                   session.model, "chat_completions" if session.chat_completion else "responses", session.status,
                   session.detail, session.duration, session.request_count, len(tools),
                   sum(tool.executed for tool in session.tool_history), session.usage.input, session.usage.output,
                   session.usage.cached, session.usage.reasoning, session.config_changes, session.reasoning_effort,
                   session.verbosity, tools, session.native.summary() if session.native else None,
                   session.discord.summary() if session.discord else None,
                   session.terminal.summary() if session.terminal else None,
                   session.memory.summary() if session.memory else None, session.active_seconds, session.confirmation_wait,
                   session.invocation_mode, dict(session.usage_coverage))
