import asyncio
from base64 import b64encode
from contextlib import asynccontextmanager
from io import BytesIO
from json import loads
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from discord import HTTPException
from httpx2 import Request, Response as HTTPResponse
from openai import APITimeoutError, NotFoundError
from openai.types.responses import Response, ResponseCodeInterpreterToolCall, ResponseFunctionToolCall, \
                                    ResponseFunctionWebSearch, ResponseOutputMessage
from openai.types.responses.response_output_item import ImageGenerationCall
from PIL import Image

from src.LLM.client import OpenAIClient
from src.LLM.native_tools import MAX_INPUT_FILE_BYTES, NativeInvocation, NativeSettings
from src.LLM.response_text import render_response_text
from src.LLM.session import AgentLimits, AgentSession
from src.LLM.tools import TOOLS
from tests.test_ai_cog import PromptTestCase

with patch.dict("os.environ", {"CHATGPT_TOKEN": "mock-karn-key"}):
    from src import utils


def response(*items, response_id="resp_native", status="completed", usage=None):
    return Response.model_construct(id=response_id, output=list(items), status=status, usage=None, tool_usage=usage)


def message(*parts):
    return ResponseOutputMessage.model_validate({"id": "msg_native", "type": "message", "role": "assistant",
                                                "status": "completed", "content": list(parts)})


def text(value, *annotations):
    return {"type": "output_text", "text": value, "annotations": list(annotations)}


def citation(url, end):
    return {"type": "url_citation", "url": url, "title": "Source", "start_index": 0, "end_index": end}


def file_citation(container, file_id, filename):
    return {"type": "container_file_citation", "container_id": container, "file_id": file_id,
            "filename": filename, "start_index": 0, "end_index": 0}


def search_call(*results, search_id="ws_native"):
    return ResponseFunctionWebSearch.model_validate({"id": search_id, "type": "web_search_call", "status": "completed",
                                                     "action": {"type": "search", "query": "private search query"},
                                                     "results": list(results)})


def photo(url, source="https://example.test/source", thumbnail=None):
    return {"type": "image_result", "image_url": url, "source_website_url": source,
            "thumbnail_url": thumbnail, "caption": "Search result"}


def code_call(container="cntr_native", call_id="ci_native"):
    return ResponseCodeInterpreterToolCall(id=call_id, type="code_interpreter_call", status="completed",
                                           container_id=container, code="# private Python source", outputs=None)


def custom(name, args, call_id):
    return ResponseFunctionToolCall(type="function_call", name=name, arguments=args, call_id=call_id, status="completed")


def png(color="navy"):
    with BytesIO() as data:
        Image.new("RGB", (2, 2), color).save(data, format="PNG")
        return data.getvalue()


def generated(data, image_id="ig_native", status="completed"):
    encoded = b64encode(data).decode() if isinstance(data, bytes) else data
    return ImageGenerationCall(id=image_id, type="image_generation_call", status=status, result=encoded)


def attachment(name, data, *, url=None, size=None, content_type="text/csv"):
    return SimpleNamespace(filename=name, size=len(data) if size is None else size,
                           url=url or f"https://cdn.discordapp.com/attachments/1/2/{name}",
                           content_type=content_type, read=AsyncMock(return_value=data))


def mock_files(sdk, payloads, *, metadata=None, headers_by_file=None):
    @asynccontextmanager
    async def stream(file_id, **kwargs):
        async def chunks(chunk_size):
            yield payloads[file_id]

        yield SimpleNamespace(headers=(headers_by_file or {}).get(file_id, {}), iter_bytes=chunks)

    def get_metadata(file_id, *, container_id, timeout):
        return SimpleNamespace(container_id=container_id, id=file_id, source="assistant", bytes=len(payloads[file_id]))

    stream_response = SimpleNamespace(retrieve=Mock(side_effect=stream))
    sdk.files = SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(id="file-upload")), delete=AsyncMock())
    sdk.containers = SimpleNamespace(files=SimpleNamespace(retrieve=AsyncMock(side_effect=metadata or get_metadata),
                                                           content=SimpleNamespace(with_streaming_response=stream_response)),
                                     delete=AsyncMock())
    return stream_response.retrieve


