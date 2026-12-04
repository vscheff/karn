from collections import Counter
from dataclasses import dataclass, field, replace
from functools import partial
from json import dumps
import re
from typing import Awaitable, Callable

from src.LLM.context import get_token_len
from src.LLM.discord_access import DiscordReadError
from src.LLM.discord_tools import boolean, integer, text
from src.LLM.tools import Tool
from src.memory import DEFAULT_DISCLOSURE, DEFAULT_PAGE, DISCLOSURES, MAX_CONTENT, MAX_OFFSET, MAX_PAGE, MAX_QUERY, \
                       MAX_REVISION, SCOPES, MemoryOperationError, check_memory_results, memory_access, memory_text, \
                       prepare_memory


MAX_MUTATIONS = 10
MAX_RESULT_BYTES = 20 * 1024
MAX_INVOCATION_BYTES = 64 * 1024
SAVE_VERBS = "save|store|add|create|record|put|keep|share"
INTENTS = (
    ("save", re.compile(rf"^(?:remember\b|(?:{SAVE_VERBS})\b.*\bmemor(?:y|ies)\b)", re.I)),
    ("update", re.compile(r"^(?:update|edit|correct|change|revise|make|mark|set)\b.*\bmemor(?:y|ies)\b", re.I)),
    ("delete", re.compile(r"^(?:forget\b|stop remembering\b|(?:delete|remove)\b.*\bmemor(?:y|ies)\b)", re.I)),
)
REQUEST_PREFIX = re.compile(r"^(?:(?:actually|also|by the way)[,\s]+)*(?:(?:can|could|would|will) you\s+)?(?:please\s+)?", re.I)
QUOTED_TEXT = re.compile(r'```[\s\S]*?(?:```|\Z)|`[^`\r\n]+`|"[^"\r\n]*"|“[^”]*”|(?m:^[ \t]*>[^\n]*)')
AUDIENCES = {
    "private": ("user", "private"),
    "public": ("user", "public"),
    "guild-restricted": ("user", "guild"),
    "channel": ("channel", "channel"),
    "thread": ("channel", "channel"),
    "guild": ("guild", "guild"),
    "server": ("guild", "guild"),
    "global": ("global", "public"),
}
PERSONAL_AUDIENCES = {AUDIENCES["private"], AUDIENCES["public"]}
SCOPE_REQUEST = re.compile(
    rf"(?:^(?:{SAVE_VERBS})\s+|\b(?:as|in|to)\s+)(?:(?:a|the|our|this)\s+)?"
    r"(private|public|guild-restricted|channel|thread|guild|server|global) memor(?:y|ies)\b", re.I)
GUILD_SAVE_REQUEST = re.compile(
    rf"^(?:remember|{SAVE_VERBS})\s+(?:(?:this|that|it)\s+)?(?:"
    r"(?:as\s+)?(?:(?:a|the|our|this)\s+)?(?:guild|server)(?:[-\u2010-\u2015\s]?wide)?"
    r"\s+(?:conventions?|rules?|polic(?:y|ies)|memor(?:y|ies))"
    r"|(?:guild|server)[-\u2010-\u2015\s]?wide"
    r"|for\s+(?:everyone\s+(?:in|on)\s+)?(?:this|the|our)\s+(?:(?:whole|entire)\s+)?(?:guild|server))\b", re.I)
CONVERSATION_AUDIENCE = re.compile(r"\bfor (?:this|the|our) (?:whole |entire )?(channel|thread|guild|server)\s*[.!?]?$", re.I)
PRIVATE_REQUEST = re.compile(r"\b(?:privately|DM[- ]only|only in (?:our |a )?DMs?|between us)\b", re.I)
PRIVATE_SUFFIX = re.compile(
    r"\b(?:as a private memory|only in (?:our |a )?DMs?|keep (?:it|this|that) (?:just )?between us)[.!?]?\s*$", re.I)
RECALL_OVERVIEW = re.compile(
    r"\b(?:what|which)\b[^.!?\n]*\b(?:(?:do )?you (?:remember|recall)|(?:have|did) you (?:saved?|stored?|remember(?:ed)?))\b",
    re.I)
DISCLOSURE_REQUEST = re.compile(
    r"^(?:make|mark|set|change|update|edit)\b.*\bmemor(?:y|ies)(?:\s+#?\d+)?\s+"
    r"(?:(?:disclosure|visibility)\s+)?(?:to\s+|as\s+)?(?:be\s+)?(private|public|guild-restricted)\b", re.I)


