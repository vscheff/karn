from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, call, patch

with patch.dict("os.environ", {"CHATGPT_TOKEN": "mock-karn-key"}):
    from src import utils


class PackageMessageTests(unittest.IsolatedAsyncioTestCase):
    async def assert_messages(self, text, expected, *, limit=25):
        ctx = SimpleNamespace(send=AsyncMock())
        with patch.object(utils, "MAX_MSG_LEN", limit):
            result = await utils.package_message(text, ctx, multi_send=True)

        self.assertIsNone(result)
        self.assertEqual(ctx.send.await_args_list, [call(message) for message in expected])
        self.assertTrue(all(len(args[0]) <= limit for args, _ in ctx.send.await_args_list))

    async def test_plain_text_splits_at_last_newline(self):
        first, second, third = "intro\nfirst line", "b" * 12, "c" * 5
        text = f"{first}\n{second}\n{third}"

        await self.assert_messages(text, [first, f"{second}\n{third}"], limit=24)

    async def test_plain_text_uses_existing_hard_split(self):
        first = "a" * 25

        await self.assert_messages(f"{first}Xtail", [first, "tail"])

    async def test_fence_stays_with_prefix_when_it_fits(self):
        block = "  ```py\r\n  x  \r\n\r\n  ```"
        first = f"Before\n{block}"

        await self.assert_messages(f"{first}\n\nAfter", [first, "\nAfter"], limit=len(first))

    async def test_fence_moves_to_next_message_when_it_does_not_fit(self):
        block = "```python\nprint(1)\n```"

        await self.assert_messages(f"Long intro\n{block}\nAfter", ["Long intro", block, "After"])

    async def test_fence_preserves_spaces_after_closing_fence(self):
        block = "```py\nvalue = '```'\n```"
        after = "  \nAfter"

        await self.assert_messages(f"{block}{after}", [block, after], limit=len(block))

    async def test_fence_exactly_matches_default_limit(self):
        limit = utils.MAX_MSG_LEN
        opening, closing = "```\n", "\n```"
        block = opening + "x" * (limit - len(opening) - len(closing)) + closing

        await self.assert_messages(f"Before\n{block}\nAfter", ["Before", block, "After"], limit=limit)
        await self.assert_messages(f"\n{block}\nAfter", [block, "After"], limit=limit)

    async def test_oversized_fence_uses_existing_splits(self):
        line = "x" * 25
        block = f"```\n{line}Xtail\n```"

        await self.assert_messages(block, ["```", line, "tail\n```"])

    async def test_multiple_fences_with_and_without_language(self):
        first = "```\n  first\n\n```"
        second = "```text\nsecond\n```"
        both = f"{first}\n{second}"
        text = f"{both}\nEnd"

        await self.assert_messages(text, [first, f"{second}\nEnd"])
        await self.assert_messages(text, [both, "End"], limit=len(both))

    async def test_unclosed_fence_uses_existing_splits(self):
        first = "Intro\n```python"
        second = "unfinished\nstill open"

        await self.assert_messages(f"{first}\n{second}", [first, second])

    async def test_inline_code_uses_existing_splits(self):
        limit = 18
        for fence in ("`", "``"):
            with self.subTest(fence=fence):
                text = f"prefix {fence}long inline code{fence} tail"
                await self.assert_messages(text, [text[:limit], text[limit + 1:]], limit=limit)

    async def test_long_message_is_attached_by_default(self):
        text = "Before\n```text\nCafé\n```\nAfter"

        async def send_attachment(*, file):
            try:
                self.assertEqual(file.fp.read().decode("utf8").replace("\r\n", "\n"), text)
            finally:
                file.close()

        ctx = SimpleNamespace(send=AsyncMock(side_effect=send_attachment))
        with TemporaryDirectory() as temp_dir, patch.object(utils, "TEMP_DIR", temp_dir), \
             patch.object(utils, "MAX_MSG_LEN", 25):
            self.assertIsNone(await utils.package_message(text, ctx))
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

        ctx.send.assert_awaited_once()
