from asyncio import Semaphore, TimeoutError, timeout, to_thread
from dataclasses import dataclass, field
from logging import getLogger
from math import fsum, hypot, isfinite
from operator import mul
from os import getenv
from re import fullmatch
from struct import error as StructError, pack, unpack
from time import monotonic

from openai import APIError

from src.LLM.native_tools import env_enabled
from src.LLM.usage import attempt
from src.memory import MemoryOperationError


REQUEST_SECONDS = 2.0
FOREGROUND_SECONDS = 3.0
RESPONSE_RESERVE_SECONDS = 2.0
MAX_INVOCATION_REQUESTS = 8
BACKFILL_INTERVAL_SECONDS = 60
BACKFILL_SECONDS = 20
BACKFILL_LIMIT = 100
BACKFILL_BATCH_SIZE = 20
BACKFILL_MAX_REQUESTS = 5
SEMANTIC_MIN_SIMILARITY = 0.30
CONTEXT_MIN_SIMILARITY = 0.38
CONTEXT_EMBEDDING_SECONDS = 1.25
CONTEXT_RANKING_RESERVE = 0.30
LEXICAL_WEIGHT = 1.25
FUSION_K = 20

logger = getLogger("discord.karn.memory")


@dataclass(frozen=True)
class EmbeddingSettings:
    enabled: bool = True
    model: str = "text-embedding-3-small"
    dimensions: int = 1536

    def __post_init__(self):
        if not isinstance(self.model, str) or not fullmatch(r"[!-~]{1,128}", self.model):
            raise ValueError("MEMORY_EMBEDDING_MODEL must be an OpenAI model ID of up to 128 ASCII characters")
        if type(self.dimensions) is not int or not 1 <= self.dimensions <= 65535 // 4:
            raise ValueError("MEMORY_EMBEDDING_DIMENSIONS must fit a MySQL BLOB of float32 values")

    @classmethod
    def from_env(cls):
        defaults = cls()
        return cls(enabled=env_enabled("MEMORY_EMBEDDINGS_ENABLED"),
                   model=getenv("MEMORY_EMBEDDING_MODEL") or defaults.model,
                   dimensions=int(getenv("MEMORY_EMBEDDING_DIMENSIONS") or defaults.dimensions))


@dataclass
class EmbeddingUsage:
    requests: int = 0
    inputs: int = 0
    input_tokens: int = 0
    seconds: float = 0
    failures: int = 0
    valid_vectors: int = 0
    index_failures: int = 0
    stored: int = 0
    skipped_writes: int = 0
    cache_hits: int = 0
    queries: dict = field(default_factory=dict, repr=False)
    parent: str | None = None
    mode: str = "direct"

    def summary(self):
        return {"requests": self.requests, "inputs": self.inputs, "input_tokens": self.input_tokens,
                "seconds": round(self.seconds, 3), "failures": self.failures, "valid_vectors": self.valid_vectors,
                "index_failures": self.index_failures, "stored": self.stored, "skipped_writes": self.skipped_writes,
                "cache_hits": self.cache_hits}


def unit_vector(values):
    try:
        norm = hypot(*values)
    except OverflowError:
        return None
    return tuple(value / norm for value in values) if norm > 0 and isfinite(norm) else None


def pack_vector(values, dimensions):
    if (not isinstance(values, (list, tuple)) or len(values) != dimensions
            or any(type(value) not in (float, int) for value in values)):
        return None
    normalized = unit_vector(values)
    return pack(f"<{dimensions}f", *normalized) if normalized is not None else None


def unpack_vector(blob, dimensions):
    if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) != dimensions * 4:
        return None
    try:
        return unit_vector(unpack(f"<{dimensions}f", blob))
    except (StructError, BufferError):
        return None


def response_vectors(response, model, dimensions, count):
    entries = getattr(response, "data", None)
    if getattr(response, "model", None) != model or not isinstance(entries, (list, tuple)):
        return {}
    vectors, seen = {}, set()
    for entry in entries:
        index = getattr(entry, "index", None)
        if type(index) is not int or not 0 <= index < count or index in seen:
            return {}
        seen.add(index)
        if (vector := pack_vector(getattr(entry, "embedding", None), dimensions)) is not None:
            vectors[index] = vector
    return vectors


