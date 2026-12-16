from dataclasses import dataclass, field
from json import dumps
from os import getenv
from re import fullmatch
from typing import Optional

from openai import APIStatusError, AsyncOpenAI

from src.LLM.context import get_request_instructions
from src.LLM.stylize import MAX_STYLIZE_OUTPUT_TOKENS, REWRITE_INSTRUCTIONS
from src.LLM.tools import ToolCall


@dataclass
class ModelTurn:
    text: str = ""
    calls: tuple = ()
    status: str = "completed"
    response_id: Optional[str] = None
    assistant_message: Optional[dict] = None
    output: tuple = field(default=(), repr=False)
    native_tools: frozenset = frozenset()
    tool_usage: object = field(default=None, repr=False)


class OpenAIClient:
    def __init__(self, client=None):
        self.sdk = client if client is not None else AsyncOpenAI(api_key=getenv("CHATGPT_TOKEN"), max_retries=0)

    async def request(self, session, input_items, max_output_tokens, previous_response_id):
        instructions = get_request_instructions(session)
        tools = [definition for tool in session.tools if (definition := tool.definition(session)) is not None]
        if session.chat_completion:
            return await self.request_chat_completion(session, input_items, max_output_tokens, instructions, tools)

        kwargs = {"model": session.model, "input": input_items, "instructions": instructions,
                  "max_output_tokens": max_output_tokens, "timeout": session.remaining_seconds}
        native = session.native
        allow_outbound = not session.discord or not session.discord.retrieved_data
        hosted, include = native.request_tools(allow_outbound=allow_outbound) if native else ([], [])
        if hosted:
            tools.extend(hosted)
            kwargs["max_tool_calls"] = native.remaining_calls
            if include:
                kwargs["include"] = include
        if any(tool["type"] == "image_generation" for tool in hosted):
            kwargs["safety_identifier"] = native.safety_identifier(session.user_id)
        if session.supports_model_settings:
            kwargs["reasoning"] = {"effort": session.reasoning_effort}
            kwargs["text"] = {"verbosity": session.verbosity}
        if tools:
            kwargs["tools"] = tools
        if previous_response_id is not None:
            kwargs["previous_response_id"] = previous_response_id

        if native:
            native.request_pending = bool(hosted or native.uploaded_files or native.container_id)
        try:
            response = await self.sdk.responses.create(**kwargs)
        except APIStatusError as error:
            if native and error.status_code in (400, 401, 403, 404, 422, 429):
                native.request_pending = False
            raise
        if native:
            native.request_pending = response.status in ("queued", "in_progress")
            error_code = getattr(getattr(response, "error", None), "code", None)
            if isinstance(error_code, str) and fullmatch(r"[a-z_]{1,60}", error_code):
                native.errors[f"provider_{error_code}"] += 1

        self.record_usage(session, response.usage)
        turn = ModelTurn(response_id=response.id, output=tuple(response.output),
                         native_tools=frozenset(tool["type"] for tool in hosted), tool_usage=getattr(response, "tool_usage", None))
        if response.status == "incomplete":
            if getattr(response.incomplete_details, "reason", None) == "max_output_tokens":
                turn.text, turn.status = response.output_text, "output_limit"
            else:
                turn.status = "incomplete_response"
            return turn
        if response.status not in (None, "completed") or getattr(response, "error", None) is not None:
            turn.status = "failed_response"
            return turn

        turn.calls = tuple(ToolCall(item.call_id, item.name, item.arguments if item.status in (None, "completed") else None)
                           for item in turn.output if item.type == "function_call")
        turn.text = response.output_text
        # Silence after delivery is meaningful only on a completed final turn.
        if not turn.calls and not turn.text.strip() and (
                response.status is None or any(item.type == "message" and getattr(item, "status", None) != "completed"
                                               for item in turn.output)):
            turn.status = "incomplete_response"
        return turn

    async def request_stylization(self, session, response, instructions, settings, seconds):
        reply = await self.sdk.responses.create(
            model=session.model, instructions=REWRITE_INSTRUCTIONS,
            input=[{"role": "user", "content": dumps({"response": response, "instructions": instructions}, ensure_ascii=False)}],
            tool_choice="none", store=False, max_output_tokens=MAX_STYLIZE_OUTPUT_TOKENS, timeout=seconds, **settings,
        )
        self.record_usage(session, reply.usage)
        if reply.status == "incomplete":
            return ModelTurn(status="incomplete_response")
        if reply.status != "completed":
            return ModelTurn(status="failed_response")
        if any(item.type not in ("message", "reasoning")
               or (item.type == "message" and (item.role != "assistant" or
                   getattr(item, "status", None) not in (None, "completed") or
                   any(part.type != "output_text" for part in item.content))) for item in reply.output):
            return ModelTurn(status="invalid_response")
        return ModelTurn(text=reply.output_text)

    async def request_memory_maintenance(self, *, model, reasoning_effort, instructions, content, schema,
                                         max_output_tokens, seconds, usage):
        response = await self.sdk.responses.create(
            model=model, reasoning={"effort": reasoning_effort}, instructions=instructions,
            input=[{"role": "user", "content": content}], tool_choice="none", store=False, timeout=seconds,
            max_output_tokens=max_output_tokens,
            text={"format": {"type": "json_schema", "name": "memory_maintenance", "strict": True, "schema": schema}},
        )
        self.accumulate_usage(usage, getattr(response, "usage", None))
        return response

    async def request_chat_completion(self, session, messages, max_output_tokens, instructions, tools):
        # Keep the developer prefix intact and insert the current operational instructions once.
        first_conversation = next((i for i, msg in enumerate(messages) if msg["role"] != "developer"), len(messages))
        scope = {"role": "developer", "content": instructions}
        kwargs = {"model": session.model, "messages": [*messages[:first_conversation], scope, *messages[first_conversation:]],
                  "max_completion_tokens": max_output_tokens, "timeout": session.remaining_seconds}
        if session.supports_model_settings:
            kwargs["reasoning_effort"] = session.reasoning_effort
            kwargs["verbosity"] = session.verbosity
        if session.temperature is not None:
            kwargs["temperature"] = session.temperature
        if tools:
            kwargs["tools"] = tools

        response = await self.sdk.chat.completions.create(**kwargs)
        self.record_usage(session, response.usage)
        if not response.choices:
            return ModelTurn(status="empty_completion")

        choice = response.choices[0]
        message = choice.message
        if choice.finish_reason == "length":
            return ModelTurn(text=message.content or "", status="output_limit")
        if choice.finish_reason not in ("stop", "tool_calls"):
            return ModelTurn(status="incomplete_completion")

        calls = tuple(ToolCall(call.id, call.function.name, call.function.arguments)
                      for call in message.tool_calls or [] if call.type == "function")
        assistant = None
        if calls:
            assistant = message.model_dump(include={"role", "content", "tool_calls", "refusal"}, exclude_none=True)
        return ModelTurn(text=message.content or "", calls=calls, assistant_message=assistant)

    @staticmethod
    def continuation(session, input_items, turn, results):
        if session.chat_completion:
            messages = [{"role": "tool", "tool_call_id": call_id, "content": result.to_json()}
                        for call_id, result in results]
            return [*input_items, turn.assistant_message, *messages], None

        # The chain carries earlier input, including developer messages. request() supplies
        # top-level instructions for each turn because the API does not carry those forward.
        return [{"type": "function_call_output", "call_id": call_id, "output": result.to_response_output()}
                for call_id, result in results], turn.response_id

    @staticmethod
    def record_usage(session, usage):
        OpenAIClient.accumulate_usage(session.usage, usage, chat_completion=session.chat_completion)

    @staticmethod
    def accumulate_usage(total, usage, *, chat_completion=False):
        if usage is None:
            return

        if chat_completion:
            input_tokens, output_tokens = usage.prompt_tokens, usage.completion_tokens
            input_details, output_details = usage.prompt_tokens_details, usage.completion_tokens_details
        else:
            input_tokens, output_tokens = usage.input_tokens, usage.output_tokens
            input_details, output_details = usage.input_tokens_details, usage.output_tokens_details

        total.input += input_tokens or 0
        total.output += output_tokens or 0
        total.cached += getattr(input_details, "cached_tokens", 0) or 0
        total.reasoning += getattr(output_details, "reasoning_tokens", 0) or 0
