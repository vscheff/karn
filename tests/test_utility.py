from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

with patch.dict("os.environ", {"CHATGPT_TOKEN": "mock-karn-key"}):
    from src.Cogs.Utility import Utility
    from src.help_command import CustomHelpCommand
    import src.help_messages as hlp


class ChannelTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix="$", intents=discord.Intents.default(), help_command=CustomHelpCommand())
        self.addAsyncCleanup(self.bot.close)
        self.bot._connection.user = discord.Object(id=10)
        self.bot.dispatch = Mock()
        with patch("src.Cogs.Utility.count_project_lines", return_value=(1, 2, 3)):
            await self.bot.add_cog(Utility(self.bot))
        self.author = discord.Object(id=11)
        self.guild = SimpleNamespace(id=123456789012345678, channels=[], threads=[])
        self.guild.get_channel = lambda channel_id: discord.utils.get(self.guild.channels, id=channel_id)
        self.guild.get_thread = lambda thread_id: discord.utils.get(self.guild.threads, id=thread_id)
        self.bot._connection._add_guild(self.guild)
        self.origin = self.make_channel("general", discord.ChannelType.text)

    def make_channel(self, name, kind, *, parent=None):
        channel_id = 234567890123456789 + len(self.guild.channels) + len(self.guild.threads)
        channel = Mock(spec=discord.Thread if parent else discord.abc.GuildChannel, guild=self.guild,
                       id=channel_id, type=kind, category=None, created_at=discord.utils.snowflake_time(channel_id))
        channel.name = name
        channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        if parent:
            channel.parent = parent
            channel.members = []
            self.guild.threads.append(channel)
        else:
            self.guild.channels.append(channel)
        return channel

    async def prefix(self, content, origin=None):
        origin = origin or self.origin
        message = SimpleNamespace(content=content, channel=origin, guild=origin.guild, author=self.author,
                                  attachments=[], _state=self.bot._connection)
        ctx = await self.bot.get_context(message)
        ctx.send = self.origin.send = AsyncMock()  # Help sends directly to the channel.
        await self.bot.invoke(ctx)
        ctx.send.assert_awaited_once()
        return ctx.send.await_args.args[0]

    async def slash(self, channel=None):
        command = self.bot.tree.get_command("channel")
        interaction = Mock(spec=discord.Interaction, client=self.bot, command=command, data={}, id=12, message=None,
                           channel=self.origin, channel_id=self.origin.id, user=self.author, guild=self.guild,
                           guild_id=self.guild.id, _state=self.bot._connection, command_failed=False)
        resolved, options = {}, []
        if channel:
            data = {"id": str(channel.id), "type": channel.type.value, "name": channel.name, "permissions": "1024"}
            resolved["channels"] = {data["id"]: data}
            options.append({"name": "channel", "type": discord.AppCommandOptionType.channel.value, "value": data["id"]})
        interaction.namespace = discord.app_commands.Namespace(interaction, resolved, options)
        with patch.object(commands.Context, "send", new_callable=AsyncMock) as send:
            await command._invoke_with_namespace(interaction, interaction.namespace)
            send.assert_awaited_once()
            return send.await_args.args[0]

    async def test_hybrid_registration_and_help(self):
        command = self.bot.get_command("channel")
        self.assertIsInstance(command, commands.HybridCommand)
        self.assertIs(command.app_command, self.bot.tree.get_command("channel"))
        option, = command.app_command.parameters
        self.assertEqual(option.type, discord.AppCommandOptionType.channel)
        self.assertFalse(option.required)
        self.assertIn(discord.ChannelType.public_thread, option.channel_types)
        self.assertIn("`$channel`", await self.prefix("$help Utility"))
        self.assertEqual(await self.prefix("$help channel"), f"# channel\n{hlp.CHANNEL_FULL}")

    async def test_slash_default_selected_and_uncached_channel(self):
        self.assertEqual(await self.slash(), await self.prefix("$channel"))
        forum = self.make_channel("ideas", discord.ChannelType.forum)
        self.assertIn("ideas", await self.slash(forum))
        forum.permissions_for.return_value.view_channel = False
        denied = await self.slash(forum)
        self.guild.channels.remove(forum)
        self.assertEqual(denied, await self.slash(forum))
        self.assertEqual(denied, await self.prefix("$channel invalid"))

    async def test_default_and_explicit_channel(self):
        self.origin.category = self.make_channel("Community", discord.ChannelType.category)
        message = await self.prefix("$channel")
        for value in ("general", f"`{self.origin.id}`", "Text", "Community", f"`{self.guild.id}`",
                      discord.utils.format_dt(self.origin.created_at, "D")):
            self.assertIn(value, message)
        voice = self.make_channel("Music", discord.ChannelType.stage_voice)
        by_id = await self.prefix(f"$channel {voice.id}")
        self.assertEqual(by_id, await self.prefix(f"$channel <#{voice.id}>"))
        self.assertIn("Music", by_id)
        self.assertIn("Stage", by_id)
        self.assertNotIn("Category", by_id)
        voice.permissions_for.assert_called_with(self.author)

    async def test_thread_parent_category_and_private_membership(self):
        self.origin.category = self.make_channel("Community", discord.ChannelType.category)
        thread = self.make_channel("plans", discord.ChannelType.private_thread, parent=self.origin)
        thread.created_at = None
        current = await self.prefix("$channel", thread)
        self.assertNotIn("Created", current)
        for value in ("plans", "Private Thread", "general", f"`{self.origin.id}`", "Community"):
            self.assertIn(value, current)
        lookup = f"$channel {thread.id}"
        self.assertNotIn("plans", await self.prefix(lookup))
        thread.members = [self.author]
        self.assertEqual(await self.prefix(lookup), current)
        thread.members = []
        thread.permissions_for.return_value.manage_threads = True
        self.assertEqual(await self.prefix(lookup), current)

    async def test_missing_hidden_and_foreign_channels(self):
        error = await self.prefix("$channel invalid")
        self.assertIn("channel", error.lower())
        self.assertNotIn("general", error)
        other = self.make_channel("hidden", discord.ChannelType.text)
        other.permissions_for.return_value.view_channel = False
        self.assertEqual(await self.prefix(f"$channel {other.id}"), error)
        other.permissions_for.return_value.view_channel = True
        other.guild = discord.Object(id=99)
        self.assertEqual(await self.prefix(f"$channel {other.id}"), error)
        thread = self.make_channel("orphan", discord.ChannelType.public_thread, parent=self.origin)
        thread.permissions_for.side_effect = discord.ClientException("Parent channel not found")
        self.assertEqual(await self.prefix(f"$channel {thread.id}"), error)
        self.origin.category = self.make_channel("restricted", discord.ChannelType.category)
        self.origin.category.permissions_for.return_value.view_channel = False
        self.assertNotIn("restricted", await self.prefix("$channel"))

    async def test_dm_defaults_to_this_conversation_only(self):
        dm = discord.DMChannel._from_message(self.bot._connection, 345678901234567890)
        message = await self.prefix("$channel", dm)
        self.assertIn("Direct Message", message)
        self.assertIn(f"`{dm.id}`", message)
        self.assertNotIn("Guild", message)
        with patch.object(commands.GuildChannelConverter, "convert") as convert:
            self.assertIn("without an argument", await self.prefix(f"$channel {self.origin.id}", dm))
            convert.assert_not_awaited()