class ResponseTextTests(unittest.TestCase):
    def test_id_only_ap_citations_leave_credit_without_consuming_a_number(self):
        article = "16aac6eb07ca531a96da00db1421c91e"
        short = f"https://apnews.com/article/{article}"
        other = f"https://example.test/article/{article}"
        output = (message(text("First.", citation(short, 6), citation(short, 6)),
                          text("Second.", citation(other, 7))),)
        numbers = {}
        reply, cited = render_response_text(output, {}, {}, numbers)
        self.assertTrue(cited)
        self.assertEqual(reply, f"First. (AP News)\n\nSecond. [1](<{other}>)")
        self.assertEqual(numbers, {other: 1})

    def test_short_ap_annotation_does_not_duplicate_an_explicit_source(self):
        article = "16aac6eb07ca531a96da00db1421c91e"
        short = f"https://www.apnews.com/article/{article}/?utm_source=chatgpt.com"
        for source in (f"https://apnews.com/article/cuba-us-attack-strikes-military-{article}",
                       "https://example.test/syndicated-story"):
            with self.subTest(source=source):
                reply = f"Update. [AP]({source})"
                output = (message(text(reply, citation(short, 7))),)
                self.assertEqual(render_response_text(output, {}, {}, {}), (reply, True))

    def test_refusal_and_fallback_strip_truncated_raw_markers(self):
        refusal = "I couldn't verify the claim."
        raw_text = refusal + "\ue200cite\ue202turn323345news12"
        self.assertEqual(render_response_text((), {}, {}, {}, fallback=raw_text), (refusal, False))
        output = (message({"type": "refusal", "refusal": raw_text}),)
        self.assertEqual(render_response_text(output, {}, {}, {}), (refusal, False))