@dataclass
class MemoryInvocation:
    service: object = field(repr=False)
    prompt: str = field(repr=False)
    compose: Callable[..., Awaitable[str]] = field(repr=False)
    intents: frozenset = frozenset()
    requested_audiences: frozenset = frozenset()
    recall_overview: bool = False
    personal_revisions: dict = field(default_factory=dict, repr=False)
    mutations: int = 0
    result_bytes: int = 0
    result_tokens: int = 0
    read_content: bool = False
    restricted: bool = False
    write_uncertain: bool = False
    completed_write: bool = False
    outcomes: Counter = field(default_factory=Counter)

    @classmethod
    def from_prompt(cls, service, text, *, prefix, aliases, bot_id, compose):
        body = text.strip()
        words = body.split(None, 1)
        if prefix and words and words[0].casefold() in {f"{prefix}{name}".casefold() for name in aliases}:
            body = words[1] if len(words) > 1 else ""
        # Strip the legacy prompt option and the address before interpreting the request.
        body = re.sub(rf"^(?:-w\s+)*(?:(?:<@!?{bot_id}>|Karn\b)[,:\s]+)?(?:-w\s+)*", "", body,
                      count=1, flags=re.I)
        intents, audiences = set(), set()
        # The separator keeps words on opposite sides of a quote from matching one excerpt.
        unquoted = QUOTED_TEXT.sub("\0", body)
        request_text = unquoted.replace("\0", " ")
        for clause in re.split(r"(?<=[.!?;])\s+|\n+", request_text):
            request = REQUEST_PREFIX.sub("", clause.lstrip(), count=1)
            # Separate an explicit audience label from the fact being supplied.
            header = re.split(r"\s+(?:(?:stating|saying)\s+)?that(?!\s+(?:as|for|in)\b)\s+|:\s+|\s+--\s+",
                              request, maxsplit=1, flags=re.I)[0]
            guild_save = GUILD_SAVE_REQUEST.fullmatch(header.rstrip(" ,.!?"))
            action = "save" if guild_save else next((action for action, pattern in INTENTS if pattern.match(request)), None)
            if action:
                intents.add(action)
            if action in ("save", "update"):
                names = (SCOPE_REQUEST.findall(header) + CONVERSATION_AUDIENCE.findall(header)
                         if action == "save" else DISCLOSURE_REQUEST.findall(header))
                if guild_save:
                    names.append("guild")
                if action == "save" and (PRIVATE_REQUEST.search(header) or PRIVATE_SUFFIX.search(request)):
                    names.append("private")
                audiences.update(AUDIENCES[name.lower()] for name in names)
        if "save" in intents and PRIVATE_SUFFIX.search(request_text):
            audiences.add(AUDIENCES["private"])
        source_text = body if intents & {"save", "update"} else unquoted
        return cls(service, source_text, compose, frozenset(intents), frozenset(audiences),
                   recall_overview=bool(RECALL_OVERVIEW.search(request_text)))

    def summary(self):
        return {"mutations": self.mutations, "result_bytes": self.result_bytes, "restricted": self.restricted,
                "requested_audiences": sorted(self.requested_audiences),
                "outcomes": dict(self.outcomes)}


def available(session):
    scope = session.discord
    return bool(session.memory and scope and scope.prompted and not session.chat_completion
                and (scope.user_id, scope.guild_id, scope.origin.id, scope.trigger_id) ==
                    (session.user_id, session.guild_id, session.channel_id, session.message_id)
                and scope.authorized(scope.cached_channel(scope.origin.id), check_private_members=False))


def properties(session, schema, *, action=None):
    if not available(session):
        return None
    state = session.memory
    if not action:
        return schema
    if state.write_uncertain or state.mutations >= MAX_MUTATIONS:
        return None
    if action == "save":
        if "delete" in state.intents and "save" not in state.intents:
            return None
        requested = state.requested_audiences if "save" in state.intents else frozenset()
        scopes, disclosures = zip(*(requested or PERSONAL_AUDIENCES))
        disclosure_order = dict.fromkeys(("public", *DISCLOSURES))
        # The handler also checks scope and disclosure if a call ignores this schema.
        return {**schema, "scope": {**schema["scope"], "enum": [scope for scope in SCOPES if scope in scopes]},
                "disclosure": {**schema["disclosure"], "enum": [d for d in disclosure_order if d in disclosures] + [None]}}
    if action == "update" and state.personal_revisions and "delete" not in state.intents:
        return schema
    return schema if action in state.intents else None


