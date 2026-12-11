from asyncio import CancelledError, timeout, to_thread
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from json import dumps
from logging import getLogger
from math import ceil, isfinite
from os import getenv
from re import fullmatch
from time import monotonic
from uuid import UUID, uuid4

from openai import APIError, APITimeoutError, RateLimitError

from src.LLM.context import ENCODING, MODEL
from src.LLM.memory_maintenance import MAINTENANCE_INSTRUCTIONS, MUTATIONS, ProposalError, parse_proposal, \
                                        proposal_schema, validate_proposal, validate_storage
from src.LLM.native_tools import env_enabled
from src.LLM.session import LUNA_REASONING_LEVELS, TokenUsage
from src.memory import MAX_ID, MemoryOperationError, iso_utc, utc_now
from src.memory_embeddings import cosine_similarity, unpack_vector
from src.memory_maintenance_store import PERSONAL_LIMIT, partition, partition_fields
from src.memory_store import fingerprint


MAX_INPUT_TOKENS = 12_000
MAX_OUTPUT_TOKENS = 6_000
REQUEST_SECONDS = 60
GROUPS_PER_OWNER = 2
SEEDS_PER_OWNER = 6
GROUP_SIZE_LIMIT = 15
# The structured schema uses six candidate-ID enums and four action values within a 1,000-value limit.
FULL_PARTITION_SIZE_LIMIT = (1000 - 4) // 6
REVIEW_VERSION = 1
logger = getLogger("discord.karn.memory.maintenance")


@dataclass(frozen=True)
class MemoryMaintenanceSettings:
    enabled: bool = False
    interval: float = 86_400
    model: str = MODEL
    reasoning_effort: str = "medium"
    max_groups: int = 20
    max_group_size: int = GROUP_SIZE_LIMIT
    min_similarity: float = 0.68
    timeout: float = 300
    max_full_partition_size: int = 50
    max_full_partition_tokens: int = 8_000

    def __post_init__(self):
        if not isfinite(self.interval) or not 60 <= self.interval <= 30 * 86_400:
            raise ValueError("MEMORY_MAINTENANCE_INTERVAL must be between 60 seconds and 30 days")
        if not isinstance(self.model, str) or not fullmatch(r"[!-~]{1,128}", self.model):
            raise ValueError("MEMORY_MAINTENANCE_MODEL must be an OpenAI model ID")
        if self.reasoning_effort not in LUNA_REASONING_LEVELS:
            raise ValueError("MEMORY_MAINTENANCE_REASONING_EFFORT is unsupported")
        if type(self.max_groups) is not int or not 1 <= self.max_groups <= 50:
            raise ValueError("MEMORY_MAINTENANCE_MAX_GROUPS must be between 1 and 50")
        if type(self.max_group_size) is not int or not 1 <= self.max_group_size <= GROUP_SIZE_LIMIT:
            raise ValueError(f"MEMORY_MAINTENANCE_MAX_GROUP_SIZE must be between 1 and {GROUP_SIZE_LIMIT}")
        if not isfinite(self.min_similarity) or not 0 <= self.min_similarity <= 1:
            raise ValueError("MEMORY_MAINTENANCE_MIN_SIMILARITY must be between 0 and 1")
        if not isfinite(self.timeout) or not 0 < self.timeout <= 1800:
            raise ValueError("MEMORY_MAINTENANCE_TIMEOUT must be greater than 0 and at most 1800 seconds")
        if type(self.max_full_partition_size) is not int or not 1 <= self.max_full_partition_size <= FULL_PARTITION_SIZE_LIMIT:
            raise ValueError(f"MEMORY_MAINTENANCE_MAX_FULL_PARTITION_SIZE must be between 1 and {FULL_PARTITION_SIZE_LIMIT}")
        if type(self.max_full_partition_tokens) is not int or not 1 <= self.max_full_partition_tokens <= MAX_INPUT_TOKENS:
            raise ValueError(f"MEMORY_MAINTENANCE_MAX_FULL_PARTITION_TOKENS must be between 1 and {MAX_INPUT_TOKENS}")

    @classmethod
    def from_env(cls):
        defaults = cls()
        enabled = "MEMORY_MAINTENANCE_ENABLED"
        return cls(enabled=bool(getenv(enabled)) and env_enabled(enabled),
                   interval=float(getenv("MEMORY_MAINTENANCE_INTERVAL") or defaults.interval),
                   model=getenv("MEMORY_MAINTENANCE_MODEL") or defaults.model,
                   reasoning_effort=getenv("MEMORY_MAINTENANCE_REASONING_EFFORT") or defaults.reasoning_effort,
                   max_groups=int(getenv("MEMORY_MAINTENANCE_MAX_GROUPS") or defaults.max_groups),
                   max_group_size=int(getenv("MEMORY_MAINTENANCE_MAX_GROUP_SIZE") or defaults.max_group_size),
                   min_similarity=float(getenv("MEMORY_MAINTENANCE_MIN_SIMILARITY") or defaults.min_similarity),
                   timeout=float(getenv("MEMORY_MAINTENANCE_TIMEOUT") or defaults.timeout),
                   max_full_partition_size=int(getenv("MEMORY_MAINTENANCE_MAX_FULL_PARTITION_SIZE") or defaults.max_full_partition_size),
                   max_full_partition_tokens=int(getenv("MEMORY_MAINTENANCE_MAX_FULL_PARTITION_TOKENS") or defaults.max_full_partition_tokens))