class NativePromptTests(PromptTestCase):
    def requests(self):
        return [request.kwargs for request in self.sdk.responses.create.await_args_list]

    async def test_hosted_and_custom_definitions_use_luna_and_conservative_defaults(self):
        self.sdk.responses.create.return_value = response(message(text("Hello.")))
        await self.prompt()

        request, = self.requests()
        hosted = {tool["type"]: tool for tool in request["tools"] if tool["type"] != "function"}
        functions = {tool["name"] for tool in request["tools"] if tool["type"] == "function"}
        self.assertTrue({"card", "readme", "remind", "configure_response", "show_search_images"} <= functions)
        self.assertTrue({"image", "generate", "weather"}.isdisjoint(functions))
        self.assertEqual(request["model"], "gpt-6-luna")
        self.assertEqual(request["max_tool_calls"], 16)
        self.assertEqual(len(request["safety_identifier"]), 64)
        self.assertEqual(request["include"], ["web_search_call.results"])
        self.assertEqual(hosted["web_search"]["user_location"], {"type": "approximate"})
        self.assertEqual(hosted["web_search"]["search_content_types"], ["text", "image"])
        self.assertEqual(hosted["web_search"]["image_settings"], {"max_results": 3, "caption": True})
        self.assertEqual(hosted["image_generation"], {"type": "image_generation", "model": "gpt-image-2.5-flare",
                                                      "quality": "medium", "output_format": "png", "action": "auto"})
        self.assertEqual(hosted["code_interpreter"]["container"], {"type": "auto", "memory_limit": "1g", "file_ids": []})
        self.assertIn("The triggering Discord message ID is 41.", request["instructions"])
        self.ctx.send.assert_awaited_once_with("Hello.")

    async def test_image_search_requires_web_search_and_other_toggles_apply_independently(self):
        self.cog.native_settings = NativeSettings(web_search=False, code_interpreter=False)
        self.sdk.responses.create.return_value = response(message(text("Answer.")))
        await self.prompt()

        request, = self.requests()
        self.assertEqual({tool["type"] for tool in request["tools"]}, {"function", "image_generation"})
        self.assertNotIn("include", request)
        self.assertNotIn("Use web search", request["instructions"])
        self.assertNotIn("apnews.com", request["instructions"])
        self.assertNotIn("show_search_images", {tool.get("name") for tool in request["tools"]})

    async def test_disabled_or_unsupported_native_tools_are_not_advertised(self):
        send = AsyncMock()
        client = OpenAIClient(self.sdk)
        self.sdk.responses.create.return_value = response(message(text("Answer.")))
        for model, limit in (("gpt-6-luna", 0), ("other-model", 10)):
            with self.subTest(model=model):
                native = NativeInvocation(NativeSettings(max_calls=limit), send)
                session = AgentSession(1, 2, 3, 4, model, tools=TOOLS, native=native)
                await client.request(session, [], 100, None)
                request = self.sdk.responses.create.await_args.kwargs
                self.assertEqual({tool["type"] for tool in request["tools"]}, {"function"})
                self.assertNotIn("max_tool_calls", request)
                self.assertNotIn("include", request)
                self.assertNotIn("safety_identifier", request)

    async def test_search_guidance_tracks_the_hosted_budget_and_keeps_citation_instructions(self):
        self.cog.native_settings = NativeSettings(max_calls=1)
        reply = "The plank is sound. Check the fasteners before loading it."
        self.sdk.responses.create.side_effect = [
            response(search_call(), custom("readme", "{}", "readme"), response_id="resp_search"),
            response(message(text(reply, citation("https://example.test/source", len(reply))))),
        ]

        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.prompt()

        initial, continued = self.requests()
        self.assertIn("web_search", {tool["type"] for tool in initial["tools"]})
        self.assertIn("Answer directly when established knowledge", initial["instructions"])
        self.assertNotIn("tool_choice", initial)
        self.assertEqual(continued["previous_response_id"], "resp_search")
        self.assertEqual({tool["type"] for tool in continued["tools"]}, {"function"})
        self.assertNotIn("Use web search", continued["instructions"])
        self.assertIn("structured citations", continued["instructions"])
        for request in (initial, continued):
            self.assertIn("apnews.com/article/<32 hex digits>", request["instructions"])
            self.assertIn("reputable syndicated copy", request["instructions"])
            self.assertIn("Never guess or reconstruct a slug", request["instructions"])
        self.assertIn("The hosted tool allowance is exhausted", continued["instructions"])
        self.assertIn("web_search:completed", logs.output[0])
        self.assertIn("https://example.test/source", self.ctx.send.await_args.args[0])

    async def test_url_citations_survive_multiple_text_items_and_discord_splits(self):
        first = "**First researched claim needs its source.**"
        second = "A second claim ([page](https://example.test/b))."
        url = "https://example.test/a"
        self.sdk.responses.create.return_value = response(search_call(), message(
            text(first + " \ue200cite\ue202w1\ue201", citation(url, len(first)), citation(url, len(first))),
            text(second, citation("https://example.test/b", len(second)))))

        with patch.object(utils, "MAX_MSG_LEN", 55):
            await self.prompt()

        chunks = [sent.args[0] for sent in self.ctx.send.await_args_list]
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 55 for chunk in chunks))
        self.assertTrue(all(sent.kwargs == {"suppress_embeds": True} for sent in self.ctx.send.await_args_list))
        combined = ''.join(chunks)
        self.assertIn(first, combined)
        self.assertEqual(combined.count(f"[1](<{url}>)"), 1)
        self.assertEqual(combined.count("[2](<https://example.test/b>)"), 1)
        self.assertNotIn("\ue200", combined)
        for expected in (f"[1](<{url}>)", "[2](<https://example.test/b>)"):
            self.assertTrue(any(expected in chunk for chunk in chunks))

    async def test_explicit_ap_links_are_unlinked_only_after_search(self):
        short = "https://apnews.com/article/16aac6eb07ca531a96da00db1421c91e"
        reply = f"[AP News](<{short}>) reported this."
        self.sdk.responses.create.side_effect = [
            response(message(text(reply))),
            response(search_call(), message(text(reply))),
        ]
        await self.prompt()
        await self.prompt()
        self.assertEqual([sent.args[0] for sent in self.ctx.send.await_args_list], [reply, "AP News reported this."])

    async def test_research_images_are_not_posted_without_delivery_request(self):
        self.sdk.responses.create.return_value = response(search_call(photo("https://example.test/photo.png")),
                                                        message(text("The landmark opened in 1937.")))
        await self.prompt()
        self.ctx.send.assert_awaited_once_with("The landmark opened in 1937.")

    async def test_image_selection_sends_valid_distinct_embeds_within_invocation_limit(self):
        self.cog.native_settings = NativeSettings(max_search_images=2, max_calls=1)
        first_url = "https://example.test/photo.png"
        second_url = "https://example.test/thumb.png"
        search = search_call(photo("http://127.0.0.1/hidden.png"), photo(first_url), photo(first_url),
                             photo("file:///local.png", thumbnail=second_url), photo("https://example.test/extra.png"))
        self.sdk.responses.create.side_effect = [response(search, custom("show_search_images", '{"count":3}', "show")), response()]
        await self.prompt()

        first, second = self.requests()
        self.assertEqual(first["max_tool_calls"], 1)
        self.assertNotIn("max_tool_calls", second)
        self.assertTrue(all(tool["type"] == "function" for tool in second["tools"]))
        self.assertEqual(loads(second["input"][0]["output"])["data"], {"image_count": 2, "source_links": 0})
        embeds = [sent.kwargs["embed"] for sent in self.ctx.send.await_args_list]
        self.assertEqual([embed.image.url for embed in embeds], [first_url, second_url])
        self.assertTrue(all(embed.url == "https://example.test/source" for embed in embeds))

    async def test_rejected_embed_falls_back_to_source_links(self):
        self.sdk.responses.create.side_effect = [response(search_call(photo("https://example.test/photo.png")),
                                                          custom("show_search_images", '{"count":1}', "show")), response()]
        rejected = HTTPException(SimpleNamespace(status=403, reason="Forbidden"), "Embed Links denied")
        self.ctx.send.side_effect = [rejected, None]
        await self.prompt()

        sent = self.ctx.send.await_args_list[1]
        self.assertIn("Image preview unavailable", sent.args[0])
        self.assertIn("[Source](<https://example.test/source>)", sent.args[0])
        self.assertEqual(sent.kwargs, {"suppress_embeds": True})
        result = loads(self.requests()[1]["input"][0]["output"])
        self.assertEqual(result["data"], {"image_count": 0, "source_links": 1})

    async def test_image_only_response_delivers_one_real_attachment_and_skips_extra_images(self):
        content = png()
        self.sdk.responses.create.return_value = response(generated(content), generated(content, image_id="ig_extra"))

        async def send(*, file):
            self.assertEqual(file.filename, "karn-image-1.png")
            self.assertEqual(file.fp.read(), content)

        self.ctx.send.side_effect = send
        await self.prompt()
        self.ctx.send.assert_awaited_once()

    async def test_failed_and_oversized_image_calls_are_reported_without_false_delivery(self):
        self.ctx.filesize_limit = 20
        for item in (generated("broken-b64!"), generated(png()), generated(None, status="failed")):
            with self.subTest(status=item.status):
                self.sdk.responses.create.return_value = response(item)
                self.ctx.send.reset_mock()
                await self.prompt()
                self.ctx.send.assert_awaited_once_with("I couldn't confirm delivery of all images.")

    async def test_repeated_image_output_on_continuation_is_posted_once(self):
        image = generated(png())
        self.sdk.responses.create.side_effect = [response(image, custom("readme", "{}", "docs")), response(image)]
        await self.prompt()

        self.ctx.send.assert_awaited_once()
        self.assertIn("file", self.ctx.send.await_args.kwargs)

    async def test_earlier_generated_image_and_citations_survive_adaptation_and_request_failure(self):
        lookup_url = "https://example.test/fact"
        first = response(generated(png()), search_call(), message(text("Useful verified fact.", citation(lookup_url, 21))),
                         custom("configure_response", '{"reasoning_effort":"medium","verbosity":null,"reason":"technical investigation"}',
                                "config"), response_id="resp_1",
                         usage={"web_search": {"num_requests": 1}, "image_gen": {"output_tokens": 123}})
        timeout = APITimeoutError(Request("POST", "https://api.openai.test/v1/responses"))
        self.sdk.responses.create.side_effect = [first, timeout]
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.prompt()

        left, right = self.requests()
        self.assertEqual((left["max_tool_calls"], right["max_tool_calls"]), (16, 14))
        self.assertEqual(right["reasoning"], {"effort": "medium"})
        self.assertEqual(right["previous_response_id"], "resp_1")
        self.assertNotIn("image_generation", {tool["type"] for tool in right["tools"]})
        self.assertEqual([item["call_id"] for item in right["input"]], ["config"])
        attachment_post, partial_reply = self.ctx.send.await_args_list
        self.assertIn("file", attachment_post.kwargs)
        self.assertIn(f"[1](<{lookup_url}>)", partial_reply.args[0])
        self.assertIn("OpenAI may still be processing", partial_reply.args[0])
        self.assertIn("'image_gen_output_tokens': 123", logs.output[0])
        self.assertNotIn("private search query", logs.output[0])

    async def test_native_budget_leaves_custom_calls_and_preserves_partial_image_on_request_limit(self):
        self.cog.native_settings = NativeSettings(max_calls=1)
        self.cog.agent_limits = AgentLimits(max_requests=1)
        self.sdk.responses.create.return_value = response(generated(png()), custom("readme", "{}", "docs"))
        await self.prompt()

        self.sdk.responses.create.assert_awaited_once()
        attachment_post, notice = self.ctx.send.await_args_list
        self.assertIn("file", attachment_post.kwargs)
        self.assertIn("model request limit", notice.args[0])
        self.assertIn("already posted", notice.args[0])

    async def test_code_interpreter_uses_approved_current_files_and_reuses_its_container(self):
        selected = attachment("current.csv", b"a,b\n1,2\n")
        image = attachment("photo.png", png(), content_type="image/png")
        rejected = attachment("private.csv", b"x", url="https://example.test/attachments/1/2/private.csv")
        oversized = attachment("large.csv", b"x", size=MAX_INPUT_FILE_BYTES + 1)
        historical = attachment("older.csv", b"historical")
        earlier = self.message(self.author, "Old attachment", message_id=40)
        earlier.attachments = [historical]
        self.history_messages.append(earlier)
        self.ctx.message.attachments = [selected, image, rejected, oversized]
        read_content = mock_files(self.sdk, {"cfile_csv": b"v,n\n", "cfile_pdf": b"%PDF-1.7\n"})
        csv = file_citation("cntr_native", "cfile_csv", "../summary.csv")
        pdf = file_citation("cntr_native", "cfile_pdf", "report.pdf")
        self.sdk.responses.create.side_effect = [
            response(message(text("[CSV](sandbox:/mnt/data/summary.csv)", csv)), code_call(), custom("readme", "{}", "docs"),
                     response_id="resp_1"),
            response(code_call(call_id="ci_second"), message(text("[PDF](sandbox:/mnt/data/report.pdf)", pdf),
                                                            text("[CSV](sandbox:/mnt/data/summary.csv)", csv)))]

        contents = {}

        async def send(*args, **kwargs):
            if file := kwargs.get("file"):
                contents[file.filename] = file.fp.read()
                self.sdk.files.delete.assert_not_awaited()

        self.ctx.send.side_effect = send
        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.prompt()

        first, second = self.requests()
        self.assertEqual(next(tool["container"] for tool in first["tools"] if tool["type"] == "code_interpreter"),
                         {"type": "auto", "memory_limit": "1g", "file_ids": ["file-upload"]})
        self.assertEqual(next(tool["container"] for tool in second["tools"] if tool["type"] == "code_interpreter"), "cntr_native")
        self.assertEqual((first["max_tool_calls"], second["max_tool_calls"]), (16, 15))
        self.assertEqual(self.sdk.files.create.await_args.kwargs["file"], ("current.csv", b"a,b\n1,2\n"))
        self.assertEqual(self.sdk.files.create.await_args.kwargs["expires_after"]["seconds"], 3600)
        for excluded in (historical, image, rejected, oversized):
            excluded.read.assert_not_awaited()
        self.assertIn(image.url, [item.get("image_url") for item in first["input"][-1]["content"]])
        self.assertEqual(contents, {"summary.csv": b"v,n\n", "report.pdf": b"%PDF-1.7\n"})
        self.assertEqual(read_content.call_count, 2)
        self.assertNotIn("sandbox:", self.ctx.send.await_args.args[0])
        self.assertIn("attached file `report.pdf`", self.ctx.send.await_args.args[0])
        self.sdk.containers.delete.assert_awaited_once_with("cntr_native", timeout=5)
        self.sdk.files.delete.assert_awaited_once_with("file-upload", timeout=5)
        self.assertNotIn("private Python source", logs.output[0])

    async def test_artifact_metadata_and_total_byte_limits_prevent_unauthorized_downloads(self):
        self.cog.native_settings = NativeSettings(max_artifacts=2, artifact_bytes=6)
        self.ctx.filesize_limit = 5
        read_content = mock_files(self.sdk, {"cfile_one": b"1234", "cfile_two": b"678", "cfile_last": b"0"})
        parts = [text(f"[File](sandbox:/mnt/data/{name}.csv)", file_citation(container, f"cfile_{name}", f"{name}.csv"))
                 for name, container in (("other", "cntr_unowned"), ("one", "cntr_native"),
                                         ("two", "cntr_native"), ("last", "cntr_native"))]
        self.sdk.responses.create.return_value = response(code_call(), message(*parts))
        await self.prompt()

        self.assertEqual([request.args[0] for request in self.sdk.containers.files.retrieve.await_args_list],
                         ["cfile_one", "cfile_two"])
        self.assertEqual(read_content.call_count, 1)
        attachment_post, reply = self.ctx.send.await_args_list
        self.assertEqual(attachment_post.kwargs["file"].filename, "one.csv")
        self.assertIn("attached file `one.csv`", reply.args[0])
        self.assertEqual(reply.args[0].count("file unavailable"), 3)
        self.assertNotIn("sandbox:", reply.args[0])
        self.assertIn("couldn't confirm delivery", reply.args[0])

    async def test_expired_container_artifact_does_not_leave_an_unusable_link(self):
        expired = HTTPResponse(404, request=Request("GET", "https://api.openai.test/v1/containers/expired"))

        def missing(*args, **kwargs):
            raise NotFoundError("Expired internal file", response=expired, body=None)

        read_content = mock_files(self.sdk, {}, metadata=missing)
        self.sdk.responses.create.return_value = response(code_call(), message(text(
            "[Download](sandbox:/mnt/data/chart.png)", file_citation("cntr_native", "cfile_gone", "chart.png"))))
        await self.prompt()

        read_content.assert_not_called()
        reply = self.ctx.send.await_args.args[0]
        self.assertIn("file unavailable", reply)
        self.assertNotIn("sandbox:", reply)
        self.assertNotIn("attached file", reply)

    async def test_streamed_artifact_cannot_exceed_aggregate_limit_even_if_metadata_is_smaller(self):
        self.cog.native_settings = NativeSettings(artifact_bytes=4)

        def metadata(file_id, *, container_id, timeout):
            return SimpleNamespace(container_id=container_id, id=file_id, source="assistant", bytes=3)

        read_content = mock_files(self.sdk, {"cfile_large": b"12345", "cfile_small": b"abc"}, metadata=metadata)
        self.sdk.responses.create.return_value = response(code_call(), message(
            text("[Large](sandbox:/mnt/data/large.txt)", file_citation("cntr_native", "cfile_large", "large.txt")),
            text("[Small](sandbox:/mnt/data/small.txt)", file_citation("cntr_native", "cfile_small", "small.txt"))))
        await self.prompt()

        self.assertEqual(read_content.call_count, 1)
        self.ctx.send.assert_awaited_once()
        self.assertEqual(self.ctx.send.await_args.args[0].count("file unavailable"), 2)
        self.assertNotIn("file", self.ctx.send.await_args.kwargs)

    async def test_artifacts_with_unknown_sizes_use_streamed_bytes_for_delivery_and_limits(self):
        workbook = b"test workbook"
        self.cog.native_settings = NativeSettings(artifact_bytes=len(workbook) + 1)

        def metadata(file_id, *, container_id, timeout):
            return SimpleNamespace(container_id=container_id, id=file_id, source="assistant", bytes=None)

        read_content = mock_files(self.sdk, {"cfile_workbook": workbook, "cfile_large": b"12"}, metadata=metadata)
        parts = [text(f"[File](sandbox:/mnt/data/{name}.xlsx)", file_citation("cntr_native", f"cfile_{name}", f"{name}.xlsx"))
                 for name in ("workbook", "large", "after_limit")]
        self.sdk.responses.create.return_value = response(code_call(), message(*parts))
        sent_files = {}

        async def send(*args, **kwargs):
            if file := kwargs.get("file"):
                sent_files[file.filename] = file.fp.read()

        self.ctx.send.side_effect = send
        await self.prompt()

        self.assertEqual(sent_files, {"workbook.xlsx": workbook})
        self.assertEqual([request.args[0] for request in read_content.call_args_list], ["cfile_workbook", "cfile_large"])
        reply = self.ctx.send.await_args.args[0]
        self.assertIn("attached file `workbook.xlsx`", reply)
        self.assertEqual(reply.count("file unavailable"), 2)

    async def test_invalid_artifacts_log_the_failed_check_without_posting_files(self):
        metadata_overrides = {
            "metadata_id_mismatch": {"id": "cfile_wrong"},
            "metadata_source_mismatch": {"source": "user"},
            "invalid_metadata_size": {"bytes": -1},
            "invalid_content_length": {},
            "empty_content": {},
            "content_size_mismatch": {"bytes": 10},
        }
        self.cog.native_settings = NativeSettings(max_artifacts=len(metadata_overrides))

        def metadata(file_id, *, container_id, timeout):
            fields = {"container_id": container_id, "id": file_id, "source": "assistant", "bytes": None}
            fields.update(metadata_overrides[file_id.removeprefix("cfile_")])
            return SimpleNamespace(**fields)

        payloads = {"cfile_empty_content": b"", "cfile_content_size_mismatch": b"short"}
        headers = {"cfile_invalid_content_length": {"content-length": "private malformed header"}}
        read_content = mock_files(self.sdk, payloads, metadata=metadata, headers_by_file=headers)
        parts = [text(f"[File](sandbox:/mnt/data/{name}.xlsx)", file_citation("cntr_native", f"cfile_{name}", f"{name}.xlsx"))
                 for name in metadata_overrides]
        self.sdk.responses.create.return_value = response(code_call(), message(*parts))

        with self.assertLogs("discord.karn.agent", level="INFO") as logs:
            await self.prompt()

        self.assertEqual([request.args[0] for request in read_content.call_args_list], [*headers, *payloads])
        self.ctx.send.assert_awaited_once()
        self.assertNotIn("file", self.ctx.send.await_args.kwargs)
        self.assertEqual(self.ctx.send.await_args.args[0].count("file unavailable"), len(metadata_overrides))
        for reason in metadata_overrides:
            self.assertIn(f"'artifact_{reason}': 1", logs.output[0])
        self.assertNotIn("private malformed header", logs.output[0])

    async def test_failed_discord_attachment_is_not_retried_or_reported_as_delivered(self):
        read_content = mock_files(self.sdk, {"cfile_data": b"a,b"})
        artifact = file_citation("cntr_native", "cfile_data", "data.csv")
        self.sdk.responses.create.side_effect = [response(code_call(), message(text("[Data](sandbox:/mnt/data/data.csv)", artifact)),
                                                          custom("readme", "{}", "docs")),
                                                 response(message(text("![Data](sandbox:/mnt/data/data.csv)", artifact)))]

        async def send(*args, **kwargs):
            if "file" in kwargs:
                raise RuntimeError("Discord delivery is uncertain")

        self.ctx.send.side_effect = send
        await self.prompt()

        self.assertEqual(read_content.call_count, 1)
        attachment_post, reply = self.ctx.send.await_args_list
        self.assertIn("file", attachment_post.kwargs)
        self.assertIn("file unavailable", reply.args[0])
        self.assertNotIn("attached file", reply.args[0])
        self.assertNotIn("sandbox:", reply.args[0])

    async def test_unsolicited_invocation_does_not_upload_triggering_attachment(self):
        document = attachment("ignored.csv", b"private")
        self.ctx.message.attachments = [document]
        mock_files(self.sdk, {})
        self.sdk.responses.create.return_value = response(message(text("Answer.")))
        await self.cog.make_llm_request(self.ctx, prompted=False)

        document.read.assert_not_awaited()
        self.sdk.files.create.assert_not_awaited()

    async def test_uncertain_provider_continuation_leaves_resources_to_expire(self):
        self.ctx.message.attachments = [attachment("current.csv", b"a,b")]
        mock_files(self.sdk, {})
        timeout = APITimeoutError(Request("POST", "https://api.openai.test/v1/responses"))
        self.sdk.responses.create.side_effect = [response(code_call(), custom("readme", "{}", "docs")), timeout]
        await self.prompt()

        self.assertEqual(self.sdk.responses.create.await_count, 2)
        self.sdk.containers.delete.assert_not_awaited()
        self.sdk.files.delete.assert_not_awaited()
        self.assertIn("OpenAI may still be processing", self.ctx.send.await_args.args[0])

    async def test_concurrent_requests_keep_native_artifacts_and_containers_separate(self):
        other_author = SimpleNamespace(id=22, bot=False, display_name="Other")
        left = self.ctx
        right = self.context_for(self.message(other_author, "$prompt Generate an image", message_id=42))
        mock_files(self.sdk, {})
        both_started = asyncio.Event()
        expected = {"41": png("red"), "42": png("blue")}
        seen = set()

        async def respond(**kwargs):
            trigger = loads(kwargs["input"][-1]["content"][0]["text"])
            message_id = trigger["message_id"]
            container = next(tool["container"] for tool in kwargs["tools"] if tool["type"] == "code_interpreter")
            self.assertEqual(container["type"], "auto")
            seen.add(message_id)
            if len(seen) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2)
            return response(code_call(container=f"cntr_{message_id}"), generated(expected[message_id]),
                            response_id=f"resp_{message_id}")

        self.sdk.responses.create.side_effect = respond
        for ctx in (left, right):
            async def capture(*, file, invoking_ctx=ctx):
                self.assertEqual(file.fp.read(), expected[str(invoking_ctx.message.id)])

            ctx.send.side_effect = capture

        await asyncio.gather(self.cog.make_llm_request(left), self.cog.make_llm_request(right))

        for ctx in (left, right):
            ctx.send.assert_awaited_once()
        self.assertCountEqual([entry.args[0] for entry in self.sdk.containers.delete.await_args_list], ["cntr_41", "cntr_42"])


class NativeConfigTests(unittest.TestCase):
    def test_env_controls_native_cost_and_delivery_limits(self):
        with patch.dict("os.environ", {"AGENT_WEB_SEARCH": "false", "AGENT_MAX_NATIVE_TOOL_CALLS": "4",
                                       "AGENT_MAX_ARTIFACT_MIB": "2", "AGENT_CODE_INTERPRETER_MEMORY": "4g"}):
            settings = NativeSettings.from_env()
        self.assertFalse(settings.search_images)
        self.assertEqual((settings.max_calls, settings.artifact_bytes, settings.container_memory), (4, 2 * 1024 ** 2, "4g"))
        for options in ({"max_calls": -1}, {"image_model": "obsolete"}, {"container_memory": "2g"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                NativeSettings(**options)
