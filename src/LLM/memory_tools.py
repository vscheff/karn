from collections import Counter
from dataclasses import dataclass, field
from functools import partial
from json import dumps
from time import monotonic

from discord import ChannelType

from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError, MESSAGE_TYPES
from src.LLM.discord_tools import boolean, integer, text
from src.LLM.tools import Tool
from src.memory import DEFAULT_PAGE, DISCLOSURES, MAX_CONTENT, MAX_OFFSET, MAX_PAGE, MAX_QUERY, MAX_REVISION, SCOPES, \
                       MemoryOperationError, can_write_in_channel, check_memory_results, memory_access, prepare_memory
from src.memory_embeddings import EmbeddingUsage


MAX_MUTATIONS = 10
MAX_RESULT_BYTES = 20 * 1024
MAX_INVOCATION_BYTES = 64 * 1024


@dataclass
class MemoryInvocation:
    service: object = field(repr=False)
    mutations: int = 0
    result_bytes: int = 0
    result_tokens: int = 0
    restricted: bool = False
    write_uncertain: bool = False
    completed_write: bool = False
    outcomes: Counter = field(default_factory=Counter)
    embedding_usage: EmbeddingUsage = field(default_factory=EmbeddingUsage)
    automatic: dict = field(default_factory=dict)

    def summary(self):
        return {"mutations": self.mutations, "result_bytes": self.result_bytes, "restricted": self.restricted,
                "outcomes": dict(self.outcomes), "embeddings": self.embedding_usage.summary(), "automatic": self.automatic}


def available(session, *, automatic=False):
    scope = session.discord
    return bool(session.memory and scope and not session.chat_completion
                and (scope.prompted or (automatic and session.invocation_mode == "discretionary"
                                        and scope.guild_id is not None and not scope.author_is_bot))
                and scope.origin.type in MESSAGE_TYPES | {ChannelType.private}
                and (scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id) ==
                    (session.user_id, session.guild_id, session.channel_id, session.message_id)
                and scope.authorized(scope.cached_channel(scope.origin.id), check_private_members=False))


def properties(session, schema, *, write=False):
    if not available(session):
        return None
    if not write:
        return schema
    state, destination = session.memory, session.discord
    if (state.write_uncertain or state.mutations >= MAX_MUTATIONS or session.remaining_seconds < 1
            or session.request_count >= session.limits.max_requests):
        return None

    if destination.guild_id is not None:
        channel = destination.cached_channel(destination.origin.id)
        guild = destination.guild
        principals = destination.principals(guild) if guild else ()
        if not channel or not principals:
            return None
        if not can_write_in_channel(channel, channel.permissions_for(principals[1])):
            return None
    if destination.author_is_bot:
        if "scope" in schema:
            return {**schema, "scope": {**schema["scope"], "enum": ["user"]}}
        identifier = {**schema["memory_id"], "description": "ID of a personal memory owned by the requester"}
        return {**schema, "memory_id": identifier}
    return schema


def finish_read(session, data, rows):
    state = session.memory
    encoded = dumps(data)
    state.result_bytes += len(encoded) + 220
    state.result_tokens += get_token_len({"output": encoded})
    register_read(session, rows)


def register_read(session, rows):
    state, scope = session.memory, session.discord
    if rows:
        state.restricted |= any(row.disclosure != "public" for row in rows)
        # Recheck the memory audience without treating recall as a Discord tool lookup.
        scope.note_channel(scope.cached_channel(scope.origin.id))
        for row in rows:
            if row.disclosure == "guild":
                scope.note_channel(scope.cached_channel(row.source_channel_id), history=True, public_audience=True)


def result_room(state):
    room = min(MAX_RESULT_BYTES, MAX_INVOCATION_BYTES - state.result_bytes) - 768
    if room <= 0:
        raise MemoryOperationError("MEMORY_RESULT_LIMIT", "The invocation's memory retrieval allowance has been used.")
    return room