@dataclass
class MaintenanceRun:
    run_id: str
    trigger: str
    status: str = "completed"
    counts: Counter = field(default_factory=Counter)
    outcomes: Counter = field(default_factory=Counter)
    operations: Counter = field(default_factory=Counter)
    usage: TokenUsage = field(default_factory=TokenUsage)
    seconds: float = 0
    analyses: list = field(default_factory=list, repr=False)
    previews: dict = field(default_factory=dict, repr=False)

    def summary(self):
        return {"run_id": self.run_id, "trigger": self.trigger, "status": self.status, "seconds": round(self.seconds, 3),
                "counts": dict(self.counts), "outcomes": dict(self.outcomes), "operations": dict(self.operations),
                "usage": asdict(self.usage)}


@dataclass(frozen=True)
class MaintenanceGroup:
    rows: tuple
    records: list = field(repr=False)
    body: str = field(repr=False)
    schema: dict = field(repr=False)
    input_tokens: int
    signature: bytes
    full_partition: bool


@dataclass(frozen=True)
class MaintenancePreview:
    proposal_id: UUID
    run_id: UUID
    group: MaintenanceGroup = field(repr=False)
    proposal_json: str = field(repr=False)


def review_signature(rows, *, full_partition):
    revisions = sorted((row.id, row.revision) for row in rows)
    return fingerprint(dumps([REVIEW_VERSION, "full_partition", revisions] if full_partition else [REVIEW_VERSION, revisions]))


def eligible(row, owner_id, now):
    return (row.scope == "user" and row.owner_id == owner_id and (row.expires_at is None or row.expires_at > now)
            and ((row.disclosure in ("private", "public") and row.guild_id == 0)
                 or (row.disclosure == "guild" and row.guild_id > 0 and row.source_guild_id == row.guild_id)))


def snapshot_is_current(group, inventory):
    for row in group.rows:
        current = inventory.get(row.id)
        if (current is None or not current["active"] or current["revision"] != row.revision
                or current["fingerprint"] != fingerprint(row.content)):
            return False
        identity = ("scope", "owner_id", "disclosure", "guild_id", "expires_at", "source_guild_id", "source_channel_id")
        if any(current[key] != getattr(row, key) for key in identity):
            return False
    if group.full_partition:
        first = group.rows[0]
        fields = partition_fields(first.disclosure)
        key = partition(first)
        return sum(row["active"] and tuple(row[field] for field in fields) == key for row in inventory.values()) == len(group.rows)
    return True


def ordered_seeds(entries):
    oldest = sorted(entries, key=lambda entry: (entry.checked_at or entry.memory.created_at, entry.memory.id))
    # Reserve the first slot for the least recently considered row, even under constant edits and insertions.
    return oldest[:1] + sorted(oldest[1:], key=lambda entry: entry.reviewed_revision == entry.memory.revision)


