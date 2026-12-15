from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Optional

from discord import ChannelType

from src.LLM.discord_access import MESSAGE_TYPES, THREAD_TYPES, unavailable


SCOPES = ("user", "channel", "guild", "global")
DISCLOSURES = ("private", "channel", "guild", "public")
DEFAULT_DISCLOSURE = {"user": "public", "channel": "channel", "guild": "guild", "global": "public"}
STORAGE_LIMITS = {"user": 250, "channel": 250, "guild": 500, "global": 500}
MAX_CONTENT = 2000
MAX_QUERY = 200
MAX_SEARCH_TERMS = 10
DEFAULT_PAGE = 10
MAX_PAGE = 25
MAX_OFFSET = sum(STORAGE_LIMITS.values())
MAX_ID = (1 << 64) - 1
MAX_REVISION = (1 << 32) - 1
GUILD_SOURCES = frozenset((ChannelType.text, ChannelType.news))
SEARCH_FILLER = frozenset({
    "a", "about", "an", "are", "do", "for", "have", "is", "my", "of", "remember", "the", "what", "which", "you",
})

# Obvious credentials are rejected. This check cannot classify confidential natural language.
SECRET = re.compile(
    r"-----BEGIN [^-\n]{0,60}PRIVATE KEY-----|\b(?:sk-[\w-]{16,}|gh[pousr]_[\w]{20,}|github_pat_[\w_]{20,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|mfa\.[\w-]{32,}|[\w-]{23,28}\.[\w-]{6}\.[\w-]{27,})\b"
    r"|\bBearer\s+[\w.=-]{12,}|\b(?:password|passwd|api[_ -]?key|access[_ -]?token|client[_ -]?secret)"
    r"\s*[:=]\s*[^\s]{4,}", re.IGNORECASE)


class MemoryOperationError(Exception):
    def __init__(self, code, message, *, uncertain=False):
        super().__init__(message)
        self.code = code
        self.uncertain = uncertain


def missing_memory():
    return MemoryOperationError("MEMORY_NOT_FOUND", "This memory is unavailable in the current conversation. Use a DM with Karn to find private memories.")


def changed_memory():
    return MemoryOperationError("MEMORY_STATE_CHANGED", "This memory changed. Read its current revision before trying again.")


def denied(message="You cannot manage memories in this scope from this conversation."):
    return MemoryOperationError("PERMISSION_DENIED", message)


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_utc(value):
    return value.isoformat() + "Z" if value is not None else None


def expiration(value):
    if value is None:
        return None
    try:
        date = datetime.fromisoformat(value)
        if date.utcoffset() is None:
            raise ValueError
        date = date.astimezone(timezone.utc).replace(tzinfo=None)
        if date <= utc_now() or date.year < 1000:
            raise ValueError
    except (ValueError, OverflowError, TypeError):
        raise MemoryOperationError("INVALID_EXPIRATION", "Use a future ISO 8601 timestamp with a time zone.") from None
    return date


def memory_text(content):
    if not isinstance(content, str):
        raise MemoryOperationError("INVALID_ARGUMENT", "Supply the text to remember.")
    content = content.strip().replace("\r\n", "\n").replace("\r", "\n")
    if not 1 <= len(content) <= MAX_CONTENT or re.search(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]", content):
        raise MemoryOperationError("INVALID_ARGUMENT", f"Supply one memory of up to {MAX_CONTENT:,} characters.")
    if SECRET.search(content):
        raise MemoryOperationError("INVALID_CONTENT", "Memories cannot contain credentials or authentication secrets.")
    return content


def memory_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", value) or int(value) > MAX_ID:
        raise MemoryOperationError("INVALID_ARGUMENT", "Supply a valid memory ID.")
    return int(value)


def memory_revision(value):
    if type(value) is not int or not 1 <= value <= MAX_REVISION:
        raise MemoryOperationError("INVALID_ARGUMENT", "Supply the current positive memory revision.")
    return value


def scope_filter(value):
    if value is not None and value not in SCOPES:
        raise MemoryOperationError("INVALID_SCOPE", "Choose user, channel, guild, or global.")
    return value


def is_private_personal(scope, disclosure):
    return scope == "user" and disclosure == "private"


def ranked_terms(terms):
    words = (term.strip('.,;:!?()[]{}"').lower() for term in terms)
    return list(dict.fromkeys(word for word in words if word and word not in SEARCH_FILLER))


