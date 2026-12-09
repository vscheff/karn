import os
from json import dumps, loads
from unittest import TestCase
from unittest.mock import patch

from src.LLM.context import ENCODING, get_token_len
from src.LLM.memory_context import MAX_HISTORY_QUERIES, MAX_QUERY_INPUT_TOKENS, MAX_TOKENS_PER_QUERY, \
                                   AutoMemorySettings, memory_context_item, retrieval_queries, select_context
from src.memory import MemoryRecord
from src.memory_embeddings import rank_context_queries


def message(message_id, author_id, text, *, trigger=False):
    record = {"message_id": str(message_id), "author_id": str(author_id), "speaker": "Sam", "message": text,
              "triggering_request": trigger}
    return {"role": "user", "content": [{"type": "input_text", "text": dumps(record)}]}


def memory(memory_id, content):
    return MemoryRecord(memory_id, "user", 11, "public", 0, content, None, 31, 41, False, None, None, None, 1)


class MemoryContextTests(TestCase):
    def test_config_has_independent_defaults_and_bounds(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(AutoMemorySettings.from_env(), AutoMemorySettings(True, 10, 2000, 2, False))
        with patch.dict(os.environ, {"MEMORY_AUTO_RETRIEVAL_ENABLED": "false", "MEMORY_EMBEDDINGS_ENABLED": "true",
                                     "MEMORY_AUTO_RETRIEVAL_MAX_MEMORIES": "4", "MEMORY_AUTO_RETRIEVAL_MAX_TOKENS": "500",
                                     "MEMORY_AUTO_RETRIEVAL_TIMEOUT": "0.5", "MEMORY_AUTO_RETRIEVAL_DIAGNOSTICS": "true"},
                        clear=True):
            self.assertEqual(AutoMemorySettings.from_env(), AutoMemorySettings(False, 4, 500, 0.5, True))
        for options in ({"max_memories": 0}, {"max_tokens": 4001}, {"timeout": float("inf")}, {"timeout": 0}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                AutoMemorySettings(**options)

    def test_queries_use_distinct_recent_author_messages_and_the_independent_trigger(self):
        items = [message(num, 11, f"Earlier topic {num}") for num in range(1, 8)]
        items += [message(8, 22, "Unrelated person's fact"), message(9, 11, " "),
                  message(10, 11, "  EARLIER   topic 7"), message(11, 11, "A question"),
                  message(12, 11, "A question", trigger=True)]
        primary, history = retrieval_queries(items, 11, 12)
        self.assertEqual(primary, "A question")
        self.assertEqual(history, ["EARLIER topic 7", "Earlier topic 6", "Earlier topic 5", "Earlier topic 4", "Earlier topic 3"])
        self.assertEqual(len(history), MAX_HISTORY_QUERIES)
        self.assertEqual(retrieval_queries(items, 22, 12), (None, []))
        self.assertEqual(retrieval_queries([message(1, 11, " ", trigger=True)], 11, 1), (None, []))

    def test_query_token_budgets_cover_trigger_and_history_together(self):
        items = [message(num, 11, str(num) + " apple" * 500) for num in range(1, 9)]
        items.append(message(9, 11, "Trigger" + " pear" * 500, trigger=True))
        primary, history = retrieval_queries(items, 11, 9)
        lengths = [len(ENCODING.encode(query, disallowed_special=())) for query in [primary, *history]]
        self.assertEqual(lengths[0], MAX_TOKENS_PER_QUERY)
        self.assertTrue(all(length <= MAX_TOKENS_PER_QUERY for length in lengths))
        self.assertEqual(sum(lengths), MAX_QUERY_INPUT_TOKENS)
        self.assertTrue(history[0].startswith("8 "))
        self.assertTrue(history[-1].startswith("5 "))

    def test_context_order_and_limits_deduplicate_by_id_and_keep_whole_entries(self):
        rows = [memory(num, f"Memory {num}") for num in range(1, 6)]
        first, second, third, fourth, fifth = rows
        item, selected, tokens = select_context([first, second], [[first, third, second, fifth], [fourth]], 4, 2000)
        self.assertEqual([(source, row.id) for source, row in selected],
                         [("primary", 1), ("history", 4), ("primary", 2), ("history", 3)])
        block = loads(item["content"][0]["text"])
        self.assertEqual(block["type"], "retrieved_memories")
        self.assertEqual([entry["memory_id"] for entry in block["memories"]], ["1", "4", "2", "3"])
        self.assertEqual(tokens, get_token_len(item))

        short_item = memory_context_item([block["memories"][0]])
        exact_budget = get_token_len(short_item)
        oversized = memory(6, "🧪" * 800)
        self.assertEqual(select_context([oversized, first], [], 10, exact_budget), (short_item, [("primary", first)], exact_budget))
        self.assertEqual(select_context([first], [], 10, exact_budget - 1), (None, [], 0))

    def test_context_ranking_rejects_weak_semantic_and_incidental_keyword_matches(self):
        records = [memory(num, f"Memory {num}") for num in range(1, 6)]
        rows = [(b"same", counts, row) for row, counts in zip(records, ((0, 0), (1, 0), (0, 0), (0, 1), (2, 0)))]
        vectors = {1: (b"same", (0.34, 0)), 2: (b"same", (-1, 0)), 3: (b"same", (1, 0))}
        ranks, eligible = rank_context_queries(rows, vectors, [(1, 0), None], [["dns", "server", "overview"], ["Cedar"]])
        self.assertEqual(eligible, 3)
        self.assertEqual([[row.id for row in rank] for rank in ranks], [[5, 3], [4]])
