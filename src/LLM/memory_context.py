from asyncio import TimeoutError, timeout
from dataclasses import dataclass
from functools import partial
from itertools import zip_longest
from json import dumps, loads
from math import isfinite
from os import getenv
from time import monotonic

from src.LLM.context import AUTO_MEMORY_MSG, ENCODING, MAX_INPUT_TOKENS, RESTRICTED_DATA_MSG, get_request_instructions, \
                            get_token_len
from src.LLM.discord_access import DiscordReadError
from src.LLM.memory_tools import available, register_read
from src.LLM.native_tools import env_enabled
from src.memory import MAX_PAGE, MemoryOperationError, check_memory_results, memory_access
from src.memory_embeddings import RESPONSE_RESERVE_SECONDS


MAX_HISTORY_QUERIES = 5
MAX_QUERY_INPUT_TOKENS = 2000
MAX_TOKENS_PER_QUERY = 400
MAX_RESULTS_PER_HISTORY_QUERY = 3


@dataclass(frozen=True)
class AutoMemorySettings:
    enabled: bool = True
    max_memories: int = 10
    max_tokens: int = 2000
    timeout: float = 2.0
    diagnostics: bool = False

    def __post_init__(self):
        if (type(self.max_memories) is not int or not 1 <= self.max_memories <= MAX_PAGE
                or type(self.max_tokens) is not int or not 1 <= self.max_tokens <= 4000):
            raise ValueError(f"Automatic memory limits must be 1 to {MAX_PAGE} entries and 1 to 4000 tokens")
        if not isfinite(self.timeout) or not 0 < self.timeout <= 5:
            raise ValueError("MEMORY_AUTO_RETRIEVAL_TIMEOUT must be greater than zero and at most 5 seconds")

    @classmethod
    def from_env(cls):
        defaults = cls()
        diagnostics = "MEMORY_AUTO_RETRIEVAL_DIAGNOSTICS"
        return cls(enabled=env_enabled("MEMORY_AUTO_RETRIEVAL_ENABLED"),
                   max_memories=int(getenv("MEMORY_AUTO_RETRIEVAL_MAX_MEMORIES") or defaults.max_memories),
                   max_tokens=int(getenv("MEMORY_AUTO_RETRIEVAL_MAX_TOKENS") or defaults.max_tokens),
                   timeout=float(getenv("MEMORY_AUTO_RETRIEVAL_TIMEOUT") or defaults.timeout),
                   diagnostics=bool(getenv(diagnostics)) and env_enabled(diagnostics))


def conversation_record(item):
    if item["role"] == "user":
        content = item["content"][0]
        # Discord message records are encoded by the context builder. Image labels are plain text.
        if content["type"] == "input_text" and content["text"].startswith("{"):
            return loads(content["text"])
    return {}


def retrieval_queries(items, user_id, message_id):
    if not items:
        return None, []
    trigger = conversation_record(items[-1])
    if (trigger.get("author_id"), trigger.get("message_id"), trigger.get("triggering_request")) != (str(user_id), str(message_id), True):
        return None, []
    remaining = MAX_QUERY_INPUT_TOKENS
    seen = set()

    def bounded(text):
        nonlocal remaining
        text = " ".join(text.replace("\0", " ").split())
        limit = min(remaining, MAX_TOKENS_PER_QUERY)
        tokens = ENCODING.encode(text, disallowed_special=())
        if len(tokens) > limit:
            tokens = tokens[:limit]
            text = ENCODING.decode(tokens, errors="ignore").strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            remaining -= len(tokens)
            return text

    primary = bounded(trigger["message"])
    history = []
    for item in reversed(items[:-1]):
        if not remaining or len(history) >= MAX_HISTORY_QUERIES:
            break
        record = conversation_record(item)
        if record.get("author_id") == str(user_id) and record.get("triggering_request") is False:
            if query := bounded(record["message"]):
                history.append(query)
    return primary, history


