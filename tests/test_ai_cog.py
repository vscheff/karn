import asyncio
from datetime import datetime, timedelta, timezone
from io import BytesIO
from json import dumps, loads
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from mysql.connector.errors import DataError
from openai import APIError
from PIL import Image

from src.LLM.client import OpenAIClient
from src.LLM.context import FILE_COMPLETION_TEMP, FILE_GENESIS, GENESIS_MESSAGE
from src.LLM.session import AgentLimits
from tests.test_llm_agent import call, completion, response, sdk_mock, typing

# Importing the cogs also initializes the existing voice client.
with patch.dict("os.environ", {"CHATGPT_TOKEN": "mock-karn-key"}):
    from src.Cogs.AI import AI, MAX_CHANNEL_CONTEXT_CHARS
    from src.Cogs.Query import Query
    from src.Cogs.Reminder import Reminders
    from src.utils import get_json_from_socket


class PromptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sdk = sdk_mock()
        self.author = SimpleNamespace(id=11, bot=False, display_name="Sam")
        self.bot_user = SimpleNamespace(id=12, bot=True, display_name="Karn")
        self.bot = SimpleNamespace(user=self.bot_user, tree=Mock(), get_cog=Mock(), voice_clients=[])
        self.conn = Mock()
        self.conn.cursor.return_value.fetchall.return_value = [("Channel-specific instructions",)]
        with patch("src.Cogs.AI.OpenAIClient", return_value=OpenAIClient(self.sdk)):
            self.cog = AI(self.bot, self.conn)

        self.ctx = SimpleNamespace(bot=self.bot, author=self.author, guild=SimpleNamespace(id=21),
                                   channel=SimpleNamespace(id=31, history=self.history), typing=typing, send=AsyncMock(),
                                   interaction=None, message=self.message(self.author, "$prompt Hello"))
        self.history_messages = [self.ctx.message]

    @staticmethod
    def message(author, content, image_url=None):
        attachments = [SimpleNamespace(content_type="image/png", url=image_url)] if image_url else []
        return SimpleNamespace(id=41, author=author, clean_content=content, content=content,
                               created_at=datetime(2026, 12, 1, tzinfo=timezone.utc), attachments=attachments)

    async def history(self, *, after, oldest_first):
        for message in self.history_messages:
            yield message

    async def prompt(self, **options):
        await AI.prompt.callback(self.cog, self.ctx, **options)

    async def test_responses_prompt_keeps_default_and_channel_context_and_images(self):
        self.history_messages += [self.message(self.bot_user, "A card", "https://example.test/karn.png")]
        self.sdk.responses.create.return_value = response(text="Hello, Sam!")

        await self.prompt()

        self.ctx.send.assert_awaited_once_with("Hello, Sam!")
        messages = self.sdk.responses.create.call_args.kwargs["input"]
        self.assertEqual(messages[0], GENESIS_MESSAGE)
        self.assertEqual(messages[1], {"role": "developer", "content": "Channel-specific instructions"})
        self.assertEqual([msg["role"] for msg in messages[2:]], ["assistant", "user", "user"])
        self.assertEqual(messages[2]["content"][0]["type"], "output_text")
        self.assertEqual(messages[3]["content"][1], {"type": "input_image", "image_url": "https://example.test/karn.png"})
        self.assertTrue(messages[4]["content"][0]["text"].endswith("speaker: Sam\nmessage: Hello"))
        self.conn.cursor.return_value.close.assert_called_once()

    async def test_set_context_saves_only_the_channel_instruction_before_confirming(self):
        instruction = 'Always end your responses with "The spark endures."'
        cursor = self.conn.cursor.return_value

        async def confirm(*args):
            self.conn.commit.assert_called_once()
            cursor.close.assert_called_once()

        self.ctx.send.side_effect = confirm
        await AI.set_context.callback(self.cog, self.ctx, message=instruction)

        delete, insert = cursor.execute.call_args_list
        self.assertEqual(delete.args, ("DELETE FROM Genesis WHERE channel_id = %s", [31]))
        self.assertEqual(insert.args, ("INSERT INTO Genesis (channel_id, content) VALUES (%s, %s)", [31, instruction]))
        self.ctx.send.assert_awaited_once()

    async def test_context_commands_reject_oversized_instructions_before_writing(self):
        text = "x" * (MAX_CHANNEL_CONTEXT_CHARS + 1)
        for command in (AI.set_context, AI.add_context):
            with self.subTest(command=command.name):
                await command.callback(self.cog, self.ctx, message=text)
                self.conn.cursor.assert_not_called()
                self.ctx.send.assert_awaited_once_with("Input genesis message is too long. Context was not set.")
                self.ctx.send.reset_mock()

    async def test_set_context_rolls_back_delete_when_database_rejects_insert(self):
        cursor = self.conn.cursor.return_value
        cursor.execute.side_effect = [None, DataError("Data too long for column 'content'", errno=1406, sqlstate="22001")]

        await AI.set_context.callback(self.cog, self.ctx, message="Replacement instruction")

        self.assertEqual(cursor.execute.call_count, 2)
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()
        cursor.close.assert_called_once()
        self.ctx.send.assert_awaited_once_with("Input genesis message is too long. Context was not set.")

    async def test_set_context_reset_only_deletes_channel_instructions(self):
        await AI.set_context.callback(self.cog, self.ctx, message="-c")

        self.conn.cursor.return_value.execute.assert_called_once_with("DELETE FROM Genesis WHERE channel_id = %s", [31])
        self.conn.commit.assert_called_once()
        self.ctx.send.assert_awaited_once_with("System context message has been reset to default settings")

    async def test_add_context_saves_a_full_length_instruction_without_deleting_rows(self):
        instruction = "🔥" * MAX_CHANNEL_CONTEXT_CHARS
        await AI.add_context.callback(self.cog, self.ctx, message=instruction)

        self.conn.cursor.return_value.execute.assert_called_once_with(
            "INSERT INTO Genesis (channel_id, content) VALUES (%s, %s)", [31, instruction])
        self.conn.commit.assert_called_once()
        self.ctx.send.assert_awaited_once()

    async def test_slash_prompt_with_c_uses_text_only_chat_completions(self):
        self.ctx.interaction = object()
        self.sdk.chat.completions.create.return_value = completion("Chat reply")

        await self.prompt(inp_prompt="-c Nice to meet you")

        self.ctx.send.assert_awaited_once_with("Chat reply")
        request = self.sdk.chat.completions.create.call_args.kwargs
        self.assertEqual(request["messages"][-1], {"role": "user", "content": f"{self.author}:: -c Nice to meet you"})
        self.assertEqual(request["messages"][-2]["content"][0]["type"], "text")
        self.assertEqual((request["reasoning_effort"], request["verbosity"]), ("low", "low"))
        self.assertNotIn("tools", request)
        self.sdk.responses.create.assert_not_awaited()

    async def test_file_prompt_preserves_chat_completion_settings(self):
        self.ctx.message.content = "$prompt -f dracula"
        self.sdk.chat.completions.create.return_value = completion("A new line")
        file_context = [FILE_GENESIS, {"role": "assistant", "content": "An example"}]
        with patch("src.Cogs.AI.build_context_from_file", return_value=(file_context, 50)) as build:
            await self.prompt()

        build.assert_called_once_with(21, "dracula")
        self.ctx.send.assert_awaited_once_with("A new line")
        request = self.sdk.chat.completions.create.call_args.kwargs
        self.assertEqual(request["messages"], file_context)
        self.assertEqual(request["reasoning_effort"], "none")
        self.assertEqual(request["temperature"], FILE_COMPLETION_TEMP)
        self.assertNotIn("tools", request)
        self.conn.cursor.assert_not_called()

    async def test_reminder_tool_creates_one_reminder_and_does_not_repeat_confirmation(self):
        reminders = Reminders.__new__(Reminders)
        reminders.parse_when = Mock(return_value=datetime.now(timezone.utc) + timedelta(days=1))
        reminders.insert_reminder = Mock(return_value=847)
        self.bot.get_cog.return_value = reminders
        self.sdk.responses.create.side_effect = [
            response(call("remind", '{"when":"12/20/2099 4pm","message":"watch | tank"}', "call-1"),
                     response_id="response-1"),
            response(call("remind", '{"message":"watch | tank","when":"12/20/2099 4pm"}', "call-2"),
                     response_id="response-2"),
            response()]

        await self.prompt()

        reminders.parse_when.assert_called_once_with("12/20/2099 4pm", "America/Detroit")
        reminders.insert_reminder.assert_called_once()
        inserted = reminders.insert_reminder.call_args.kwargs
        self.assertEqual((inserted["guild_id"], inserted["channel_id"], inserted["author_id"], inserted["message"]),
                         (21, 31, 11, "watch | tank"))
        self.assertEqual(self.ctx.send.await_count, 1)
        self.assertIn("Reminder #847 set for", self.ctx.send.call_args.args[0])
        latest = loads(self.sdk.responses.create.call_args.kwargs["input"][0]["output"])
        self.assertEqual(latest["data"], {"reminder_id": 847})
        self.assertTrue(latest["delivered"])
        self.assertTrue(latest["replayed"])
        self.assertEqual(latest["side_effect"], "completed")

    async def test_reminder_command_preserves_delimiter_and_invalid_time_feedback(self):
        reminders = Reminders.__new__(Reminders)
        reminders.parse_when = Mock(return_value=None)
        reminders.insert_reminder = Mock()

        await Reminders.remind.callback(reminders, self.ctx, args="sometime / watch tank")

        reminders.parse_when.assert_called_once_with("sometime", "America/Detroit")
        reminders.insert_reminder.assert_not_called()
        self.assertIn("couldn't understand that time", self.ctx.send.call_args.args[0])

    async def test_card_tool_delivers_image_and_price_before_blank_final_reply(self):
        self.bot.get_cog.return_value = Query()
        self.sdk.responses.create.side_effect = [response(call("card", '{"query":"Karn Liberated"}', "card-1")), response()]
        card_url = "https://example.test/card.png"
        scryfall_response = Mock()
        scryfall_response.json.return_value = {"image_uris": {"png": card_url}, "prices": {"usd": "6.50"}}

        with patch("src.Cogs.Query.get", return_value=scryfall_response) as get:
            await self.prompt()

        self.assertEqual(get.call_args.kwargs["params"], {"fuzzy": "Karn Liberated"})
        self.assertEqual([sent.args[0] for sent in self.ctx.send.await_args_list], [card_url, "**Price:** $6.50"])
        result = loads(self.sdk.responses.create.call_args.kwargs["input"][0]["output"])
        self.assertTrue(result["delivered"])
        self.assertEqual(result["data"], {"card_count": 1})
        self.assertNotIn(card_url, dumps(result))

    async def test_image_tool_budget_notice_acknowledges_delivered_output(self):
        self.cog.agent_limits = AgentLimits(max_requests=1)
        self.bot.get_cog.return_value = Query()
        self.sdk.responses.create.return_value = response(call("image", '{"query":"silver golem","count":1}', "image-1"))
        with patch("src.Cogs.Query.DDGS") as ddgs:
            ddgs.return_value.images.return_value = [{"image": "https://example.test/golem.png"}]
            await self.prompt()

        self.sdk.responses.create.assert_awaited_once()
        image, notice = [sent.args[0] for sent in self.ctx.send.await_args_list]
        self.assertEqual(image, "https://example.test/golem.png")
        self.assertIn("model request limit", notice)
        self.assertIn("already posted output from `image`", notice)

    async def test_readme_data_is_linked_as_tool_output(self):
        self.sdk.responses.create.side_effect = [response(call("readme", "{}", "readme-1")), response(text="Use `$help`. ")]

        await self.prompt()

        result = loads(self.sdk.responses.create.call_args.kwargs["input"][0]["output"])
        self.assertTrue(result["success"])
        self.assertIn("## Usage", result["data"])
        self.assertFalse(result["delivered"])
        self.ctx.send.assert_awaited_once_with("Use `$help`. ")

    async def test_weather_tool_returns_provider_data_without_sending_directly(self):
        self.sdk.responses.create.side_effect = [response(call("weather", '{"location":"Detroit, MI"}', "weather-1")),
                                                 response(text="It's 42°F in Detroit.")]
        forecast = {"cod": 200, "name": "Detroit", "main": {"temp": 42}}
        weather = Mock()
        weather.json.return_value = forecast
        with patch("src.Cogs.Query.get", return_value=weather):
            await self.prompt()

        result = loads(self.sdk.responses.create.call_args.kwargs["input"][0]["output"])
        self.assertEqual(result["data"], forecast)
        self.assertFalse(result["delivered"])
        self.ctx.send.assert_awaited_once_with("It's 42°F in Detroit.")

    async def test_model_api_failure_preserves_prompted_and_unprompted_feedback(self):
        request = SimpleNamespace(headers={})
        self.sdk.responses.create.side_effect = APIError("Private SDK error", request=request, body=None)

        await self.cog.make_llm_request(self.ctx, prompted=False)
        self.ctx.send.assert_not_awaited()
        await self.prompt()
        self.ctx.send.assert_awaited_once_with("Sorry I am unable to assist currently. Please try again later.")

    async def test_generate_tool_uses_a_single_submission_and_one_discord_send(self):
        self.bot.get_cog.return_value = self.cog
        self.sdk.responses.create.side_effect = [response(call("generate", '{"prompt":"silver golem"}', "generate-1")),
                                                 response()]
        generation = {"images": [{"url": "https://example.test/generated.png"}]}
        with patch.object(self.cog, "request_images", new=AsyncMock(return_value=("job-1", generation, None))) as request:
            await self.prompt()

        request.assert_awaited_once_with(self.ctx, "silver golem", enhance_prompt=False)
        self.ctx.send.assert_awaited_once_with("https://example.test/generated.png")
        result = loads(self.sdk.responses.create.call_args.kwargs["input"][0]["output"])
        self.assertEqual(result["side_effect"], "completed")
        self.assertEqual(result["data"], {"image_count": 1})


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_webhook_for_another_generation_is_ignored(self):
        def webhook(generation_id):
            return dumps({"authorization": "Bearer test-auth", "content": {"data": {"object": {"id": generation_id}}}}).encode()

        listener = Mock()
        loop = SimpleNamespace(sock_accept=AsyncMock(side_effect=[(MagicMock(), None), (MagicMock(), None)]),
                               sock_recv=AsyncMock(side_effect=[webhook("old-job"), b"", webhook("current-job"), b""]))
        with patch("src.utils.get_running_loop", return_value=loop):
            result = await get_json_from_socket(listener, "test-auth", "current-job")

        self.assertEqual(result, {"id": "current-job"})
        self.assertEqual(loop.sock_accept.await_count, 2)


class CardImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_double_faced_cards_have_separate_attachments(self):
        from src.Cogs.Query import send_card

        def card(front, back):
            return {"card_faces": [{"image_uris": {"png": color}} for color in (front, back)], "prices": {"usd": None}}

        def get(color, **kwargs):
            with BytesIO() as png:
                Image.new("RGBA", (2, 2), color).save(png, format="PNG")
                return SimpleNamespace(content=png.getvalue())

        pixels = []

        async def send(*, file):
            await asyncio.sleep(0)
            with Image.open(file.fp) as image:
                pixels.append((image.getpixel((0, 0)), image.getpixel((3, 0))))

        with patch("src.Cogs.Query.get", side_effect=get):
            await asyncio.gather(send_card(send, card("red", "blue")), send_card(send, card("green", "yellow")))

        self.assertCountEqual(pixels, [((255, 0, 0, 255), (0, 0, 255, 255)),
                                       ((0, 128, 0, 255), (255, 255, 0, 255))])
