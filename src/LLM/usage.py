"""Local inference accounting. Only explicitly selected metadata can reach the log."""
from asyncio import CancelledError
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from json import dumps
from logging import getLogger
from re import fullmatch
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from openai import APIConnectionError, APIStatusError, APITimeoutError


logger = getLogger("discord.karn.usage")
speech_origin = ContextVar("speech_origin", default=(None, "direct"))


def field(obj, name):
    # SDK models can give an omitted field a default of zero.
    if isinstance(obj, dict):
        return obj.get(name)
    provided = getattr(obj, "model_fields_set", None)
    if isinstance(provided, set) and name not in provided:
        return None
    return getattr(obj, name, None)


def model_name(value):
    if isinstance(value, str) and fullmatch(r"(?:gpt-|tts-|text-embedding-|o[1-9])[a-zA-Z0-9._-]{1,70}", value):
        return value
    return None


def count(value):
    return type(value) is int and 0 <= value < 2**63


def normalize(usage, api, model):
    chat = api == "chat_completions"
    inp, out = ("prompt_tokens", "completion_tokens") if chat else ("input_tokens", "output_tokens")
    details = field(usage, inp + "_details")
    ttl = field(details, "cache_write_tokens_details")
    fields = {"input": field(usage, inp), "output": field(usage, out),
              "reasoning": field(field(usage, out + "_details"), "reasoning_tokens"),
              "cached": field(details, "cached_tokens"), "writes": field(details, "cache_write_tokens"),
              "writes_30m": field(ttl, "ttl_30m_tokens"), "writes_12h": field(ttl, "ttl_12h_tokens")}
    invalid = usage is not None and not (isinstance(usage, dict) or hasattr(usage, inp) or hasattr(usage, out))
    split_invalid = False
    for key, value in fields.items():
        if value is not None and not count(value):
            fields[key] = None
            invalid = True
            if key in ("writes_30m", "writes_12h"):
                split_invalid = True

    total, cached, writes = fields["input"], fields["cached"], fields["writes"]
    short, long = fields["writes_30m"], fields["writes_12h"]
    combined = field(usage, "total_tokens")
    if combined is not None and (not count(combined) or (
            None not in (total, fields["output"]) and combined != total + fields["output"])):
        invalid = True
        fields["invalid_total"] = True
    if fields["output"] is not None and (fields["reasoning"] or 0) > fields["output"]:
        fields["reasoning"] = None
        invalid = True
    fields["ordinary"] = None
    if split_invalid or (ttl is not None and short is None and long is None) or (
            writes is not None and ((short or 0) + (long or 0) > writes
                                    or (None not in (short, long) and short + long != writes))):
        invalid = True
        split_invalid = True
        fields["writes_30m"] = fields["writes_12h"] = None
    if total is not None and (cached or 0) + (writes or 0) > total:
        invalid = True
        fields["cached"] = fields["writes"] = fields["writes_30m"] = fields["writes_12h"] = None
    elif None not in (total, cached, writes) and fullmatch(r"gpt-6-luna(-\d{4}-\d\d-\d\d)?", model or ""):
        fields["ordinary"] = total - cached - writes
    fields["ttl_detail"] = ("invalid" if split_invalid else
                            "reported" if None not in (fields["writes_30m"], fields["writes_12h"]) else
                            "not_applicable" if chat else "missing" if ttl is None else "partial")
    partial = any(fields[key] is None for key in ("input", "output", "reasoning", "cached", "writes"))
    partial |= ttl is not None and None in (short, long)
    status = "invalid" if invalid else "partial" if partial else "reported"
    return fields, "missing" if usage is None else status


def image_usage(image):
    inputs, cached = field(image, "input_tokens_details"), field(image, "cached_tokens_details")
    outputs = field(image, "output_tokens_details")
    values = {"image_input": field(image, "input_tokens"), "image_cached": field(image, "cached_tokens"),
              "image_output": field(image, "output_tokens"), "image_text_in": field(inputs, "text_tokens"),
              "image_pixels_in": field(inputs, "image_tokens"), "image_text_cached": field(cached, "cached_text_tokens"),
              "image_pixels_cached": field(cached, "cached_image_tokens"),
              "image_text_out": field(outputs, "text_tokens"), "image_pixels_out": field(outputs, "image_tokens")}
    return {k: v if count(v) else None for k, v in values.items()}


def hosted_usage(response, tools):
    usage = field(response, "tool_usage")
    image = field(usage, "image_gen")
    output = field(response, "output")
    if not isinstance(output, (tuple, list)):
        output = ()
    actions = [field(item, "type") for item in output]
    result = image_usage(image)
    searches = field(field(usage, "web_search"), "num_requests")
    result["searches"] = searches if count(searches) else None
    container = next((t["container"] for t in tools if t["type"] == "code_interpreter"), None)
    generation = next((t for t in tools if t["type"] == "image_generation"), {})
    result.update(hosted_present=usage is not None, search_action="web_search_call" in actions,
                  image_action="image_generation_call" in actions, image_model=model_name(generation.get("model")),
                  container_action="code_interpreter_call" in actions,
                  container_request="reuse" if isinstance(container, str) else "auto" if container else None,
                  container_observed=any(field(item, "type") == "code_interpreter_call" and field(item, "container_id")
                                         for item in output))
    return result


