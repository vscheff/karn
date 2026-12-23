# Common collection space for all of the bots cogs
# This file imports the cogs from each file and adds them to the bot

from logging import getLogger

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
from src.Cogs.ScheduledTasks import ScheduledTasks
from src.Cogs.Terminal import Terminal
from src.Cogs.Utility import Utility
from src.memory import MemoryService
from src.memory_embeddings import EmbeddingSettings, MemoryEmbeddings
from src.memory_maintenance import MemoryMaintenance, MemoryMaintenanceSettings
from src.memory_maintenance_execute import MemoryMaintenanceExecutor, recovery_days_from_env
from src.memory_maintenance_journal import MemoryMaintenanceJournal
from src.memory_maintenance_store import MemoryMaintenanceStore
from src.memory_store import MemoryStore
from src.scheduled_task_store import ScheduledTaskStore
from src.scheduled_tasks import ScheduledTaskRunner, ScheduledTaskSettings
from src.sql import connect_to_sql_database

# Adds each cogs to the bot, this is called once the bot is ready for the first time
# param   bot - commands.Bot object containing our client
# param guild - discord.Guild object containing the target server
async def add_cogs(bot, conn):
    store = MemoryStore()
    await store.initialize()
    memory = MemoryService(store)
    context_conn = connect_to_sql_database(connection_timeout=4, read_timeout=4, write_timeout=4)
    ai = AI(bot, conn, memory_service=memory, context_conn=context_conn)
    embedding = EmbeddingSettings.from_env()
    memory.embeddings = MemoryEmbeddings(store, ai.agent.client.sdk, embedding)
    maintenance = None
    try:
        settings = MemoryMaintenanceSettings.from_env()
    except ValueError:
        getLogger("discord.karn.memory.maintenance").warning("Invalid memory maintenance settings")
    else:
        if settings.enabled:
            executor = None
            if settings.auto_apply:
                try:
                    executor = MemoryMaintenanceExecutor(store, memory.embeddings, recovery_days=recovery_days_from_env(),
                                                         allow_automatic=True)
                except ValueError:
                    getLogger("discord.karn.memory.maintenance").warning("Invalid memory maintenance recovery retention")
            maintenance = MemoryMaintenance(MemoryMaintenanceStore(store.cursor), ai.agent.client, settings, embedding, executor)
    await bot.add_cog(SlashHelp(bot))
    await bot.add_cog(ai)
    await bot.add_cog(DailyLoop(bot, conn))
    await bot.add_cog(Games())
    await bot.add_cog(Hat(conn))
    await bot.add_cog(Memory(memory, ai.discord_settings, maintenance, MemoryMaintenanceJournal(store.cursor)))
    await bot.add_cog(Query())
    await bot.add_cog(Random(bot))
    await bot.add_cog(Rating(conn))
    reminder_conn = connect_to_sql_database(connection_timeout=4, read_timeout=4, write_timeout=4)
    await bot.add_cog(Reminders(bot, reminder_conn))
    try:
        task_settings = ScheduledTaskSettings.from_env()
    except ValueError:
        getLogger("discord.karn.scheduled").warning("Invalid scheduled task settings")
        task_settings = ScheduledTaskSettings()
    await bot.add_cog(ScheduledTasks(ScheduledTaskRunner(bot, ScheduledTaskStore(store), ai, task_settings)))
    await bot.add_cog(Terminal())
    await bot.add_cog(Utility(bot))
