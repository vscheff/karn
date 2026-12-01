from dataclasses import dataclass
from os import getenv
from typing import Optional

from openai import AsyncOpenAI

from src.LLM.context import get_request_instructions
from src.LLM.tools import ToolCall


@dataclass
class ModelTurn:
    text: str = ""
    calls: tuple = ()
    status: str = "completed"
    response_id: Optional[str] = None
    assistant_message: Optional[dict] = None


class OpenAIClient:
    def __init__(self, client=None):
        self.client = client if client is not None else AsyncOpenAI(api_key=getenv("CHATGPT_TOKEN"), max_retries=0)

    async def request(self, session, input_items, max_output_tokens, previous_response_id):
        instructions = get_request_instructions(session)
        tools = [definition for tool in session.tools if (definition := tool.definition(session)) is not None]
        if session.chat_completion:
            return await self.request_chat_completion(session, input_items, max_output_tokens, instructions, tools)

        kwargs = {"model": session.model, "input": input_items, "instructions": instructions,
                  "max_output_tokens": max_output_tokens, "timeout": session.remaining_seconds}
        if session.supports_model_settings:
            kwargs["reasoning"] = {"effort": session.reasoning_effort}
            kwargs["text"] = {"verbosity": session.verbosity}
        if tools:
            kwargs["tools"] = tools
        if previous_response_id is not None:
            kwargs["previous_response_id"] = previous_response_id

        response = await self.client.responses.create(**kwargs)
        self.record_usage(session, response.usage)
        if response.status == "incomplete":
            if getattr(response.incomplete_details, "reason", None) == "max_output_tokens":
                return ModelTurn(text=response.output_text, status="output_limit")
            return ModelTurn(status="incomplete_response")
        if response.status not in (None, "completed"):
            return ModelTurn(status="failed_response")

        calls = tuple(ToolCall(item.call_id, item.name, item.arguments if item.status in (None, "completed") else None)
                      for item in response.output if item.type == "function_call")
        return ModelTurn(text=response.output_text, calls=calls, response_id=response.id)

    async def request_chat_completion(self, session, messages, max_output_tokens, instructions, tools):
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

        response = await self.client.chat.completions.create(**kwargs)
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

        # The parent response carries the original messages and reasoning items.
        return [{"type": "function_call_output", "call_id": call_id, "output": result.to_json()}
                for call_id, result in results], turn.response_id

    @staticmethod
    def record_usage(session, usage):
        if usage is None:
            return

        if session.chat_completion:
            input_tokens, output_tokens = usage.prompt_tokens, usage.completion_tokens
            input_details, output_details = usage.prompt_tokens_details, usage.completion_tokens_details
        else:
            input_tokens, output_tokens = usage.input_tokens, usage.output_tokens
            input_details, output_details = usage.input_tokens_details, usage.output_tokens_details

        session.usage.input += input_tokens or 0
        session.usage.output += output_tokens or 0
        session.usage.cached += getattr(input_details, "cached_tokens", 0) or 0
        session.usage.reasoning += getattr(output_details, "reasoning_tokens", 0) or 0