async def read_memories(session, execution, *, can_continue, scope=None, limit=None, offset=None, query=None,
                        value=None):
    if not available(session):
        return execution.result.fail("MEMORY_UNAVAILABLE", "Memories are unavailable in this conversation.")
    state, destination = session.memory, session.discord
    metrics = execution.memory = {"scope": scope}
    try:
        room = result_room(state)
        access = await memory_access(destination)
        if value is not None:
            row = await state.service.get(access, value)
            await check_memory_results(destination, (row,))
            data = row.summary(include_content=True)
            if len(dumps(data)) > room:
                raise MemoryOperationError("MEMORY_RESULT_LIMIT", "This memory exceeds the remaining retrieval allowance.")
            rows = [row]
            metrics.update(scope=row.scope, memory_id=str(row.id))
        else:
            rows = await state.service.listing(access, scope=scope, limit=limit, offset=offset, query=query,
                                               ranked=query is not None, embedding_usage=state.embedding_usage,
                                               embedding_deadline=monotonic() + session.remaining_seconds,
                                               refresh_access=partial(memory_access, destination), metrics=metrics)
            await check_memory_results(destination, rows)
            page_size = DEFAULT_PAGE if limit is None else limit
            results = []
            for row in rows[:page_size]:
                summary = row.summary(include_content=True)
                room -= len(dumps(summary)) + 2
                if room < 0:
                    break
                results.append(summary)
            if rows and not results:
                raise MemoryOperationError("MEMORY_RESULT_LIMIT", "No matching memory fits the remaining retrieval allowance.")
            truncated = len(results) < min(len(rows), page_size)
            has_more = len(rows) > len(results)
            data = {"memories": results, "returned_count": len(results), "has_more": has_more,
                    "truncated": truncated, "next_offset": (offset or 0) + len(results) if has_more else None}
            rows = rows[:len(results)]
        finish_read(session, data, rows)
        metrics["count"] = len(rows)
        execution.result.data = data
    except (MemoryOperationError, DiscordReadError) as error:
        state.outcomes[error.code] += 1
        execution.result.fail(error.code, str(error))


async def mutate_memory(session, execution, action, *, can_continue, **arguments):
    result, state = execution.result, session.memory
    if not available(session):
        return result.fail("MEMORY_UNAVAILABLE", "Memories are unavailable in this conversation.")
    if state.write_uncertain:
        return result.fail("MEMORY_WRITE_CLOSED", "A previous memory write could not be verified.")
    if not can_continue or state.mutations >= MAX_MUTATIONS or session.remaining_seconds < 1:
        return result.fail("EXECUTION_LIMIT_EXCEEDED", "The invocation cannot continue with another memory change.")
    metrics = execution.memory = {"operation": action, "scope": arguments.get("scope")}
    try:
        plan = await prepare_memory(state.service, session.discord, action, **arguments)
        metrics["scope"] = plan.scope
        if plan.before:
            metrics["memory_id"] = str(plan.before.id)
        access = await memory_access(session.discord, write=True, global_write=plan.scope == "global")
        if session.remaining_seconds < 1:
            raise MemoryOperationError("EXECUTION_LIMIT_EXCEEDED", "The invocation has too little active time to save the change.")
        result.side_effect = "uncertain"
        try:
            data, changed = await state.service.apply(access, plan, embedding_usage=state.embedding_usage,
                                                      embedding_deadline=monotonic() + session.remaining_seconds)
        except (MemoryOperationError, DiscordReadError) as error:
            result.side_effect = "uncertain" if getattr(error, "uncertain", False) else "none"
            raise
        result.side_effect = "completed" if changed else "none"
        result.data = data
        if "memory_id" in data:
            metrics["memory_id"] = data["memory_id"]
        state.mutations += changed
        state.outcomes["applied" if changed else "unchanged"] += 1
        state.completed_write = True
    except (MemoryOperationError, DiscordReadError) as error:
        state.outcomes[error.code] += 1
        result.fail(error.code, str(error))
    finally:
        if result.side_effect == "uncertain":
            state.write_uncertain = True