def search_terms(query, *, ranked=False):
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY or "\0" in query:
        raise MemoryOperationError("INVALID_ARGUMENT", f"Supply search text of up to {MAX_QUERY} characters.")
    terms = query.split()
    if ranked:
        terms = ranked_terms(terms) or terms
    if len(terms) > MAX_SEARCH_TERMS:
        raise MemoryOperationError("INVALID_ARGUMENT", "Use up to ten search terms.")
    return terms


@dataclass(frozen=True)
class Audience:
    scope: str
    owner_id: int
    disclosure: str
    guild_id: int = 0
    sources: Optional[tuple] = None

    def allows(self, row):
        return ((row.scope, row.owner_id, row.disclosure, row.guild_id)
                == (self.scope, self.owner_id, self.disclosure, self.guild_id)
                and (self.sources is None or row.source_channel_id in self.sources))


@dataclass(frozen=True)
class MemoryAccess:
    user_id: int
    guild_id: Optional[int]
    channel_id: int
    message_id: int
    public_sources: tuple = ()
    manage_channel: bool = False
    manage_guild: bool = False
    application_owner: bool = False

    def audiences(self, scope=None):
        audiences = [Audience("user", self.user_id, "public"), Audience("global", 0, "public")]
        if self.guild_id is None:
            audiences.append(Audience("user", self.user_id, "private"))
        else:
            audiences.append(Audience("channel", self.channel_id, "channel", self.guild_id))
            if self.public_sources:
                audiences.extend((Audience("user", self.user_id, "guild", self.guild_id, self.public_sources),
                                  Audience("guild", self.guild_id, "guild", self.guild_id, self.public_sources)))
        return tuple(audience for audience in audiences if scope is None or audience.scope == scope)

    def allows(self, row):
        return any(audience.allows(row) for audience in self.audiences(row.scope))

    def owner(self, scope):
        return {"user": self.user_id, "channel": self.channel_id, "guild": self.guild_id, "global": 0}[scope]

    def managing(self, scope, disclosure):
        if scope == "user":
            if disclosure == "private" and self.guild_id is not None:
                raise denied("Use a DM with Karn to manage private personal memories.")
            if disclosure == "guild" and self.guild_id is None:
                raise denied("Manage a guild-restricted personal memory in its server.")
        elif scope == "channel":
            if not self.manage_channel:
                raise denied("You need Manage Channels to manage this channel's memories.")
        elif scope == "guild":
            if not self.manage_guild:
                raise denied("You need Manage Server to manage guild memories.")
        elif self.guild_id is not None or not self.application_owner:
            raise denied("Global memories are managed by the application owner in a DM with Karn.")


def public_source(scope, channel):
    try:
        return channel.type in GUILD_SOURCES and scope.authorized(channel, history=True) \
            and scope.globally_readable(channel, history=True)
    except (AttributeError, TypeError):
        return False


def can_write_in_channel(channel, permissions):
    return permissions.send_messages_in_threads if channel.type in THREAD_TYPES else permissions.send_messages


async def memory_access(scope, *, write=False, global_write=False):
    if scope is None or scope.origin.type not in MESSAGE_TYPES | {ChannelType.private}:
        raise unavailable()
    await scope.verify_sources()
    if not scope.sources and not scope.retrieved_data:
        await scope.verify_origin()
    channel = scope.cached_channel(scope.origin.id)
    # MemoryAccess grants are checked both when preparing a change and when applying it.
    shared_writes = not scope.author_is_bot
    if scope.guild_id is None:
        owner = global_write and shared_writes and await scope.request("memory_owner", scope.bot.is_owner, scope.dm_participant)
        return MemoryAccess(scope.user_id, None, channel.id, scope.trigger_id, application_owner=owner)

    guild = scope.guild
    principals = scope.principals(guild) if guild else ()
    if not principals or not scope.authorized(channel):
        raise unavailable()
    member = principals[1]
    permissions = channel.permissions_for(member)
    if write and not can_write_in_channel(channel, permissions):
        raise denied("You cannot manage memories in this conversation.")
    sources = tuple(sorted(source.id for source in guild.channels if public_source(scope, source)))
    return MemoryAccess(scope.user_id, guild.id, channel.id, scope.trigger_id, sources,
                        shared_writes and permissions.manage_channels,
                        shared_writes and getattr(getattr(member, "guild_permissions", None), "manage_guild", False))