def foreground_deadline(deadline):
    local_deadline = monotonic() + FOREGROUND_SECONDS
    return local_deadline if deadline is None else min(local_deadline, deadline - RESPONSE_RESERVE_SECONDS)


def decode_candidates(rows, dimensions):
    return {row["id"]: (row["fingerprint"], vector) for row in rows
            if (vector := unpack_vector(row["embedding"], dimensions)) is not None}


def cosine_similarity(left, right):
    return fsum(map(mul, left, right))


def hybrid_rank(rows, vectors, query, *, min_similarity=SEMANTIC_MIN_SIMILARITY, min_lexical_matches=1):
    # SQL supplies rows in descending update time and ID. Stable sorts retain that order on ties.
    lexical = sorted(((row.id, hits) for _, hits, row in rows if hits >= min_lexical_matches),
                     key=lambda match: match[1], reverse=True)
    semantic, eligible = [], 0
    if query is not None:
        for digest, _, row in rows:
            stored = vectors.get(row.id)
            if stored is None or digest != stored[0] or len(stored[1]) != len(query):
                continue
            eligible += 1
            similarity = cosine_similarity(stored[1], query)
            if similarity >= min_similarity:
                semantic.append((row.id, similarity))
    semantic.sort(key=lambda match: match[1], reverse=True)
    scores = {row_id: LEXICAL_WEIGHT / (FUSION_K + rank) for rank, (row_id, _) in enumerate(lexical, 1)}
    for rank, (row_id, _) in enumerate(semantic, 1):
        scores[row_id] = scores.get(row_id, 0) + 1 / (FUSION_K + rank)
    ranked = [row for _, _, row in rows if row.id in scores]
    ranked.sort(key=lambda row: scores[row.id], reverse=True)
    return ranked, eligible


def rank_context_queries(rows, vectors, query_vectors, terms):
    ranks, eligible = [], 0
    for index, (query, words) in enumerate(zip(query_vectors, terms)):
        matches = [(digest, hits[index], row) for digest, hits, row in rows]
        ranked, count = hybrid_rank(matches, vectors, query, min_similarity=CONTEXT_MIN_SIMILARITY,
                                    min_lexical_matches=2 if len(words) > 2 else 1)
        ranks.append(ranked)
        eligible = max(eligible, count)
    return ranks, eligible


async def context_search(store, embeddings, access, queries, terms, *, usage, deadline, refresh_access, metrics):
    vectors, query_vectors = {}, [None] * len(queries)
    if embeddings is not None and embeddings.enabled:
        settings = embeddings.settings
        end = min(deadline - CONTEXT_RANKING_RESERVE, monotonic() + CONTEXT_EMBEDDING_SECONDS)
        attempted = False
        if end > monotonic():
            try:
                async with timeout(end - monotonic()):
                    rows = await store.semantic_vectors(access.audiences(), settings.model, settings.dimensions,
                                                        include_missing=True)
                    if not rows:
                        metrics.update(mode="empty", authorized_candidates=0)
                        return [[] for _ in queries]
                    vectors = await to_thread(decode_candidates, rows, settings.dimensions)
                    if vectors and settings == embeddings.settings:
                        attempted = True
                        query_vectors = await embeddings.query_vectors(queries, usage, end, cache_failures=False,
                                                                       purpose="retrieval")
            except (MemoryOperationError, TimeoutError):
                usage.index_failures += 1
                metrics["fallback"] = "semantic_unavailable"
            access = await refresh_access()
        else:
            metrics["fallback"] = "semantic_budget"
        if settings != embeddings.settings:
            vectors = {}
        if not any(query_vectors):
            metrics.setdefault("fallback", "query_embedding_unavailable" if attempted else "no_compatible_vectors")
    else:
        metrics["fallback"] = "embeddings_disabled"

    rows = await store.search_candidates(access.audiences(), terms)
    ranks, eligible = await to_thread(rank_context_queries, rows, vectors, query_vectors, terms)
    metrics.update(mode="hybrid" if eligible else "lexical", authorized_candidates=len(rows), semantic_candidates=eligible)
    return ranks