def finish_read(session, data, rows):
    state, scope = session.memory, session.discord
    encoded = dumps(data)
    state.result_bytes += len(encoded) + 220
    state.result_tokens += get_token_len({"output": encoded})
    if rows:
        state.read_content = True
        state.restricted |= any(row.disclosure != "public" for row in rows)
        scope.used = True
        scope.retrieved_data |= state.restricted
        scope.note_channel(scope.cached_channel(scope.origin.id))
        for row in rows:
            if (row.scope, row.disclosure) in PERSONAL_AUDIENCES:
                state.personal_revisions[str(row.id)] = row.revision
            elif row.disclosure == "guild":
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
            ranked = query is not None
            include_recent = ranked and scope == "user" and state.recall_overview
            rows = await state.service.listing(access, scope=scope, limit=limit, offset=offset, query=query,
                                               ranked=ranked, include_recent=include_recent)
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
            if include_recent:
                data["may_include_recent_candidates"] = True
            rows = rows[:len(results)]
        finish_read(session, data, rows)
        metrics["count"] = len(rows)
        execution.result.data = data
    except (MemoryOperationError, DiscordReadError) as error:
        state.outcomes[error.code] += 1
        execution.result.fail(error.code, str(error))


def allows_mutation(state, action, arguments):
    if action == "save":
        audience = arguments["scope"], arguments["disclosure"]
        if "save" in state.intents and state.requested_audiences:
            return audience in state.requested_audiences
        return audience in PERSONAL_AUDIENCES and ("delete" not in state.intents or "save" in state.intents)
    if action in state.intents:
        return True
    return (action == "update" and "delete" not in state.intents and arguments.get("content") is not None
            and not any(arguments.get(key) for key in ("disclosure", "expires_at", "clear_expiration"))
            and state.personal_revisions.get(arguments["value"]) == arguments["expected_revision"])


def source_excerpt(prompt, content, *, allow_cosmetic):
    if content in prompt:
        return content
    # A standalone fact may have been separated by a comma in the original sentence.
    if allow_cosmetic and (phrase := content.rstrip(".,;").rstrip()):
        match = re.search(rf"(?<!\w){re.escape(phrase)}(?=$|[\s.,;:!?)\]])", prompt, re.I)
        if match:
            return match.group()
    return None


async def mutate_memory(session, execution, action, *, can_continue, **arguments):
    result, state = execution.result, session.memory
    if not available(session):
        return result.fail("MEMORY_UNAVAILABLE", "Memories are unavailable in this conversation.")
    if state.write_uncertain:
        return result.fail("MEMORY_WRITE_CLOSED", "A previous memory write could not be verified.")
    if not can_continue or state.mutations >= MAX_MUTATIONS or session.remaining_seconds < 1:
        return result.fail("EXECUTION_LIMIT_EXCEEDED", "The invocation cannot continue with another memory change.")
    if action == "save" and arguments["disclosure"] is None:
        scope = arguments["scope"]
        requested = [disclosure for requested_scope, disclosure in state.requested_audiences if scope == requested_scope]
        arguments["disclosure"] = requested[0] if len(requested) == 1 else DEFAULT_DISCLOSURE[scope]
    if not allows_mutation(state, action, arguments):
        return result.fail("MEMORY_INTENT_REQUIRED", "This change needs a direct request or a correction to a personal memory just retrieved.")
    metrics = execution.memory = {"operation": action, "scope": arguments.get("scope")}
    try:
        automatic_edit = action == "update" and action not in state.intents
        if arguments.get("content") is not None:
            content = memory_text(arguments["content"])
            prompt = state.prompt.replace("\r\n", "\n").replace("\r", "\n")
            excerpt = source_excerpt(prompt, content, allow_cosmetic=action == "save")
            if excerpt is None:
                raise MemoryOperationError("UNVERIFIED_PROVENANCE", "Supply the supporting excerpt from the triggering message.")
            arguments.update(content=excerpt, direct=True)
        plan = await prepare_memory(state.service, session.discord, action, **arguments)
        metrics["scope"] = plan.scope
        if plan.before:
            metrics["memory_id"] = str(plan.before.id)
            if automatic_edit and (plan.before.scope, plan.before.disclosure) not in PERSONAL_AUDIENCES:
                raise MemoryOperationError("MEMORY_INTENT_REQUIRED", "Ask directly to edit a shared memory.")
            if plan.disclosure != plan.before.disclosure and (plan.scope, plan.disclosure) not in state.requested_audiences:
                raise MemoryOperationError("MEMORY_INTENT_REQUIRED", "Ask directly for the intended disclosure of this memory.")

        if arguments.get("content") is not None:
            before = plan.before
            if before:
                await check_memory_results(session.discord, (before,))
            body = await state.compose(session, plan.content, scope=plan.scope,
                                       existing=before.content if before else None,
                                       request=prompt.replace("\0", " ") if before else None)
            provenance = plan.provenance
            if before and (before.source_guild_id is not None or not before.source_direct):
                # A revision can carry forward information from the earlier audience.
                provenance = (*provenance[:3], False)
            plan = replace(plan, content=memory_text(body), provenance=provenance)

        access = await memory_access(session.discord, write=True, global_write=plan.scope == "global")
        if session.remaining_seconds < 1:
            raise MemoryOperationError("EXECUTION_LIMIT_EXCEEDED", "The invocation has too little active time to save the change.")
        result.side_effect = "uncertain"
        try:
            data, changed = await state.service.apply(access, plan)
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
DISCLOSURE = text("Use null for the default or existing audience. For user memories, public follows the requester across conversations and private is DM-only.",
                  10, choices=DISCLOSURES)