@dataclass(frozen=True)
class MemoryRecord:
    id: int
    scope: str
    owner_id: int
    disclosure: str
    guild_id: int
    content: str = field(repr=False)
    source_guild_id: Optional[int]
    source_channel_id: int
    source_message_id: int
    source_direct: bool
    created_at: datetime
    updated_at: datetime
    expires_at: Optional[datetime]
    revision: int

    @property
    def provenance(self):
        return self.source_guild_id, self.source_channel_id, self.source_message_id, self.source_direct

    def summary(self, *, include_content=False):
        data = {"memory_id": str(self.id), "scope": self.scope, "disclosure": self.disclosure,
                "revision": self.revision, "expires_at": iso_utc(self.expires_at)}
        if include_content:
            data.update(content=self.content, created_at=iso_utc(self.created_at), updated_at=iso_utc(self.updated_at))
        return data


@dataclass(frozen=True)
class MemoryPlan:
    action: str
    scope: str
    owner_id: int
    disclosure: str
    guild_id: int
    content: str = field(repr=False)
    expires_at: Optional[datetime]
    provenance: tuple = field(repr=False)
    requester: tuple
    before: Optional[MemoryRecord] = field(default=None, repr=False)

    @property
    def private_creation(self):
        return self.action == "save" and is_private_personal(self.scope, self.disclosure)


def policy(access, scope, disclosure, *, content_supplied, before=None):
    if disclosure not in DISCLOSURES or disclosure not in (("private", "guild", "public") if scope == "user"
                                                            else (DEFAULT_DISCLOSURE[scope],)):
        raise MemoryOperationError("INVALID_DISCLOSURE", "That disclosure policy is unavailable for this memory scope.")
    if scope == "user" and before and disclosure != before.disclosure:
        if disclosure == "guild":
            raise MemoryOperationError("INVALID_DISCLOSURE", "Create a guild-restricted memory in its server to choose that policy.")
        if disclosure == "public" and (access.guild_id is not None or before.source_guild_id is not None):
            raise MemoryOperationError("INVALID_DISCLOSURE", "Change a DM-origin personal memory to public in a DM with Karn.")
    narrowing_in_guild = (before and scope == "user" and before.disclosure in ("guild", "public")
                          and disclosure == "private" and not content_supplied)
    private_creation = before is None and is_private_personal(scope, disclosure)
    if not narrowing_in_guild and not private_creation:
        access.managing(scope, disclosure)
    if (content_supplied and (scope == "guild" or scope == "user" and disclosure == "guild")
            and access.channel_id not in access.public_sources):
        raise MemoryOperationError("UNVERIFIED_PROVENANCE", "Supply guild-wide information in a text channel readable by the whole server.")