SCOPE = text("Memory scope, or null to search all accessible scopes", 10, choices=SCOPES)
DISCLOSURE = text("Requested disclosure. Use null when the default or existing disclosure fits the intended audience. "
                  "For user memories, public follows the owner across conversations and private is recallable only in a DM with Karn.",
                  10, choices=DISCLOSURES)
CONTENT = text("Self-contained statement of one independently manageable fact, preference, plan, decision, or milestone. "
               "Include the subject, relevant qualifications, and supported timing. For an update, supply the full replacement. "
               "In shared memories, name people and include their Discord user IDs when known. "
               "Identify other Discord resources by name and known ID when "
               "the scope leaves their identity ambiguous. Attribute claims to the speaker.", MAX_CONTENT)
EXPIRATION = text("Future ISO 8601 timestamp with a time zone, or null to leave expiration alone", 40)
IDENTIFIER = text("Stable memory ID", 20, required=True)
REVISION = {"type": "integer", "description": "Current revision shown in the injected memories or returned by a memory tool",
            "minimum": 1, "maximum": MAX_REVISION}
PAGE = {"scope": SCOPE, "limit": integer("Page size, or null for the default", MAX_PAGE),
        "offset": integer("Offset, or null for the first page", MAX_OFFSET, minimum=0)}


def tool(name, description, schema, handler, *, write=False):
    return Tool(name, description, schema, handler, uses_session=True, deduplicate=False,
                available_properties=partial(properties, write=write))


MEMORY_TOOLS = (
    tool("search_memories", "Find accessible memories by meaning and keyword overlap. Search when more context would help "
         "answer the user or decide what to remember.",
         {"query": text("A concise natural-language query or distinctive keywords", MAX_QUERY, required=True), **PAGE}, read_memories),
    tool("list_memories", "List accessible persistent memories in update order.", PAGE, read_memories),
    tool("get_memory", "Read one accessible memory and its current revision.", {"memory_id": IDENTIFIER},
         lambda session, execution, memory_id, *, can_continue: read_memories(session, execution, value=memory_id, can_continue=can_continue)),
    tool("save_memory", "Save one genuinely new, independently useful fact. Quietly save "
         "useful personal knowledge about the requester from authorized conversation, including earlier messages. "
         "Honor the requested scope and disclosure. "
         "Use a different scope or disclosure only if the triggering user authorized it.",
         {"content": {**CONTENT, "type": "string"},
          "scope": text("Requested memory scope", 10, required=True, choices=SCOPES),
          "disclosure": DISCLOSURE, "expires_at": EXPIRATION}, partial(mutate_memory, action="save"), write=True),
    tool("update_memory", "Update an accessible memory by ID and current revision when new information clearly supersedes "
         "or meaningfully qualifies it. Supply a full replacement that preserves details that still apply. Quietly correct "
         "personal memories using authorized conversation. Honor the requested disclosure. "
         "Use a different disclosure only if the triggering user authorized it.",
         {"memory_id": IDENTIFIER, "expected_revision": REVISION, "content": CONTENT, "disclosure": DISCLOSURE,
          "expires_at": EXPIRATION, "clear_expiration": boolean("True to remove expiration; otherwise keep it unless a timestamp was supplied")},
         lambda session, execution, memory_id, **arguments: mutate_memory(session, execution, "update", value=memory_id, **arguments),
         write=True),
    tool("delete_memory", "Delete one accessible memory at its current revision when the triggering user explicitly asks to forget it.",
         {"memory_id": IDENTIFIER, "expected_revision": REVISION},
         lambda session, execution, memory_id, **arguments: mutate_memory(session, execution, "delete", value=memory_id, **arguments),
         write=True),
)