CONTENT = text("Copy the supporting words from the current user message. Karn drafts the stored statement from that excerpt.", MAX_CONTENT)
EXPIRATION = text("Future ISO 8601 timestamp with a time zone, or null to leave expiration alone", 40)
IDENTIFIER = text("Stable memory ID", 20, required=True)
REVISION = {"type": "integer", "description": "Revision most recently retrieved for this memory",
            "minimum": 1, "maximum": MAX_REVISION}
PAGE = {"scope": SCOPE, "limit": integer("Page size, or null for the default", MAX_PAGE),
        "offset": integer("Offset, or null for the first page", MAX_OFFSET, minimum=0)}


def tool(name, description, schema, handler, *, action=None):
    return Tool(name, description, schema, handler, uses_session=True, deduplicate=False,
                available_properties=partial(properties, action=action))


MEMORY_TOOLS = (
    tool("search_memories", "Rank accessible memories by keyword overlap. Broad questions about personal memories can also return recent candidates. Check relevance before using them.",
         {"query": text("Distinctive keywords about the requested topic", MAX_QUERY, required=True), **PAGE}, read_memories),
    tool("list_memories", "List accessible persistent memories in update order.", PAGE, read_memories),
    tool("get_memory", "Read one accessible memory and its current revision.", {"memory_id": IDENTIFIER},
         lambda session, execution, memory_id, *, can_continue: read_memories(session, execution, value=memory_id, can_continue=can_continue)),
    tool("save_memory", "Save one independently manageable fact, preference, or decision. Call once for each separate fact the user supplies.",
         {"content": {**CONTENT, "type": "string"},
          "scope": text("Memory scope", 10, required=True, choices=SCOPES),
          "disclosure": DISCLOSURE, "expires_at": EXPIRATION}, partial(mutate_memory, action="save"), action="save"),
    tool("update_memory", "Correct one accessible memory at its current revision, including a clear correction to a personal detail just retrieved.",
         {"memory_id": IDENTIFIER, "expected_revision": REVISION, "content": CONTENT, "disclosure": DISCLOSURE,
          "expires_at": EXPIRATION, "clear_expiration": boolean("True to remove expiration; otherwise keep it unless a timestamp was supplied")},
         lambda session, execution, memory_id, **arguments: mutate_memory(session, execution, "update", value=memory_id, **arguments),
         action="update"),
    tool("delete_memory", "Delete one accessible memory at its current revision when the user asks to forget it.",
         {"memory_id": IDENTIFIER, "expected_revision": REVISION},
         lambda session, execution, memory_id, **arguments: mutate_memory(session, execution, "delete", value=memory_id, **arguments),
         action="delete"),
)