def merge_rankings(primary, history):
    seen = set()

    def unique(rows):
        for row in rows:
            if row is not None and row.id not in seen:
                seen.add(row.id)
                yield row

    history_rows = (row for group in zip_longest(*(rank[:MAX_RESULTS_PER_HISTORY_QUERY] for rank in history)) for row in group)
    for current, earlier in zip_longest(unique(primary), unique(history_rows)):
        if current is not None:
            yield "primary", current
        if earlier is not None:
            yield "history", earlier


def memory_context_item(entries):
    data = {"type": "retrieved_memories", "memories": entries}
    return {"role": "user", "content": [{"type": "input_text", "text": dumps(data, ensure_ascii=False, separators=(",", ":"))}]}


def select_context(primary, history, max_memories, max_tokens):
    item, tokens = None, 0
    selected, entries = [], []
    for source, row in merge_rankings(primary, history):
        summary = row.summary(include_content=True)
        entry = {key: summary[key] for key in ("memory_id", "scope", "disclosure", "revision", "content")}
        candidate = memory_context_item([*entries, entry])
        size = get_token_len(candidate)
        if size <= max_tokens:
            entries.append(entry)
            selected.append((source, row))
            item, tokens = candidate, size
            if len(selected) == max_memories:
                break
    return item, selected, tokens


async def add_initial_memories(session, items, input_tokens, settings):
    state = session.memory
    metrics = state.automatic
    metrics.update(mode="skipped", selected=0, tokens=0)
    if not settings.enabled or not available(session):
        metrics["reason"] = "disabled" if not settings.enabled else "unavailable"
        return items, input_tokens
    guidance_tokens = get_token_len({"content": AUTO_MEMORY_MSG + RESTRICTED_DATA_MSG})
    budget = min(settings.max_tokens, MAX_INPUT_TOKENS - input_tokens - guidance_tokens)
    seconds = min(settings.timeout, session.remaining_seconds - RESPONSE_RESERVE_SECONDS)
    if budget <= 0 or seconds <= 0:
        metrics["reason"] = "budget"
        return items, input_tokens

    started = monotonic()
    usage = state.embedding_usage
    request_count, embedding_seconds = usage.requests, usage.seconds
    destination = session.discord
    try:
        async with timeout(seconds):
            primary, history = retrieval_queries(items, session.user_id, session.message_id)
            metrics.update(primary_queries=int(primary is not None), history_queries=len(history))
            queries = ([primary] if primary else []) + history
            if not queries:
                metrics["reason"] = "no_queries"
                return items, input_tokens
            access = await memory_access(destination)
            rankings = await state.service.context_search(access, queries, usage=usage, deadline=started + seconds,
                                                         refresh_access=partial(memory_access, destination), metrics=metrics)
            primary_rank, history_ranks = (rankings[0], rankings[1:]) if primary else ([], rankings)
            item, selected, tokens = select_context(primary_rank, history_ranks, settings.max_memories, budget)
            if not selected:
                return items, input_tokens
            rows = [row for _, row in selected]
            access = await check_memory_results(destination, rows)
            if not await state.service.context_is_current(access, rows):
                metrics.update(mode="skipped", reason="memory_changed")
                return items, input_tokens
    except TimeoutError:
        metrics.update(mode="skipped", reason="timeout")
        return items, input_tokens
    except (MemoryOperationError, DiscordReadError) as error:
        metrics.update(mode="skipped", reason=error.code)
        return items, input_tokens
    finally:
        metrics.update(seconds=round(monotonic() - started, 3), embedding_requests=usage.requests - request_count,
                       embedding_seconds=round(usage.seconds - embedding_seconds, 3))

    previous_instructions = get_token_len({"content": get_request_instructions(session)})
    register_read(session, rows)
    primary_count = sum(source == "primary" for source, _ in selected)
    metrics.update(selected=len(rows), tokens=tokens, primary_selected=primary_count, history_selected=len(rows) - primary_count)
    if settings.diagnostics:
        metrics["entries"] = [{"memory_id": str(row.id), "revision": row.revision, "source": source} for source, row in selected]
    instructions = get_token_len({"content": get_request_instructions(session)})
    return [*items[:-1], item, items[-1]], input_tokens + tokens + instructions - previous_instructions