def decode_collection(entries, dimensions):
    return {entry.memory.id: vector for entry in entries
            if (vector := unpack_vector(entry.embedding, dimensions)) is not None}


def nearest(seed, neighbors, vectors, settings):
    if (query := vectors.get(seed.id)) is None:
        return [seed]
    related = []
    for row in neighbors:
        if row.id != seed.id and (vector := vectors.get(row.id)) is not None:
            similarity = cosine_similarity(query, vector)
            if similarity >= settings.min_similarity:
                related.append((similarity, row))
    related.sort(key=lambda match: (-match[0], match[1].id))
    return [seed, *(row for _, row in related[:settings.max_group_size - 1])]


def build_group(rows, *, exact=False, full_partition_tokens=None):
    now = utc_now()
    full_partition = full_partition_tokens is not None
    limit = min(MAX_INPUT_TOKENS, full_partition_tokens) if full_partition else MAX_INPUT_TOKENS
    for size in range(len(rows), 0, -1):
        # Stable provider order and fingerprints also match when a different seed selects the same group.
        group = tuple(sorted(rows[:size], key=lambda row: row.id))
        fields = ("memory_id", "revision", "created_at", "updated_at", "expires_at", "content")
        summaries = (row.summary(include_content=True) for row in group)
        records = [{key: summary[key] for key in fields} for summary in summaries]
        body = dumps({"now_utc": iso_utc(now), "memories": records}, ensure_ascii=False, separators=(",", ":"))
        schema = proposal_schema(group)
        input_tokens = len(ENCODING.encode(MAINTENANCE_INSTRUCTIONS + body + dumps(schema, separators=(",", ":")),
                                           disallowed_special=())) + 128
        if input_tokens <= limit:
            signature = review_signature(group, full_partition=full_partition)
            return MaintenanceGroup(group, records, body, schema, input_tokens, signature, full_partition)
        if exact or full_partition:
            break
    return None


def model_text(response):
    status = getattr(response, "status", None)
    if status == "incomplete":
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        details = {"provider_reason": reason} if reason in ("max_output_tokens", "content_filter") else {}
        raise ProposalError("incomplete_response", "The provider returned an incomplete response.", **details)
    if status != "completed":
        raise ProposalError("failed_response", "Maintenance requires a completed provider response.")
    expected = "Expected one completed assistant message containing one output-text part."
    output = getattr(response, "output", None)
    if not isinstance(output, (list, tuple)):
        raise ProposalError("unexpected_output", expected)
    messages = []
    for item in output:
        kind = getattr(item, "type", None)
        if kind == "reasoning":
            continue
        content = getattr(item, "content", None)
        if (kind != "message" or getattr(item, "role", None) != "assistant"
                or getattr(item, "status", None) != "completed" or not isinstance(content, (list, tuple))):
            raise ProposalError("unexpected_output", expected)
        messages.append(content)
    if len(messages) != 1 or len(messages[0]) != 1:
        raise ProposalError("unexpected_output", expected)
    part, = messages[0]
    kind = getattr(part, "type", None)
    if kind == "refusal":
        raise ProposalError("refusal", "The model refused to return a maintenance proposal.")
    if kind != "output_text":
        raise ProposalError("unexpected_output", expected)
    return getattr(part, "text", None)