def outcome(response, api, error):
    if isinstance(error, CancelledError):
        return "cancelled"
    if isinstance(error, (TimeoutError, APITimeoutError)):
        return "timeout"
    if error is not None or response is None:
        return "failed"
    if api == "chat_completions":
        choices = field(response, "choices")
        if not isinstance(choices, (tuple, list)) or not choices:
            return "failed"
        if field(field(choices[0], "message"), "refusal"):
            return "refused"
        return "completed" if field(choices[0], "finish_reason") in ("stop", "tool_calls") else "incomplete"
    if api == "responses":
        status = field(response, "status")
        if status == "failed" or field(response, "error"):
            return "failed"
        if status != "completed":
            return "cancelled" if status == "cancelled" else "incomplete"
        items = field(response, "output")
        if isinstance(items, (list, tuple)) and any(
                field(part, "type") == "refusal" for item in items if field(item, "type") == "message"
                and isinstance(field(item, "content"), (list, tuple)) for part in field(item, "content")):
            return "refused"
    return "completed"


@contextmanager
def attempt(api, purpose, model, *, parent=None, mode="direct", index=1, totals=None, coverage=None, tools=(), **metrics):
    # The caller assigns the SDK return value before any application validation.
    call = SimpleNamespace(response=None, tokens=None)
    started = monotonic()
    error = None
    try:
        yield call
    except BaseException as exc:
        error = exc
        raise
    finally:
        try:
            elapsed = monotonic() - started
            reply = call.response
            usage = field(reply, "usage") if api != "tts" else None
            resolved = model_name(field(reply, "model")) if reply is not None and api != "tts" else None
            tier = field(reply, "service_tier") if api in ("responses", "chat_completions") else None
            if tier not in ("default", "priority", "flex", "scale", "auto", "fast", "ultrafast"):
                tier = None
            state = "unmetered"
            if api in ("responses", "chat_completions"):
                values, state = normalize(usage, api, resolved or model_name(model))
                metrics.update(values)
                if totals is not None:
                    for key in ("input", "output", "cached", "reasoning"):
                        setattr(totals, key, getattr(totals, key) + (values[key] or 0))
                if coverage is not None:
                    coverage[state] += 1
                    for key in ("input", "output", "cached", "reasoning", "ordinary", "writes", "writes_30m", "writes_12h"):
                        if values[key] is not None:
                            if key in ("ordinary", "writes", "writes_30m", "writes_12h"):
                                coverage[key] += values[key]
                            coverage[key + "_reported"] += 1
                if api == "responses":
                    metrics.update(hosted_usage(reply, tools))
            elif api == "images":
                values = image_usage(usage)
                metrics.update(values, image_model=model_name(model))
                state = "missing" if usage is None else "partial" if None in (
                    values["image_input"], values["image_output"]) else "reported"
            elif api == "embeddings":
                tokens = field(usage, "prompt_tokens")
                call.tokens = tokens if count(tokens) else None
                metrics["input"] = call.tokens
                state = "missing" if usage is None else "reported" if call.tokens is not None else "invalid"
            code = error.status_code if isinstance(error, APIStatusError) else None
            name = model_name(model)
            status = outcome(reply, api, error)
            category = None
            if status == "failed":
                category = "http" if code else "connection" if isinstance(error, APIConnectionError) else "provider"
            elif status != "completed":
                category = status
            event = dict(v=1, time=datetime.now(timezone.utc).isoformat(), event=uuid4().hex, parent=parent,
                         mode=mode, api=api, purpose=purpose, index=max(1, index), model=name, resolved=resolved,
                         tier=tier, seconds=round(elapsed, 6), status=status, error=category,
                         http_status=code if count(code) and 100 <= code <= 599 else None,
                         usage_present=usage is not None, coverage=state, **metrics)
            logger.info("Inference %s", dumps(event, separators=(",", ":"), allow_nan=False))
        except Exception:
            # Accounting must never replace a provider result, exception or cancellation.
            pass


async def generate(create, kwargs, *, session=None, purpose=None, usage=None, report=None):
    chat = "messages" in kwargs
    tools = kwargs.get("tools", ())
    continued = "previous_response_id" in kwargs
    if session is not None:
        parent, mode, index = session.invocation_id, session.invocation_mode, session.request_count
        usage, coverage = session.usage, session.usage_coverage
        purpose = purpose or ("continuation" if continued or (chat and index > 1) else "initial")
    else:
        parent, mode = (report.run_id, "maintenance") if report else (None, "maintenance")
        index, coverage = (report.counts["requests"], report.usage_coverage) if report else (1, None)
    with attempt("chat_completions" if chat else "responses", purpose, kwargs["model"], parent=parent,
                 mode=mode, index=index, totals=usage, coverage=coverage, tools=tools, tool_count=len(tools),
                 hosted=[t["type"] for t in tools if t["type"] != "function"], continued=continued,
                 effort=kwargs.get("reasoning_effort") if chat else kwargs.get("reasoning", {}).get("effort"),
                 verbosity=kwargs.get("verbosity") if chat else kwargs.get("text", {}).get("verbosity")) as call:
        call.response = await create(**kwargs)
        return call.response
