# Common collection space for all of the bots cogs
# This file imports the cogs from each file and adds them to the bot

# Local dependencies
from src.help_command import SlashHelp
from src.Cogs.AI import AI
from src.Cogs.DailyLoop import DailyLoop
from src.Cogs.Games import Games
from src.Cogs.Hat import Hat
from src.Cogs.Memory import Memory
from src.Cogs.Query import Query
from src.Cogs.Random import Random
from src.Cogs.Rating import Rating
from src.Cogs.Reminder import Reminders
from src.Cogs.Terminal import Terminal
from src.Cogs.Utility import Utility
from src.memory import MemoryService
from src.memory_embeddings import EmbeddingSettings, MemoryEmbeddings
from src.memory_store import MemoryStore

# Adds each cogs to the bot, this is called once the bot is ready for the first time
# param   bot - commands.Bot object containing our client
# param guild - discord.Guild object containing the target server
async def add_cogs(bot, conn):
    store = MemoryStore()
    await store.initialize()
    memory = MemoryService(store)
    ai = AI(bot, conn, memory_service=memory)
    memory.embeddings = MemoryEmbeddings(store, ai.agent.client.sdk, EmbeddingSettings.from_env())
    await bot.add_cog(SlashHelp(bot))
    await bot.add_cog(ai)
    await bot.add_cog(DailyLoop(bot, conn))
    await bot.add_cog(Games())
    await bot.add_cog(Hat(conn))
    await bot.add_cog(Memory(memory, ai.discord_settings))
    await bot.add_cog(Query())
    await bot.add_cog(Random(bot))
    await bot.add_cog(Rating(conn))
    await bot.add_cog(Reminders(bot, conn))
    await bot.add_cog(Terminal())
    await bot.add_cog(Utility(bot))
