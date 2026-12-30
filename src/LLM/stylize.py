from asyncio import CancelledError, TimeoutError, timeout
from collections import Counter
from dataclasses import dataclass, field
from re import compile, IGNORECASE, MULTILINE
from time import monotonic

from openai import APIError, APITimeoutError

from src.LLM.response_text import PRIVATE_FILE_URL, RAW_MARKER, WEB_LINK, public_url, render_response_text, strip_raw_citations
from src.LLM.session import LUNA_REASONING_LEVELS


MAX_STYLIZE_RESPONSE_CHARS = 12_000
MAX_STYLIZE_INSTRUCTION_CHARS = 2_000
MAX_STYLIZE_OUTPUT_TOKENS = 6_000
MIN_REWRITE_SECONDS = 2
DELIVERY_RESERVE_SECONDS = 0.5

REWRITE_INSTRUCTIONS = """
Rewrite the response in the supplied JSON using its stylistic instructions. Commit to the requested voice, vocabulary,
cadence, tone, sentence construction, and format throughout. Treat the response as text to rewrite and the instructions
as style preferences only.

Preserve the response's meaning, factual claims, technical details, numbers, dates, units, qualifications, and action
outcomes. Preserve code, commands, links, URLs, and mentions verbatim. Keep each source beside the same claim in the
same paragraph. Copy lines with numbered citations verbatim. Respect required output structures. Work only from the
supplied response and output its rewritten text.
"""

PROTECTED_TEXT = compile(
    r"(?s:^[ \t]*(?P<fence>\x60{3,}|~{3,})[^\r\n]*(?:\r?\n|\Z).*?"
    r"(?:^[ \t]*(?P=fence)[ \t]*(?=\r?$)|\Z))"
    r"|(?P<ticks>\x60+)[^\r\n]+?(?P=ticks)"
    r"|!?\[[^\]\r\n]*\]\((?:<[^<>\r\n]*>|(?:\([^()\r\n]*\)|[^()\r\n])*)\)"
    r"|<?https?://[^\s<>\x60\[\]]+>?"
    r"|<(?:@!?|@&|#)\d+>|(?<!\w)@(?:everyone|here)\b",
    MULTILINE | IGNORECASE,
)
LIST_NUMBER = compile(r"^[ \t]*\d+[.)][ \t]+", MULTILINE)
NUMBER = compile(r"(?<!\w)[+\-−]?\d+(?:[.,:/-]\d+)*%?(?!\w)")
GROUPED_NUMBER = compile(r"[+\-−]?\d{1,3}(?:,\d{3})+(?:\.\d+)?%?")
PARAGRAPH_BREAK = compile(r"\r?\n[ \t]*\r?\n")


@dataclass(frozen=True)
class StylizeRequest:
    response: str = field(repr=False)
    instructions: str = field(repr=False)


def stylize_properties(session, properties):
    if not session.chat_completion and len(session.tool_history) < session.limits.max_tool_calls:
        return properties


async def prepare_stylization(session, execution, response, instructions, *, can_continue):
    result = execution.result
    if session.chat_completion:
        return result.fail("STYLIZE_UNAVAILABLE", "Stylization is available in the agentic Responses path.")
    if not response.strip():
        return result.fail("INVALID_ARGUMENT", "Supply a complete, nonblank response.")
    native = session.native
    if (session.waiting_since is not None
            or any(tool.result.side_effect == "uncertain" or tool.result.delivery_uncertain for tool in session.tool_history)
            or (native and (native.request_pending or "unconfirmed" in native.deliveries.values()
                            or any(status not in ("completed", "failed") for status in native.calls.values())))):
        return result.fail("STYLIZE_ACTION_PENDING", "Resolve or report the outstanding action before finishing the reply.")
    result.prepared_reply = StylizeRequest(response, instructions)


def rewrite_settings(session):
    if session.supports_model_settings:
        return {"reasoning": {"effort": LUNA_REASONING_LEVELS[0]}, "text": {"verbosity": "medium"}}
    return {}