class MemoryService:
    def __init__(self, store, embeddings=None):
        self.store = store
        self.embeddings = embeddings

    async def get(self, access, value):
        row = await self.store.get(access.audiences(), memory_id(value))
        if row is None:
            raise missing_memory()
        return row

    async def listing(self, access, *, scope=None, limit=None, offset=None, query=None, ranked=False,
                      embedding_usage=None, embedding_deadline=None, refresh_access=None, metrics=None):
        scope = scope_filter(scope)
        limit = DEFAULT_PAGE if limit is None else limit
        offset = 0 if offset is None else offset
        if (type(limit) is not int or not 1 <= limit <= MAX_PAGE
                or type(offset) is not int or not 0 <= offset <= MAX_OFFSET):
            raise MemoryOperationError("INVALID_ARGUMENT", f"Use a limit of 1–{MAX_PAGE} and an offset of 0–{MAX_OFFSET}.")
        terms = search_terms(query, ranked=ranked) if query is not None else ()
        if ranked and query is not None:
            if self.embeddings is not None:
                return await self.embeddings.search(access, scope, query, terms, limit, offset, usage=embedding_usage,
                                                    deadline=embedding_deadline, refresh_access=refresh_access, metrics=metrics)
            if metrics is not None:
                metrics["retrieval"] = "lexical"
        return await self.store.listing(access.audiences(scope), terms, limit, offset, ranked=ranked)

    async def context_search(self, access, queries, *, usage, deadline, refresh_access, metrics):
        from src.memory_embeddings import context_search

        terms = [ranked_terms(query.split())[:MAX_SEARCH_TERMS] for query in queries]
        return await context_search(self.store, self.embeddings, access, queries, terms, usage=usage, deadline=deadline,
                                    refresh_access=refresh_access, metrics=metrics)

    async def context_is_current(self, access, rows):
        revisions = {row.id: row.revision for row in rows}
        return await self.store.revisions(access.audiences(), tuple(revisions)) == revisions

    async def prepare(self, access, action, *, value=None, expected_revision=None, scope=None, content=None,
                      disclosure=None, expires_at=None, clear_expiration=False, direct=False, prior=None):
        before = None
        if action == "save":
            scope = scope_filter(scope)
            if scope is None:
                raise MemoryOperationError("INVALID_SCOPE", "Choose a memory scope.")
            disclosure = DEFAULT_DISCLOSURE[scope] if disclosure is None else disclosure
        else:
            before = prior if prior is not None else await self.get(access, value)
            if not access.allows(before):
                raise missing_memory()
            access.managing(before.scope, before.disclosure)
            if before.revision != memory_revision(expected_revision):
                raise changed_memory()
            scope = before.scope
            disclosure = before.disclosure if disclosure is None else disclosure

        requester = access.user_id, access.guild_id, access.channel_id, access.message_id
        if action == "delete":
            return MemoryPlan(action, scope, before.owner_id, before.disclosure, before.guild_id,
                              before.content, before.expires_at, before.provenance, requester, before)
        if before and content is None and disclosure == before.disclosure and expires_at is None and not clear_expiration:
            raise MemoryOperationError("INVALID_ARGUMENT", "Supply a content, disclosure, or expiration change.")
        if clear_expiration and expires_at is not None:
            raise MemoryOperationError("INVALID_EXPIRATION", "Choose one expiration change.")

        supplied = before is None or content is not None
        body = memory_text(content) if supplied else before.content
        expiry = (expiration(expires_at) if expires_at is not None else
                  before.expires_at if before and not clear_expiration else None)
        policy(access, scope, disclosure, content_supplied=supplied, before=before)
        guild_id = access.guild_id if scope in ("guild", "channel") or disclosure == "guild" else 0
        # Preserve the stored marker for raw command input. Access decisions use the Discord context.
        provenance = (*requester[1:], direct) if supplied else before.provenance
        return MemoryPlan(action, scope, access.owner(scope), disclosure, guild_id, body, expiry, provenance, requester, before)

    async def apply(self, access, plan, *, embedding_usage=None, embedding_deadline=None):
        if plan.requester != (access.user_id, access.guild_id, access.channel_id, access.message_id):
            raise denied()
        before = plan.before
        if before:
            access.managing(before.scope, before.disclosure)
            current = await self.store.get(access.audiences(before.scope), before.id)
            if current is None or current.revision != before.revision:
                raise changed_memory()
        if plan.action == "delete":
            await self.store.delete(plan)
            return {"memory_id": str(before.id), "scope": before.scope, "deleted": True}, True
        if plan.expires_at is not None and plan.expires_at <= utc_now():
            raise MemoryOperationError("INVALID_EXPIRATION", "The proposed expiration is no longer in the future.")
        supplied = before is None or plan.provenance != before.provenance or plan.content != before.content
        policy(access, plan.scope, plan.disclosure, content_supplied=supplied, before=before)
        if plan.action == "save":
            row_id, revision, expires_at, created = await self.store.create(access, plan)
            if self.embeddings is not None:
                await self.embeddings.sync(row_id, plan.content, usage=embedding_usage, deadline=embedding_deadline)
            if plan.private_creation and access.guild_id is not None:
                return {"scope": plan.scope, "disclosure": plan.disclosure, "saved": True}, created
            return {"memory_id": str(row_id), "scope": plan.scope, "disclosure": plan.disclosure,
                    "revision": revision, "expires_at": iso_utc(expires_at), "created": created}, created
        changed = await self.store.update(plan)
        if changed and self.embeddings is not None and plan.content != before.content:
            await self.embeddings.sync(before.id, plan.content, usage=embedding_usage, deadline=embedding_deadline)
        return {"memory_id": str(before.id), "scope": plan.scope, "disclosure": plan.disclosure,
                "revision": before.revision + changed, "expires_at": iso_utc(plan.expires_at), "updated": changed}, changed


async def check_memory_results(scope, rows):
    access = await memory_access(scope)
    if any(not access.allows(row) or row.expires_at is not None and row.expires_at <= utc_now() for row in rows):
        raise unavailable()
    return access


async def prepare_memory(service, destination, action, **arguments):
    access = await memory_access(destination, write=True)
    before = None if action == "save" else await service.get(access, arguments["value"])
    target = arguments.get("scope") if before is None else before.scope
    if target == "global" and access.guild_id is None:
        access = await memory_access(destination, write=True, global_write=True)
    return await service.prepare(access, action, prior=before, **arguments)