class MemoryMaintenance:
    def __init__(self, store, client, settings, embedding):
        self.store = store
        self.client = client
        self.settings = settings
        self.embedding = embedding

    async def run(self, *, owner_id=None, memory_ids=()):
        manual = owner_id is not None
        run_id = uuid4()
        report = MaintenanceRun(run_id.hex, "manual" if manual else "scheduled")
        started = monotonic()
        lease_attempted = False
        try:
            if not manual and not self.settings.enabled:
                report.status = "disabled"
            elif ((manual and (type(owner_id) is not int or not 1 <= owner_id <= MAX_ID))
                  or (memory_ids and (not manual or len(memory_ids) > self.settings.max_group_size
                                     or any(type(value) is not int or not 1 <= value <= MAX_ID for value in memory_ids)
                                     or len(set(memory_ids)) != len(memory_ids)))):
                report.status = "invalid_selection"
            else:
                async with timeout(self.settings.timeout):
                    lease_attempted = True
                    if await self.store.acquire(run_id.bytes, ceil(self.settings.timeout) + 30):
                        await self.review_collections(report, run_id.bytes, started + self.settings.timeout, owner_id, memory_ids)
                    else:
                        lease_attempted = False
                        report.status = "busy"
        except CancelledError:
            report.status = "cancelled"
            raise
        except TimeoutError:
            report.status = "run_timeout"
        except MemoryOperationError as error:
            report.status = error.code
        finally:
            if lease_attempted:
                try:
                    async with timeout(3):
                        await self.store.release(run_id.bytes)
                except (MemoryOperationError, TimeoutError):
                    report.outcomes["lease_release_failed"] += 1
            report.seconds = monotonic() - started
            logger.info("Memory maintenance %s", report.summary())
        return report

    async def review_collections(self, report, run_id, deadline, owner_id, memory_ids):
        manual = owner_id is not None
        owners = [owner_id] if manual else await self.store.owners(self.settings.max_groups * 2)
        report.counts["owners_selected"] = len(owners)
        for owner in owners:
            if report.counts["selected"] >= self.settings.max_groups:
                report.outcomes["group_limit"] += 1
                break
            try:
                await self.review_owner(report, run_id, deadline, owner, manual, memory_ids)
            except MemoryOperationError as error:
                report.outcomes[error.code] += 1

    async def review_owner(self, report, run_id, deadline, owner_id, manual, memory_ids):
        entries = await self.store.collection(owner_id, self.embedding, progress=not manual, memory_ids=memory_ids)
        report.counts["owners_considered"] += 1
        if len(entries) > PERSONAL_LIMIT:
            report.outcomes["collection_limit"] += 1
            return
        now = utc_now()
        entries = [entry for entry in entries if eligible(entry.memory, owner_id, now)]
        partitions = defaultdict(list)
        for entry in entries:
            partitions[partition(entry.memory)].append(entry.memory)
        report.counts["partitions_considered"] += len(partitions)

        if memory_ids:
            by_id = {entry.memory.id: entry.memory for entry in entries}
            rows = [by_id[value] for value in memory_ids if value in by_id]
            if len(rows) != len(memory_ids) or len({partition(row) for row in rows}) != 1:
                report.status = "invalid_selection"
                return
            group = await to_thread(build_group, rows, exact=True)
            await self.analyze(report, run_id, deadline, rows[0], group, "manual_group", manual=True)
            return

        vectors = await to_thread(decode_collection, entries, self.embedding.dimensions) if self.embedding.enabled else {}
        report.counts["compatible_vectors"] += len(vectors)
        reviewed = {entry.group_fingerprint for entry in entries if entry.group_fingerprint is not None}
        covered = set()
        full_partition_attempts = {}
        budget = self.settings.max_groups if manual else GROUPS_PER_OWNER
        scan_limit = budget * 3 if manual else SEEDS_PER_OWNER
        selected = scanned = 0
        for entry in ordered_seeds(entries):
            if scanned >= scan_limit or selected >= budget or report.counts["selected"] >= self.settings.max_groups:
                break
            seed = entry.memory
            key = partition(seed)
            # A complete partition takes one seed slot, even when its signature is already known.
            if full_partition_attempts.get(key):
                continue
            scanned += 1
            if seed.id in covered:
                report.outcomes["overlap"] += 1
                continue
            report.counts["seeds_considered"] += 1
            if not manual:
                try:
                    await self.store.checked(seed, run_id)
                except MemoryOperationError as error:
                    report.outcomes[error.code] += 1
                    continue
            group = None
            if key not in full_partition_attempts:
                if len(partitions[key]) <= self.settings.max_full_partition_size:
                    group = await to_thread(build_group, partitions[key],
                                            full_partition_tokens=self.settings.max_full_partition_tokens)
                full_partition_attempts[key] = group is not None
            if group is None:
                rows = await to_thread(nearest, seed, partitions[key], vectors, self.settings)
                group = await to_thread(build_group, rows)
            if group is not None and group.signature in reviewed:
                report.outcomes["unchanged"] += 1
                continue
            if group is not None:
                covered.update(row.id for row in group.rows)
            reason = ("manual_selection" if manual else "unreviewed" if entry.reviewed_revision is None else
                      "revised" if entry.reviewed_revision != seed.revision else "related_group_changed")
            selected += 1
            await self.analyze(report, run_id, deadline, seed, group, reason, manual=manual)

    async def analyze(self, report, run_id, deadline, seed, group, reason, *, manual):
        started = monotonic()
        usage = asdict(report.usage)
        report.counts["selected"] += 1
        proposal, error = None, None
        parsed, actionable, diagnostic = False, False, None
        try:
            if group is None:
                raise ProposalError("input_limit", "The selected records and request schema exceed the input budget.")
            current = await self.store.inventory(seed.owner_id)
            if not snapshot_is_current(group, current):
                raise ProposalError("stale", "The candidate snapshot changed before inference.")
            seconds = min(REQUEST_SECONDS, deadline - monotonic())
            if seconds <= 0:
                raise ProposalError("run_timeout", "The run deadline elapsed before inference.")
            report.counts["requests"] += 1
            if group.full_partition:
                report.counts["full_partition_requests"] += 1
            async with timeout(seconds):
                response = await self.client.request_memory_maintenance(
                    model=self.settings.model, reasoning_effort=self.settings.reasoning_effort,
                    instructions=MAINTENANCE_INSTRUCTIONS, content=group.body, schema=group.schema,
                    max_output_tokens=MAX_OUTPUT_TOKENS, seconds=seconds, usage=report.usage,
                )
            proposal = parse_proposal(model_text(response))
            parsed = True
            validated = validate_proposal(proposal, group.rows)
            current = await self.store.inventory(seed.owner_id)
            if not snapshot_is_current(group, current):
                raise ProposalError("stale", "The candidate snapshot changed during inference.")
            validate_storage(validated, group.rows, current)
            actions = Counter(operation["action"] for operation in validated["operations"])
            actionable = bool(MUTATIONS.intersection(actions))
            if not manual:
                if not await self.store.reviewed(seed, group.rows, group.signature, actionable, run_id,
                                                 full_partition=group.full_partition):
                    raise ProposalError("stale", "The lease or candidate snapshot changed before review progress was recorded.")
                report.counts["reviews_recorded"] += 1
            report.operations.update(actions)
            report.counts["conflicts"] += len(validated["unresolved_conflicts"])
            report.counts["actionable"] += int(actionable)
        except ProposalError as failure:
            error = str(failure)
            if manual:
                diagnostic = failure.diagnostic
            if error not in {"input_limit", "stale", "run_timeout", "incomplete_response", "failed_response", "refusal"}:
                report.counts["invalid_proposals"] += 1
        except (TimeoutError, APITimeoutError):
            error = "request_timeout"
        except RateLimitError:
            error = "rate_limited"
        except (APIError, OSError):
            error = "provider_error"
        except MemoryOperationError as failure:
            error = failure.code

        report.outcomes[error or "valid"] += 1
        if manual:
            selection = ("exact" if reason == "manual_group" else "full_partition" if group and group.full_partition else
                         "semantic_neighbors" if group and len(group.rows) > 1 else "singleton")
            detail = {"seed_id": str(seed.id), "reason": reason, "selection": selection, "disclosure": seed.disclosure,
                      "expires_at": iso_utc(seed.expires_at), "candidates": group.records if group else [seed.summary(include_content=True)],
                      "status": error or "current", "actionable": error is None and actionable,
                      "input_token_estimate": group.input_tokens if group else None,
                      "seconds": round(monotonic() - started, 3),
                      "usage": {key: val - usage[key] for key, val in asdict(report.usage).items()}}
            if parsed:
                if error is None:
                    detail["proposal"] = validated
                    if group.full_partition:
                        preview = MaintenancePreview(uuid4(), UUID(bytes=run_id), group, dumps(validated, ensure_ascii=False))
                        detail["proposal_id"] = preview.proposal_id.hex
                        report.previews[preview.proposal_id.hex] = preview
                else:
                    detail["rejected_proposal"] = proposal
            detail["execution_eligible"] = "proposal_id" in detail
            if diagnostic is not None:
                detail["diagnostic"] = diagnostic
            report.analyses.append(detail)