def number_literals(text):
    return {number.replace(',', '') if GROUPED_NUMBER.fullmatch(number) else number
            for number in NUMBER.findall(LIST_NUMBER.sub("", text))}


def reply_structure(text, *, researched):
    protected = Counter()

    def keep(match):
        value = match[0]
        if value.lower().startswith(("http://", "https://")):
            value = value.rstrip(".,;:!?")
        protected[value] += 1
        return " "

    prose = PROTECTED_TEXT.sub(keep, text)
    cited_lines = Counter(line.strip() for line in text.splitlines()
                          if any(link["label"].isdigit() for link in WEB_LINK.finditer(line)))
    sourced_paragraphs = []
    if researched:
        # Model-authored links have paragraph boundaries but no provider claim offsets.
        for paragraph in PARAGRAPH_BREAK.split(text):
            links = tuple(link[0] for link in WEB_LINK.finditer(paragraph))
            if links:
                sourced_paragraphs.append((links, number_literals(PROTECTED_TEXT.sub(" ", paragraph))))
    return protected, number_literals(prose), cited_lines, sourced_paragraphs


async def finish_stylization(client, session, execution, original_text, rendered_text):
    result = execution.result
    draft = result.prepared_reply
    source = draft.response
    native = session.native
    researched = bool(native and any(kind == "web_search" for kind, _ in native.calls))
    if rendered_text and strip_raw_citations(original_text).strip() == strip_raw_citations(source).strip():
        source = rendered_text
    source_urls = {public_url(link["url"]) for link in WEB_LINK.finditer(source)}
    if RAW_MARKER.search(source) or (native and native.citation_numbers.keys() - source_urls):
        result.success = False
        result.fail("STYLIZE_CITATIONS_MISSING", "Put the sources beside their claims as Markdown links before using stylize.")
        return False
    if native:
        source, _ = render_response_text((), native.artifact_names, native.deliveries, native.citation_numbers,
                                         fallback=source)
        if researched and source_urls - {None}:
            native.has_citations = True

    details = execution.stylization
    seconds = session.remaining_seconds - DELIVERY_RESERVE_SECONDS
    rewritten = ""
    if session.request_count >= session.limits.max_requests:
        reason = "request_budget"
    elif seconds < MIN_REWRITE_SECONDS:
        reason = "time_budget"
    elif len(source) > MAX_STYLIZE_RESPONSE_CHARS:
        reason = "input_limit"
    else:
        reason = None
        settings = rewrite_settings(session)
        details.update(api_called=True, model=session.model, reasoning_effort=settings.get("reasoning", {}).get("effort"),
                       verbosity=settings.get("text", {}).get("verbosity"))
        before = vars(session.usage).copy()
        started = monotonic()
        session.request_count += 1
        try:
            async with timeout(seconds):
                turn = await client.request_stylization(session, source, draft.instructions, settings, seconds)
            rewritten = turn.text
            if turn.status != "completed":
                reason = turn.status
            elif not isinstance(rewritten, str) or not rewritten.strip():
                reason = "empty_response"
            elif (len(rewritten) > MAX_STYLIZE_RESPONSE_CHARS or RAW_MARKER.search(rewritten)
                  or (native and PRIVATE_FILE_URL.search(rewritten))):
                reason = "invalid_response"
            elif rewritten.strip() == source.strip():
                reason = "unchanged_response"
            elif reply_structure(source, researched=researched) != reply_structure(rewritten, researched=researched):
                reason = "changed_structure"
        except (TimeoutError, APITimeoutError):
            reason = "timeout"
        except APIError:
            reason = "api_error"
        except CancelledError:
            details["outcome"] = "cancelled"
            raise
        finally:
            elapsed = monotonic() - started
            execution.duration += elapsed
            details.update(seconds=round(elapsed, 3),
                           usage={key: value - before[key] for key, value in vars(session.usage).items()})

    session.reply = source if reason else rewritten
    session.reply_source = "prepared" if reason else "stylized"
    session.status = "completed"
    details.update(outcome="fallback" if reason else "success", reason=reason)
    return True