class MemoryEmbeddings:
    def __init__(self, store, sdk, settings):
        self.store = store
        self.sdk = sdk
        self.settings = settings
        self.requests = Semaphore(2)
        self.pending_after = 0
        self.audit_after = 0
        self.batch_size = BACKFILL_BATCH_SIZE
        self.backfill_failures = 0
        self.next_backfill = 0.0

    @property
    def enabled(self):
        return self.settings.enabled and self.store.has_embeddings

    async def generate(self, texts, usage, *, seconds=REQUEST_SECONDS, purpose="embedding"):
        if not self.settings.enabled or not texts or seconds <= 0:
            return {}
        started = monotonic()
        seconds = min(seconds, REQUEST_SECONDS)
        try:
            async with timeout(seconds):
                async with self.requests:
                    usage.requests += 1
                    usage.inputs += len(texts)
                    with attempt("embeddings", purpose, self.settings.model, parent=usage.parent, mode=usage.mode,
                                 index=usage.requests, inputs=len(texts)) as call:
                        response = call.response = await self.sdk.embeddings.create(
                            model=self.settings.model, dimensions=self.settings.dimensions,
                            input=list(texts), encoding_format="float", timeout=seconds)
            usage.input_tokens += call.tokens or 0
            vectors = response_vectors(response, self.settings.model, self.settings.dimensions, len(texts))
        except (APIError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
            vectors = {}
        finally:
            usage.seconds += monotonic() - started
        usage.failures += len(vectors) != len(texts)
        usage.valid_vectors += len(vectors)
        return vectors

    async def store_vectors(self, targets, vectors, usage):
        if vectors:
            entries = [(targets[index]["id"], targets[index]["fingerprint"], vector) for index, vector in vectors.items()]
            stored = await self.store.save_embeddings(self.settings.model, self.settings.dimensions, entries)
            usage.stored += stored
            usage.skipped_writes += len(entries) - stored

    async def sync(self, row_id, content, *, usage=None, deadline=None):
        if not self.enabled:
            return
        metrics = usage if usage is not None else EmbeddingUsage()
        end = foreground_deadline(deadline)
        if metrics.requests >= MAX_INVOCATION_REQUESTS or end <= monotonic():
            return
        try:
            async with timeout(end - monotonic()):
                target = await self.store.embedding_target(row_id, content, self.settings.model, self.settings.dimensions)
                if target is not None and unpack_vector(target["embedding"], self.settings.dimensions) is None:
                    vectors = await self.generate([content], metrics, seconds=end - monotonic(), purpose="sync")
                    await self.store_vectors([target], vectors, metrics)
        except (MemoryOperationError, TimeoutError):
            metrics.index_failures += 1
        if usage is None and (metrics.requests or metrics.index_failures or metrics.failures):
            logger.info("Memory embedding sync %s", metrics.summary())

    async def query_vectors(self, queries, usage, end, *, cache_failures=True, purpose="search"):
        settings = self.settings
        keys = [(settings.model, settings.dimensions, query) for query in queries]
        missing = dict.fromkeys(key for key in keys if key not in usage.queries)
        usage.cache_hits += sum(key in usage.queries for key in keys)
        if missing and usage.requests < MAX_INVOCATION_REQUESTS and end > monotonic():
            vectors = await self.generate([key[2] for key in missing], usage, seconds=end - monotonic(), purpose=purpose)
            if settings == self.settings:
                for index, key in enumerate(missing):
                    vector = unpack_vector(vectors.get(index), settings.dimensions)
                    if vector is not None or cache_failures:
                        usage.queries[key] = vector
        return [usage.queries.get(key) for key in keys]

    async def search(self, access, scope, query, terms, limit, offset, *, usage, deadline, refresh_access, metrics):
        usage = EmbeddingUsage() if usage is None else usage
        metrics = {} if metrics is None else metrics
        metrics["retrieval"] = "lexical"
        query = " ".join(query.split())
        settings = self.settings
        key = settings.model, settings.dimensions, query
        end = foreground_deadline(deadline)
        if key in usage.queries and usage.queries[key] is None:
            usage.cache_hits += 1
        elif self.enabled and end > monotonic() and (key in usage.queries or usage.requests < MAX_INVOCATION_REQUESTS):
            query_vector = None
            try:
                async with timeout(end - monotonic()):
                    rows = await self.store.semantic_vectors(access.audiences(scope), settings.model, settings.dimensions)
                    vectors = await to_thread(decode_candidates, rows, settings.dimensions) if rows else {}
                    if vectors and settings == self.settings:
                        query_vector, = await self.query_vectors([query], usage, end)
            except (MemoryOperationError, TimeoutError):
                usage.index_failures += 1
            if query_vector is not None and settings == self.settings:
                # Recheck current access after the provider request, before using any similarity scores.
                if refresh_access is not None:
                    access = await refresh_access()
                try:
                    async with timeout(end - monotonic()):
                        rows = await self.store.search_candidates(access.audiences(scope), [terms])
                        matches = [(digest, hits[0], row) for digest, hits, row in rows]
                        ranked, eligible = await to_thread(hybrid_rank, matches, vectors, query_vector)
                        metrics["semantic_candidates"] = eligible
                        if eligible:
                            metrics["retrieval"] = "hybrid"
                            return ranked[offset:offset + limit + 1]
                except (MemoryOperationError, TimeoutError):
                    usage.index_failures += 1
        return await self.store.listing(access.audiences(scope), terms, limit, offset, ranked=True)

    async def backfill_targets(self, limit):
        model, dimensions = self.settings.model, self.settings.dimensions
        pending_limit = limit - min(20, limit // 5)
        pending = await self.store.embedding_backlog(model, dimensions, self.pending_after, pending_limit)
        self.pending_after = pending[-1]["id"] if len(pending) == pending_limit else 0
        if audit_limit := limit - len(pending):
            # A rotating audit also catches corrupt vectors whose metadata and byte length still match.
            audit = await self.store.embedding_backlog(model, dimensions, self.audit_after, audit_limit, audit=True)
            self.audit_after = audit[-1]["id"] if len(audit) == audit_limit else 0
            pending.extend(row for row in audit if unpack_vector(row["embedding"], dimensions) is None)
        return pending

    async def backfill(self, *, limit=BACKFILL_LIMIT, seconds=BACKFILL_SECONDS):
        if not self.enabled or monotonic() < self.next_backfill:
            return
        usage = EmbeddingUsage()
        targets = []
        batch_size = self.batch_size
        limit = min(limit, BACKFILL_LIMIT, batch_size * BACKFILL_MAX_REQUESTS)
        if limit <= 0 or seconds <= 0:
            return
        try:
            async with timeout(min(seconds, BACKFILL_SECONDS)):
                targets = await self.backfill_targets(limit)
                for start in range(0, len(targets), batch_size):
                    batch = targets[start:start + batch_size]
                    vectors = await self.generate([row["content"] for row in batch], usage, purpose="backfill")
                    if not vectors:
                        # Reduce batches on subsequent passes so a rejected row can be isolated.
                        self.batch_size = min(self.batch_size, max(1, len(batch) // 2))
                    await self.store_vectors(batch, vectors, usage)
        except (MemoryOperationError, TimeoutError):
            usage.index_failures += 1
        if usage.index_failures or (usage.failures and not usage.valid_vectors):
            self.backfill_failures += 1
            self.next_backfill = monotonic() + min(900, BACKFILL_INTERVAL_SECONDS * 2 ** min(self.backfill_failures, 4))
        else:
            self.backfill_failures = 0
            self.next_backfill = 0.0
        if targets or usage.index_failures:
            logger.info("Memory embedding backfill queued=%s retry_seconds=%d usage=%s", len(targets),
                        max(0, self.next_backfill - monotonic()), usage.summary())
        return usage
