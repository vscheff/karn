from asyncio import CancelledError
from dataclasses import replace
from io import StringIO
from json import dumps, loads
from logging import getLogger
from os import environ
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from openai.types.completion_usage import PromptTokensDetails

from src import logging_setup, usage_report
from src.LLM.agent import Agent
from src.LLM.client import OpenAIClient
from src.LLM.memory_tools import MemoryInvocation
from src.LLM.native_tools import NativeInvocation, NativeSettings
from src.LLM.session import AgentSession, LUNA_MODEL
from src.LLM.usage import normalize
from src.memory_embeddings import EmbeddingSettings, EmbeddingUsage, MemoryEmbeddings
from src.memory_maintenance import MemoryMaintenance, MemoryMaintenanceSettings
from tests.test_ai_cog import PromptTestCase
from tests.test_engagement import decision
from tests.test_llm_agent import completion, response, sdk_mock, typing
from tests.test_llm_configuration import CONFIGURATION_TOOL, configure
from tests.test_memory_embeddings import embedding_response
from tests.test_memory_maintenance import memory, mock_store, model_reply
from tests.test_native_tools import code_call, search_call
from tests.test_scheduled_monitoring import report
from tests.test_scheduled_tasks import ScheduledFixture
from tests.test_stylize import REWRITE, STYLIZE_TOOL, stylize


with patch.dict(environ, CHATGPT_TOKEN="mock-karn-key"):
    from src import utils


PRICES = usage_report.load_prices(usage_report.ROOT / "setup/usage_prices.json")
WHEN = "2026-12-22T00:00:00Z"
SECRET = "the-private-fixture"


def events(logs):
    return [loads(record.getMessage().removeprefix("Inference ")) for record in logs.records
            if record.name == "discord.karn.usage"]


def lines(logs):
    return [f"{WHEN} INFO {record.name} {record.getMessage()}" for record in logs.records]


def sample(**values):
    return dict({"v": 1, "event": uuid4().hex, "time": WHEN, "parent": uuid4().hex, "api": "responses",
                 "mode": "engaged", "index": 1, "purpose": "initial", "model": LUNA_MODEL, "resolved": LUNA_MODEL,
                 "tier": "default", "usage_present": True, "coverage": "reported", "status": "completed",
                 "seconds": 1, "input": 100, "ordinary": 60, "cached": 10, "writes": 30, "writes_30m": 20,
                 "writes_12h": 10, "output": 20, "reasoning": 8}, **values)


def line(event):
    return f"{WHEN} INFO discord.karn.usage Inference {dumps(event)}"


class LoggingTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "nested" / "karn.log"
        self.enterContext(patch.dict(environ, KARN_LOG_PATH=str(self.path), KARN_LOG_ENABLED="true",
                                     KARN_LOG_MAX_BYTES="220", KARN_LOG_BACKUPS="2"))
        self.console = self.enterContext(patch("sys.stderr", new=StringIO()))
        for name in ("discord", "discord.karn"):
            logger = getLogger(name)
            self.enterContext(patch.object(logger, "handlers", []))
            self.addCleanup(logger.setLevel, logger.level)
            self.addCleanup(self.close_handlers, logger)
        self.logger = getLogger("discord.karn")

    @staticmethod
    def close_handlers(logger):
        for handler in logger.handlers:
            handler.close()

    def test_reconfiguration_unicode_rotation_restart_and_disable(self):
        for _ in range(2):
            logging_setup.configure_logging()
        self.logger.info("測試 🌟")
        self.assertEqual(self.console.getvalue().count("測試 🌟"), 1)
        log = self.path.read_text(encoding="utf-8")
        self.assertEqual(log.count("測試 🌟"), 1)
        self.assertRegex(log, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ INFO discord.karn ")
        self.assertEqual(len(self.logger.handlers), 1)
        for i in range(18):
            self.logger.info("event %d %s", i, "x" * 90)
        logging_setup.configure_logging()
        self.logger.info("restart %s", "y" * 120)
        self.assertEqual(sorted(f.name for f in self.path.parent.iterdir()), ["karn.log", "karn.log.1", "karn.log.2"])
        self.assertIn("event 17", Path(str(self.path) + ".1").read_text())
        environ["KARN_LOG_ENABLED"] = "false"
        logging_setup.configure_logging()
        self.logger.info("console only")
        self.assertIn("console only", self.console.getvalue())
        self.assertNotIn("console only", self.path.read_text())

    def test_failures_warn_once_and_console_survives(self):
        with patch.dict(environ, KARN_LOG_PATH=str(self.path.parent.parent)):
            logging_setup.configure_logging()
        self.assertIn("Cannot enable", self.console.getvalue())
        logging_setup.configure_logging()
        handler, = self.logger.handlers
        with patch.object(handler, "shouldRollover", side_effect=OSError(SECRET)) as write:
            self.logger.info("first message")
            self.logger.info("second message")
        write.assert_called_once()
        output = self.console.getvalue()
        self.assertEqual(output.count("file logging stopped"), 1)
        self.assertNotIn(SECRET, output)
        self.assertIn("second message", output)

    def test_cli_has_separate_destination_and_tracebacks(self):
        logging_setup.configure_logging(maintenance=True)
        try:
            raise RuntimeError("synthetic")
        except RuntimeError:
            self.logger.exception("failed")
        self.assertFalse(self.path.exists())
        self.assertIn("Traceback", self.path.with_name("karn.maintenance.log").read_text())


class GenerationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = sdk_mock()
        self.agent = Agent(OpenAIClient(self.sdk))
        self.ctx = SimpleNamespace(typing=typing, send=AsyncMock())
        self.build = AsyncMock(return_value=([{"role": "user", "content": SECRET}], 40))
        self.session = AgentSession(1, 2, 3, 4, LUNA_MODEL, tools=(CONFIGURATION_TOOL, STYLIZE_TOOL))

    async def test_adaptation_stylization_and_aggregates(self):
        first = response(configure("change", "medium", "medium"), response_id="first")
        first.usage.input_tokens_details.cache_write_tokens = 10
        first.usage.input_tokens_details.cache_write_tokens_details = dict(ttl_30m_tokens=8, ttl_12h_tokens=2)
        first.model, first.service_tier = LUNA_MODEL, "default"
        self.sdk.responses.create.side_effect = [first, response(stylize()), response(text=REWRITE)]
        with self.assertLogs("discord.karn", "INFO") as logs:
            await self.agent.run(self.session, self.ctx, self.build)
        rows = events(logs)
        self.assertEqual([e["purpose"] for e in rows], ["initial", "continuation", "stylization"])
        self.assertEqual([e["index"] for e in rows], [1, 2, 3])
        self.assertEqual([e["continued"] for e in rows], [False, True, False])
        self.assertEqual((rows[1]["effort"], rows[1]["verbosity"]), ("medium", "medium"))
        self.assertEqual({e["parent"] for e in rows}, {self.session.invocation_id})
        self.assertEqual(len({e["event"] for e in rows}), self.session.request_count)
        self.assertEqual((rows[0]["ordinary"], rows[0]["writes_12h"], rows[0]["tier"]), (5, 2, "default"))
        self.assertIsNone(rows[1]["ordinary"])
        self.assertEqual(vars(self.session.usage), dict(input=60, output=30, cached=15, reasoning=9))
        self.assertEqual(self.session.usage_coverage["writes"], 10)
        self.assertEqual(self.session.usage_coverage["partial"], 2)
        self.assertNotIn(SECRET, dumps(rows))
        self.assertNotIn(REWRITE, dumps(rows))
        self.assertEqual(self.session.reply, REWRITE)
        requests = [c.kwargs for c in self.sdk.responses.create.await_args_list]
        self.assertEqual(requests[1]["previous_response_id"], "first")
        self.assertFalse({"previous_response_id", "tools"} & requests[2].keys())
        self.assertEqual(usage_report.analyze(lines(logs), {})["quality"]["request_count_mismatches"], 0)

    async def test_chat_usage_and_request(self):
        chat = AgentSession(1, None, 3, 4, LUNA_MODEL, chat_completion=True)
        answer = completion(SECRET)
        answer.usage.prompt_tokens_details = dict(cached_tokens=2, cache_write_tokens=7)
        answer.usage.completion_tokens_details = dict(reasoning_tokens=3)
        self.sdk.chat.completions.create.return_value = answer
        with self.assertLogs("discord.karn.usage", "INFO") as logs:
            await self.agent.run(chat, self.ctx, self.build)
        row, = events(logs)
        self.assertEqual((row["api"], row["ordinary"], row["output"], row["reasoning"]), ("chat_completions", 6, 4, 3))
        self.assertIsNone(row["writes_30m"])
        self.assertNotIn(SECRET, dumps(row))
        self.assertEqual(chat.usage.output, 4)
        self.sdk.chat.completions.create.assert_awaited_once()
        self.assertEqual(self.sdk.chat.completions.create.call_args.kwargs["messages"][-1]["content"], SECRET)

    async def test_failure_timeout_cancellation_and_incomplete(self):
        request = OpenAIClient(self.sdk).request
        create = self.sdk.responses.create
        for error, expected in [(RuntimeError(SECRET), "failed"), (TimeoutError(SECRET), "timeout"),
                                (CancelledError(SECRET), "cancelled")]:
            create.side_effect = error
            with self.assertLogs("discord.karn.usage", "INFO") as logs, self.assertRaises(type(error)):
                await request(self.session, [], 100, None)
            row, = events(logs)
            self.assertEqual((row["status"], row["coverage"], row["input"]), (expected, "missing", None))
            self.assertNotIn(SECRET, dumps(row))
        create.side_effect = [response(status="incomplete", incomplete_reason="max_output_tokens")]
        with self.assertLogs("discord.karn.usage", "INFO") as logs:
            await request(self.session, [], 100, None)
        row, = events(logs)
        self.assertEqual((row["status"], row["input"], create.await_count), ("incomplete", 20, 4))
        self.assertEqual(self.session.usage_coverage["missing"], 3)

    async def test_native_failure_after_usage_does_not_retry(self):
        native = NativeInvocation(NativeSettings(), self.ctx.send)
        self.session.native = native
        result = response(search_call(), search_call(search_id="second"), code_call())
        result.tool_usage = {"web_search": {"num_requests": 1}, "image_gen": {"input_tokens": 40,
                             "output_tokens": 30, "output_tokens_details": {"image_tokens": 30, "text_tokens": 0}}}
        self.sdk.responses.create.return_value = result
        with self.assertLogs("discord.karn", "INFO") as logs, patch.object(native, "process_output", side_effect=ValueError(SECRET)):
            await self.agent.run(self.session, self.ctx, self.build)
        row, = events(logs)
        self.assertEqual((self.session.status, self.session.usage.input, row["searches"]), ("error", 20, 1))
        self.assertEqual(row["image_pixels_out"], 30)
        self.assertTrue(row["container_observed"])
        amounts, unknown = usage_report.price(row, PRICES)
        self.assertEqual(amounts["web"], .01)
        self.assertTrue({"container", "image_input"} <= unknown)
        self.sdk.responses.create.assert_awaited_once()
        self.ctx.send.assert_not_awaited()

    async def test_telemetry_sink_failure_preserves_operation(self):
        self.sdk.responses.create.return_value = response(text="answer")
        with patch("src.LLM.usage.logger.info", side_effect=OSError()):
            await self.agent.run(self.session, self.ctx, self.build)
        self.assertEqual((self.session.reply, self.session.usage.input), ("answer", 20))
        self.sdk.responses.create.assert_awaited_once()

    async def test_maintenance_and_embeddings(self):
        answer = model_reply()
        answer.usage = response().usage
        self.sdk.responses.create.return_value = answer
        selected = mock_store([memory(1, SECRET), memory(2, "another")])
        maintenance = MemoryMaintenance(selected, OpenAIClient(self.sdk), MemoryMaintenanceSettings(), EmbeddingSettings())
        with self.assertLogs("discord.karn", "INFO") as logs:
            run = await maintenance.run(owner_id=11, memory_ids=(1, 2))
            self.sdk.embeddings = SimpleNamespace(create=AsyncMock(return_value=embedding_response([(0, [3, 4])])))
            embed = MemoryEmbeddings(None, self.sdk, EmbeddingSettings(dimensions=2))
            usage = EmbeddingUsage(parent=run.run_id, mode="maintenance")
            await embed.generate([SECRET], usage, purpose="sync")
        review, sync = events(logs)
        self.assertEqual((review["parent"], sync["parent"]), (run.run_id, run.run_id))
        self.assertEqual((review["purpose"], run.usage.input, run.counts["requests"]), ("maintenance", 20, 1))
        self.assertEqual((sync["input"], sync["inputs"], usage.input_tokens), (7, 1, 7))
        self.assertNotIn(SECRET, dumps(events(logs)))
        result = usage_report.analyze(lines(logs), PRICES)
        self.assertEqual(result["all"]["attempts"], 2)
        self.assertEqual(result["parent_outcomes"], {"maintenance_run": 1})
        self.assertEqual(result["quality"]["request_count_mismatches"], 0)

    async def test_nested_embedding_retrieval_search_and_cache_hits(self):
        self.session.memory = MemoryInvocation(None)
        self.sdk.embeddings = SimpleNamespace(create=AsyncMock(return_value=embedding_response([(0, [3, 4])])))
        embed = MemoryEmbeddings(None, self.sdk, EmbeddingSettings(dimensions=2))
        self.sdk.responses.create.return_value = response(text="answer")

        async def build():
            usage = self.session.memory.embedding_usage
            await embed.query_vectors([SECRET], usage, monotonic() + 5, cache_failures=False, purpose="retrieval")
            self.session.memory.automatic = {"embedding_requests": 1}
            await embed.query_vectors([SECRET], usage, monotonic() + 5)
            await embed.query_vectors(["different"], usage, monotonic() + 5)
            return await self.build()

        with self.assertLogs("discord.karn", "INFO") as logs:
            await self.agent.run(self.session, self.ctx, build)
        rows = events(logs)
        self.assertEqual([e["purpose"] for e in rows], ["retrieval", "search", "initial"])
        self.assertEqual({e["parent"] for e in rows}, {self.session.invocation_id})
        summary = usage_report.analyze(lines(logs), PRICES)
        self.assertEqual(summary["by"]["api"]["embeddings"]["known_totals"]["input"], 14)
        self.assertEqual(summary["generation"]["known_totals"]["input"], 20)
        self.assertEqual(summary["all"]["requests_per_parent"]["p50"], 1)


class ScheduledUsageTests(ScheduledFixture):
    async def test_scheduled_delivery_and_monitor_join(self):
        task = replace(self.task, id=2, claim_token=uuid4().bytes, notification_criteria=SECRET)
        self.sdk.responses.create.side_effect = [response(text="result"), response(report("silent", SECRET))]
        with self.assertLogs("discord.karn", "INFO") as logs:
            await self.runner.execute(self.task)
            await self.runner.execute(task)
        sent, silent = events(logs)
        self.assertEqual((sent["mode"], silent["mode"], silent["parent"]), ("scheduled", "monitoring", task.claim_token.hex()))
        self.assertNotIn(SECRET, dumps(silent))
        self.channel.send.assert_awaited_once()
        result = usage_report.analyze(lines(logs), PRICES)
        self.assertEqual(result["parent_outcomes"], {"monitor_silent": 1, "delivered": 1})


class SpecializedTests(PromptTestCase):
    async def test_speech_correlation_resets_after_failure(self):
        self.sdk.responses.create.return_value = response(text=SECRET)
        self.author.voice = SimpleNamespace(channel=self.channel)
        self.bot.voice_clients = [SimpleNamespace(channel=self.channel)]
        with self.assertLogs("discord.karn", "INFO") as logs, \
                patch.object(utils.OPENAI_CLIENT.audio.speech, "create", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                await self.prompt()
            with self.assertRaises(TimeoutError):
                await utils.text_to_speech(SECRET, None)
        answer, voice, standalone = events(logs)
        self.assertEqual(voice["parent"], answer["parent"])
        self.assertIsNone(standalone["parent"])
        self.ctx.send.assert_awaited_once()

    async def test_engaged_and_discretionary_silence(self):
        self.sdk.responses.create.side_effect = [response(text="reply"), response(decision("remain_silent")),
                                                 response(decision("remain_silent"))]
        with self.assertLogs("discord.karn", "INFO") as logs:
            await self.prompt()
            await self.cog.make_llm_request(self.ctx, prompted=False, engagement=self.cog.engagements[31])
            await self.cog.make_llm_request(self.ctx, prompted=False)
        self.assertEqual([event["mode"] for event in events(logs)], ["prompted", "engaged", "discretionary"])
        self.assertEqual(usage_report.analyze(lines(logs), {})["parent_outcomes"], {"delivered": 1, "remain_silent": 2})
        self.ctx.send.assert_awaited_once()

    async def test_direct_images_record_only_image_usage(self):
        usage = {"input_tokens": 8, "output_tokens": 30, "input_tokens_details": {"text_tokens": 8, "image_tokens": 0}}
        self.sdk.images = SimpleNamespace(generate=AsyncMock(return_value=SimpleNamespace(usage=usage, data=[])))
        with self.assertLogs("discord.karn.usage", "INFO") as logs:
            await self.cog.generate.callback(self.cog, self.ctx, query=SECRET)
        image, = events(logs)
        self.assertEqual((image["api"], image["mode"], image["purpose"]), ("images", "direct", "image"))
        self.assertEqual((image["coverage"], image["status"], image["image_text_in"]), ("reported", "completed", 8))
        self.assertNotIn(SECRET, dumps(image))
        report = usage_report.analyze(lines(logs), PRICES)
        self.assertEqual(report["generation"]["attempts"], 0)
        self.assertEqual(report["by"]["api"]["images"]["known_totals"]["image_output"], 30)
        self.assertEqual(report["all"]["estimated_by_component"], {"image_output": 30 * 30 / 1e6})
        self.assertEqual(report["all"]["unpriced_components"], {"image_input": 1})

    async def test_images_and_tts_without_media_or_network(self):
        self.sdk.images = SimpleNamespace(generate=AsyncMock(side_effect=TimeoutError(SECRET)))
        with self.assertLogs("discord.karn.usage", "INFO") as logs, \
                patch.object(utils.OPENAI_CLIENT.audio.speech, "create", side_effect=TimeoutError(SECRET)) as speak:
            await self.cog.generate.callback(self.cog, self.ctx, query=f"-c 3 {SECRET}")
            with self.assertRaises(TimeoutError):
                await utils.text_to_speech(SECRET, None)
        self.sdk.images.generate.assert_awaited_once()
        speak.assert_called_once()
        image, speech = events(logs)
        self.assertEqual((image["images_requested"], image["status"], speech["characters"]), (3, "timeout", len(SECRET)))
        self.assertTrue(image["model"])
        self.assertNotIn(SECRET, dumps(events(logs)))
        self.assertEqual(usage_report.analyze(lines(logs), PRICES)["all"]["unpriced_attempts"], 2)


class AccountingTests(TestCase):
    def test_sdk_defaults_are_not_provider_observations(self):
        details = PromptTokensDetails(cached_tokens=0)
        usage = dict(prompt_tokens=5, completion_tokens=2, prompt_tokens_details=details,
                     completion_tokens_details={"reasoning_tokens": 0})
        fields, state = normalize(usage, "chat_completions", LUNA_MODEL)
        self.assertEqual((state, fields["cached"], fields["writes"], fields["ttl_detail"]),
                         ("partial", 0, None, "not_applicable"))
        usage.update(total_tokens=9, prompt_tokens_details=PromptTokensDetails(cached_tokens=0, cache_write_tokens=0))
        fields, state = normalize(usage, "chat_completions", LUNA_MODEL)
        self.assertEqual(state, "invalid")
        self.assertFalse(usage_report.price(sample(**fields), PRICES)[0])

    def test_missing_partial_invalid_and_future_usage(self):
        for usage, expected in [(None, "missing"), ({}, "partial"), ("broken", "invalid"),
                                ({"input_tokens": True}, "invalid"), ({"output_tokens": -1}, "invalid")]:
            values, state = normalize(usage, "responses", LUNA_MODEL)
            self.assertEqual(state, expected)
            self.assertIsNone(values["ordinary"])
        usage = {"input_tokens": 30, "input_tokens_details": {"cached_tokens": 4}, "output_tokens": 10,
                 "output_tokens_details": {"reasoning_tokens": 3}, "future_field": SECRET}
        values, state = normalize(usage, "responses", LUNA_MODEL)
        self.assertEqual((state, values["ordinary"], values["writes"]), ("partial", None, None))
        details = usage["input_tokens_details"]
        details["cache_write_tokens"] = 27
        values, state = normalize(usage, "responses", LUNA_MODEL)
        self.assertEqual((state, values["ordinary"], values["output"]), ("invalid", None, 10))
        details.update(cache_write_tokens=2, cache_write_tokens_details={"ttl_30m_tokens": 2, "ttl_12h_tokens": 1})
        values, state = normalize(usage, "responses", LUNA_MODEL)
        self.assertEqual((state, values["cached"], values["writes_30m"]), ("invalid", 4, None))
        self.assertIn("write_split", usage_report.price(sample(**values), PRICES)[1])
        details.pop("cache_write_tokens_details")
        self.assertIsNone(normalize(usage, "responses", "future-model")[0]["ordinary"])
        usage["output_tokens_details"]["reasoning_tokens"] = 11
        values, state = normalize(usage, "responses", LUNA_MODEL)
        self.assertEqual((state, values["output"], values["reasoning"]), ("invalid", 10, None))
        self.assertNotIn(SECRET, dumps(values))

    def test_thresholds_split_writes_reasoning_and_specialized_units(self):
        event = sample(input=272000, ordinary=271960)
        more = sample(input=272001, ordinary=271961, parent=event["parent"], index=2, purpose="continuation")
        report = usage_report.analyze([line(event), line(more)], PRICES)
        self.assertAlmostEqual(report["all"]["estimated_subtotal"],
                               ((271960 + 271961 * 2) * .10 + (10 * .01 + 20 * .125 + 10 * .25) * 3
                                + 20 * .50 * 2.5) / 1e6)
        self.assertEqual(report["all"]["unpriced_attempts"], 0)
        event.update(writes_30m=None, writes_12h=None, api="chat_completions")
        self.assertEqual(usage_report.price(event, PRICES)[0]["writes_30m"], 30 * .125 / 1e6)
        event.update(tier=None)
        self.assertFalse(usage_report.price(event, PRICES)[0])
        event = sample(image_model="gpt-image-2.5-flare", image_input=30, image_text_in=20, image_pixels_in=10,
                       image_cached=5, image_text_cached=4, image_pixels_cached=1, image_output=30,
                       image_action=True, search_action=True, searches=0)
        amounts, unknown = usage_report.price(event, PRICES)
        self.assertFalse(unknown)
        self.assertEqual(amounts["image_pixels"], 9 * 8 / 1e6)
        self.assertEqual(amounts["image_text_cached"], 4 * 1.25 / 1e6)
        self.assertEqual(amounts["image_output"], 30 * 30 / 1e6)
        self.assertNotIn("web", amounts)
        self.assertEqual(usage_report.price(sample(api="tts", characters=10, model="tts-1"), PRICES)[0],
                         {"speech": 15 * 10 / 1e6})

    def test_joins_deduplication_silence_and_weighting(self):
        initial = sample()
        parent = initial["parent"]
        followup = sample(parent=parent, purpose="continuation", index=2, input=900, cached=500, ordinary=370, seconds=3)
        history = f"{WHEN} INFO discord.karn.agent Agent {uuid4().hex} origin=conversation status=completed requests=4"
        aggregate = (f"{WHEN} INFO discord.karn.agent Agent {parent} origin=conversation user=123456789 status=completed "
                     "detail=remain_silent requests=2 input_tokens=1000 tools=[] memory={'embeddings': {'requests': 10}}")
        disposition = f"Agent {parent} mode=engaged decision=remain_silent delivered=False error=None"
        report = usage_report.analyze([line(initial), aggregate, history, line(followup), disposition, line(initial),
                                       aggregate, history], PRICES)
        self.assertEqual(report["quality"]["duplicate_events"], 1)
        self.assertEqual(report["quality"]["summary_only_requests"], 4)
        self.assertEqual(report["quality"]["request_count_mismatches"], 0)
        self.assertEqual(report["parent_outcomes"], {"remain_silent": 1})
        self.assertEqual(report["by"]["outcome"]["remain_silent"]["estimated_subtotal"], report["all"]["estimated_subtotal"])
        self.assertEqual(report["all"]["attempts"], 2)
        self.assertEqual(report["all"]["cache"]["cached"]["fraction"], .51)
        self.assertEqual(report["all"]["cache"]["writes"]["fraction"], .06)
        self.assertEqual(report["all"]["requests_per_parent"]["p50"], 2)
        self.assertEqual(report["all"]["provider_seconds"], dict(n=2, p50=2, p95=3))
        self.assertEqual(report["by"]["mode_purpose"]["engaged/initial"]["attempts"], 1)
        for value in (parent, initial["event"], "123456789"):
            self.assertNotIn(value, dumps(report))
        self.assertIsNone(usage_report.analyze([history], PRICES)["all"]["estimated_subtotal"])

    def test_malformed_empty_unknown_and_half_open_interval(self):
        self.assertFalse(usage_report.analyze([], {})["all"]["attempts"])
        end = "2026-12-23T00:00:00Z"
        rows = [line(sample(mode=SECRET)), line(sample(event=[])), line(sample(ordinary=2)), line(sample())[:-8],
                line(sample(time=end)), line(sample(model=SECRET, resolved=SECRET, provider_id=SECRET)),
                line(sample(time="2026-12-21T23:59:59Z"))]
        report = usage_report.analyze(rows, PRICES, usage_report.timestamp(WHEN), usage_report.timestamp(end))
        self.assertEqual(report["quality"]["malformed_events"], 4)
        self.assertEqual(report["quality"]["parents_without_summary"], 1)
        self.assertEqual(report["parent_outcomes"], {"unknown": 1})
        self.assertEqual(report["all"]["unpriced_attempts"], 1)
        self.assertIsNone(report["all"]["estimated_subtotal"])
        self.assertNotIn(SECRET, dumps(report))

    def test_cli_reads_stdin_and_files_without_writes(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "karn.log.1"
            before = line(sample()) + "\n"
            path.write_text(before, encoding="utf-8")
            with patch("sys.argv", ["usage_report", str(path), "-"]), patch("sys.stdin", StringIO(before)), \
                    patch("sys.stdout", new=StringIO()) as output:
                usage_report.main()
            self.assertEqual(loads(output.getvalue())["quality"]["duplicate_events"], 1)
            self.assertEqual(path.read_text(encoding="utf-8"), before)
