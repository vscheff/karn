import asyncio
import os
from json import loads
from struct import pack
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from httpx2 import AsyncClient, MockTransport, Request, Response
from openai import AsyncOpenAI, RateLimitError

from src.memory_embeddings import BACKFILL_BATCH_SIZE, BACKFILL_LIMIT, BACKFILL_MAX_REQUESTS, EmbeddingSettings, \
                                  EmbeddingUsage, MemoryEmbeddings, hybrid_rank, pack_vector, unpack_vector


def embedding_response(indexed_vectors, model="text-embedding-3-small", tokens=7):
    return SimpleNamespace(model=model, usage=SimpleNamespace(prompt_tokens=tokens),
                           data=[SimpleNamespace(index=index, embedding=vector) for index, vector in indexed_vectors])


class MemoryVectorTests(TestCase):
    def test_configuration_defaults_and_independent_overrides(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(EmbeddingSettings.from_env(), EmbeddingSettings(True, "text-embedding-3-small", 1536))
        with patch.dict(os.environ, {"MEMORY_EMBEDDINGS_ENABLED": "false", "MEMORY_EMBEDDING_MODEL": "text-embedding-3-large",
                                     "MEMORY_EMBEDDING_DIMENSIONS": "3072", "AGENT_REASONING_EFFORT": "high"}, clear=True):
            self.assertEqual(EmbeddingSettings.from_env(), EmbeddingSettings(False, "text-embedding-3-large", 3072))
        for dimensions in (0, -1, 16384, True):
            with self.subTest(dimensions=dimensions), self.assertRaises(ValueError):
                EmbeddingSettings(dimensions=dimensions)

    def test_float32_round_trip_and_validation(self):
        blob = pack_vector([3, 4], 2)
        self.assertEqual(blob, pack("<2f", 0.6, 0.8))
        self.assertEqual(len(pack_vector([1] * 1536, 1536)), 6144)
        decoded = unpack_vector(blob, 2)
        self.assertAlmostEqual(decoded[0], 0.6)
        self.assertAlmostEqual(decoded[1], 0.8)
        for value in ([], [0, 0], [1], [True, 0], [float("inf"), 1], [float("nan"), 1], ["1", 2], [10 ** 500, 1]):
            with self.subTest(value=value):
                self.assertIsNone(pack_vector(value, 2))
        for value in (None, b"short", pack("<2f", 0, 0), pack("<2f", float("nan"), 1)):
            with self.subTest(value=value):
                self.assertIsNone(unpack_vector(value, 2))

    def test_hybrid_ranking_fuses_ranks_and_keeps_stable_relevant_matches(self):
        # Input order stands in for the store's descending timestamp and ID order.
        rows = [(b"same", hits, SimpleNamespace(id=row_id))
                for row_id, hits in ((8, 0), (7, 0), (6, 0), (5, 0), (4, 0), (3, 1), (2, 3), (1, 0))]
        vectors = {8: (b"same", (1,)), 7: (b"old", (1, 0)), 6: (b"same", (0.1, 0.994987437)), 5: (b"same", (1, 0)),
                   4: (b"same", (1, 0)), 3: (b"same", (0.8, 0.6)), 1: (b"same", (-1, 0))}
        ranked, eligible = hybrid_rank(rows, vectors, (1, 0))
        self.assertEqual(eligible, 5)
        self.assertEqual([row.id for row in ranked], [3, 2, 5, 4])


class EmbeddingProviderTests(IsolatedAsyncioTestCase):
    async def test_openai_sdk_sends_only_text_and_associates_batch_by_index(self):
        requests = []

        def provider(request):
            self.assertEqual(request.url.path, "/v1/embeddings")
            body = loads(request.content)
            requests.append(body)
            data = [{"index": index, "embedding": vector, "object": "embedding"}
                    for index, vector in reversed(list(enumerate(([3, 4], [8, 6])[:len(body["input"])])))]
            return Response(200, json={"model": body["model"], "data": data, "object": "list",
                                       "usage": {"prompt_tokens": 3, "total_tokens": 3}})

        async with AsyncOpenAI(api_key="mock-karn-key", base_url="https://example.test/v1", max_retries=0,
                               http_client=AsyncClient(transport=MockTransport(provider))) as sdk:
            usage = EmbeddingUsage()
            embed = MemoryEmbeddings(None, sdk, EmbeddingSettings(dimensions=2))
            single = await embed.generate(["one"], usage)
            batch = await embed.generate(["one", "two"], usage)

        self.assertEqual(requests, [{"model": "text-embedding-3-small", "input": inputs, "dimensions": 2,
                                     "encoding_format": "float"} for inputs in (["one"], ["one", "two"])])
        self.assertEqual(single, {0: pack_vector([3, 4], 2)})
        self.assertEqual(batch, {0: pack_vector([3, 4], 2), 1: pack_vector([8, 6], 2)})
        self.assertEqual((usage.requests, usage.inputs, usage.input_tokens, usage.valid_vectors, usage.failures), (2, 3, 6, 3, 0))

    async def test_partial_and_malformed_batches_never_use_position_to_associate_vectors(self):
        provider = AsyncMock(side_effect=[
            embedding_response([(2, [0, 1]), (1, [1])]),
            embedding_response([(0, [1, 0]), (0, [0, 1])]),
            embedding_response([(3, [0, 1])]),
            embedding_response([(0, [1, 0])], model="incompatible"),
            SimpleNamespace(data=None),
        ])
        embed = MemoryEmbeddings(None, SimpleNamespace(embeddings=SimpleNamespace(create=provider)), EmbeddingSettings(dimensions=2))
        usage = EmbeddingUsage()
        self.assertEqual(await embed.generate(["a", "b", "c"], usage), {2: pack_vector([0, 1], 2)})
        for _ in range(4):
            self.assertEqual(await embed.generate(["a", "b", "c"], usage), {})
        self.assertEqual((usage.requests, usage.failures, usage.valid_vectors), (5, 5, 1))

    async def test_provider_timeout_rate_limit_and_disabled_mode(self):
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def stall(**kwargs):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        sdk = SimpleNamespace(embeddings=SimpleNamespace(create=AsyncMock(side_effect=stall)))
        embed = MemoryEmbeddings(None, sdk, EmbeddingSettings(dimensions=2))
        usage = EmbeddingUsage()
        self.assertEqual(await embed.generate(["private text"], usage, seconds=0.04), {})
        self.assertTrue(entered.is_set())
        self.assertTrue(cancelled.is_set())
        request = Request("POST", "https://example.test/v1/embeddings")
        sdk.embeddings.create.side_effect = RateLimitError("private text", response=Response(429, request=request), body=None)
        self.assertEqual(await embed.generate(["private text"], usage), {})
        disabled = MemoryEmbeddings(None, sdk, EmbeddingSettings(enabled=False, dimensions=2))
        self.assertEqual(await disabled.generate(["private text"], usage), {})
        self.assertEqual((usage.requests, usage.failures, sdk.embeddings.create.await_count), (2, 2, 2))
        self.assertNotIn("private text", str(usage.summary()))

    async def test_backfill_bounds_batch_sizes_request_count_and_pass_time(self):
        def backlog(model, dimensions, after, limit, *, audit=False):
            return [] if audit else [{"id": row_id, "content": str(row_id), "fingerprint": b"digest"}
                                     for row_id in range(after + 1, after + limit + 1)]

        def provide(**request):
            return embedding_response((index, [1, 0]) for index, _ in enumerate(request["input"]))

        def persist(model, dimensions, entries):
            return len(entries)

        store = SimpleNamespace(has_embeddings=True, embedding_backlog=AsyncMock(side_effect=backlog),
                                save_embeddings=AsyncMock(side_effect=persist))
        provider = AsyncMock(side_effect=provide)
        sdk = SimpleNamespace(embeddings=SimpleNamespace(create=provider))
        embed = MemoryEmbeddings(store, sdk, EmbeddingSettings(dimensions=2))
        usage = await embed.backfill(limit=BACKFILL_LIMIT * 10)
        self.assertLessEqual(usage.requests, BACKFILL_MAX_REQUESTS)
        self.assertLessEqual(sum(call.args[3] for call in store.embedding_backlog.await_args_list), BACKFILL_LIMIT)
        self.assertEqual(usage.stored, usage.inputs)
        self.assertTrue(all(len(call.kwargs["input"]) <= BACKFILL_BATCH_SIZE for call in provider.await_args_list))

        cancelled = asyncio.Event()

        async def stall(**request):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        provider.reset_mock(side_effect=True)
        provider.side_effect = stall
        store.save_embeddings.reset_mock()
        usage = await embed.backfill(seconds=0.08)
        self.assertTrue(cancelled.is_set())
        self.assertEqual((usage.requests, usage.index_failures, usage.stored), (1, 1, 0))
        store.save_embeddings.assert_not_awaited()
