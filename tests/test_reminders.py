from datetime import datetime, timedelta, timezone
from json import dumps
from os import environ, getenv
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from discord import ChannelType, ClientException, DMChannel, Intents, Permissions, TextChannel
from mysql.connector import OperationalError, connect

from src.LLM.discord_access import DiscordInvocation, DiscordReadSettings
from src.LLM.reminder_tools import REMINDER_LIFECYCLE_TOOLS
from src.LLM.session import AgentSession
from src.LLM.tools import TOOLS, ToolCall, ToolDispatcher

with patch.dict(environ, {"CHATGPT_TOKEN": "mock-karn-key"}):
    from src.Cogs.Reminder import DEFAULT_TZ, Reminders, as_utc


LIST = {"after": None, "before": None, "query": None, "destination_channel_id": None, "offset": None}
UPDATE = {"when": None, "shift_seconds": None, "message": None}
MIGRATION = Path(__file__).resolve().parents[1] / "setup" / "migrations" / "007_reminder_ownership.sql"


@skipUnless(getenv("KARN_TEST_MYSQL_PORT"), "disposable MariaDB integration port not configured")
class ReminderDatabaseTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = "karn_reminder_test_" + uuid4().hex[:16]
        self.connection_options = {"host": "127.0.0.1", "port": int(environ["KARN_TEST_MYSQL_PORT"]),
                                   "user": getenv("KARN_TEST_MYSQL_USER", "root"),
                                   "password": environ["KARN_TEST_MYSQL_PASSWORD"], "charset": "utf8mb4",
                                   "connection_timeout": 4, "ssl_disabled": True}
        with connect(**self.connection_options, autocommit=True) as conn, conn.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{self.database}`")
        self.addCleanup(self.drop_database)
        self.reminders = Reminders.__new__(Reminders)
        self.reminders.conn = connect(**self.connection_options, database=self.database)
        self.addCleanup(self.reminders.conn.close)
        self.owner, self.other = (SimpleNamespace(id=i, bot=False) for i in (11, 12))
        self.channels, self.guilds = {}, {}
        self.bot = SimpleNamespace(user=SimpleNamespace(id=13, bot=True), get_guild=self.guilds.get,
                                   intents=Intents.all(), is_ready=lambda: True,
                                   get_channel=self.channels.get, fetch_channel=AsyncMock(),
                                   get_cog=lambda name: self.reminders if name == "Reminders" else None)
        self.bot.cogs = {"Reminders": self.reminders}
        self.reminders.bot = self.bot
        self.guild = self.add_guild(21)
        self.channel = self.add_channel(31, self.guild)
        self.principal = self.context(self.owner, self.channel)
        tomorrow = datetime.now(ZoneInfo(DEFAULT_TZ)).date() + timedelta(days=2)
        self.local = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 15, 30, tzinfo=ZoneInfo(DEFAULT_TZ))
        self.scheduled = self.local.astimezone(timezone.utc)

    def drop_database(self):
        with connect(**self.connection_options, autocommit=True) as conn, conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE `{self.database}`")

    def sql(self, statement, args=None):
        with connect(**self.connection_options, database=self.database, autocommit=True) as conn, conn.cursor() as cursor:
            cursor.execute(statement, args)
            return cursor.fetchall() if cursor.with_rows else cursor.lastrowid

    def add_guild(self, identifier):
        guild = SimpleNamespace(id=identifier, unavailable=False)
        members = {actor.id: SimpleNamespace(id=actor.id, guild=guild, bot=actor.bot)
                   for actor in (self.owner, self.other, self.bot.user)}
        guild.get_member = members.get
        guild.get_channel_or_thread = self.channels.get
        guild.default_role = SimpleNamespace(id=identifier, permissions=Permissions(view_channel=True))
        self.guilds[identifier] = guild
        return guild

    def add_channel(self, identifier, guild, *, kind=ChannelType.text, parent=None, recipient=None):
        channel = SimpleNamespace(id=identifier, guild=guild, type=kind, recipient=recipient,
                                  permissions_for=Mock(return_value=Permissions(view_channel=True)))
        if parent:
            channel.parent_id = parent.id
            channel.fetch_member = AsyncMock(side_effect=lambda i: SimpleNamespace(id=i, thread_id=identifier))
        self.channels[identifier] = channel
        return channel

    def context(self, actor, channel, *, slash=False):
        message = SimpleNamespace(author=actor, channel=channel, guild=channel.guild, id=51,
                                  created_at=datetime.now(timezone.utc))
        interaction = SimpleNamespace(context=SimpleNamespace(dm_channel=channel.guild is None)) if slash else None
        return SimpleNamespace(bot=self.bot, guild=channel.guild, channel=channel, author=actor, message=message,
                               interaction=interaction, send=AsyncMock())

    def dispatcher(self, ctx=None, *, prompted=True, settings=DiscordReadSettings()):
        ctx = ctx or self.principal
        scope = DiscordInvocation.from_context(settings, ctx, ctx.message, prompted)
        session = AgentSession(ctx.author.id, scope.guild_id, ctx.channel.id, ctx.message.id, "mock-model",
                               tools=TOOLS + REMINDER_LIFECYCLE_TOOLS, discord=scope)
        return ToolDispatcher(session)

    async def invoke(self, name, args=None, *, ctx=None, dispatcher=None):
        return await (dispatcher or self.dispatcher(ctx)).execute(
            ctx or self.principal, ToolCall(uuid4().hex, name, dumps(args or {})), can_continue=True)

    def seed(self, ctx=None, *, when=None, message="Dentist appointment"):
        ctx = ctx or self.principal
        when = when or self.scheduled
        return self.reminders.insert_reminder(ctx.guild.id if ctx.guild else 0, ctx.channel.id, ctx.author.id,
                                              ctx.author.id, when, message)

    def get_row(self, identifier, ctx=None):
        ctx = ctx or self.principal
        return self.reminders.get_pending(identifier, (ctx.author.id, ctx.guild.id if ctx.guild else 0, ctx.channel.id))

    async def test_additive_migration_leaves_legacy_rows_unowned_and_deliverable(self):
        self.sql("""CREATE TABLE Reminders (
            id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY, guild_id BIGINT UNSIGNED NOT NULL,
            channel_id BIGINT UNSIGNED NOT NULL, author_id BIGINT UNSIGNED NOT NULL, remind_at_utc DATETIME(6) NOT NULL,
            message TEXT NOT NULL, created_at_utc TEXT NOT NULL, INDEX idx_remind_at (remind_at_utc)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""")
        old = ("INSERT INTO Reminders (guild_id, channel_id, author_id, remind_at_utc, message, created_at_utc) "
               "VALUES (21, 31, 11, %s, %s, UTC_TIMESTAMP(6))")
        due = self.sql(old, (datetime.now(timezone.utc) - timedelta(minutes=1), "A pre-upgrade delivery."))
        future = self.sql(old, (self.scheduled, "A pre-upgrade pending reminder."))
        with self.assertLogs("discord.karn.reminders", level="WARNING"):
            self.reminders.initialize()
        self.assertEqual([row.id for row in self.reminders.fetch_due()], [due])
        self.sql(MIGRATION.read_text(encoding="utf-8"))
        self.reminders.initialize()
        self.assertEqual(self.sql("SELECT id, owner_id, updated_at_utc FROM Reminders ORDER BY id"),
                         [(due, None, None), (future, None, None)])
        result = await self.invoke("list_reminders", LIST)
        self.assertTrue(result.success)
        self.assertEqual(result.data["reminders"], [])
        for name, arguments in (("get_reminder", {}), ("update_reminder", {**UPDATE, "message": "New text"}),
                                ("delete_reminder", {})):
            result = await self.invoke(name, {"reminder_id": str(future), **arguments})
            self.assertEqual(result.error["code"], "REMINDER_NOT_FOUND")
        delivered = Mock(spec=TextChannel, guild=self.guild)
        self.channels[self.channel.id] = delivered
        await self.reminders.dispatch_due()
        delivered.send.assert_awaited_once()
        self.assertIn("A pre-upgrade delivery.", delivered.send.await_args.args[0])
        self.assertEqual(delivered.send.await_args.kwargs["allowed_mentions"].to_dict(), {"users": [11], "parse": []})
        self.assertEqual(self.sql("SELECT id FROM Reminders"), [(future,)])

    async def test_creation_and_conventional_list_preserve_syntax_and_use_authenticated_ownership(self):
        self.reminders.initialize()
        self.assertIsNotNone(Reminders.remind.app_command)
        when = self.local.strftime("%Y-%m-%d %H:%M")
        prefix, slash = self.principal, self.context(self.other, self.channel, slash=True)
        for ctx in (prefix, slash):
            await Reminders.remind.callback(self.reminders, ctx, args=f"{when} / Notify <@88>")
            self.assertIn("Reminder #", ctx.send.await_args.args[0])
        created = await self.invoke("remind", {"when": when, "message": "Another <@88>"})
        self.assertTrue(created.success)
        self.assertEqual(
            self.sql("SELECT owner_id, author_id, guild_id, channel_id FROM Reminders ORDER BY id"),
            [(11, 11, 21, 31), (12, 12, 21, 31), (11, 11, 21, 31)])
        invalid = await self.invoke("remind", {"when": when, "message": "Untrusted", "owner_id": "12"})
        self.assertEqual(invalid.error["code"], "INVALID_ARGUMENT")
        self.seed(self.context(self.owner, self.add_channel(32, self.guild)), message="Another channel only")
        await Reminders.remind.callback(self.reminders, prefix, args="list")
        listed = prefix.send.await_args.args[0]
        self.assertIn("Notify", listed)
        self.assertIn("Another <@88>", listed)
        self.assertNotIn("Another channel only", listed)
        self.assertIn("**#1**", listed)
        self.assertNotIn("**#2**", listed)

    async def test_discovery_filters_paginates_and_inspects_current_time_and_destination(self):
        self.reminders.initialize()
        before_range = self.seed(when=self.scheduled - timedelta(days=1), message="Dentist earlier")
        match = self.seed(message="Dentist refill 100%")
        self.seed(message="Dentist refill 100AB")
        self.seed(when=self.scheduled + timedelta(days=1), message="Dentist next day")
        day = self.local.date()
        result = await self.invoke("list_reminders", {**LIST, "after": day.isoformat(),
                                                    "before": (day + timedelta(days=1)).isoformat(),
                                                    "query": "100%", "destination_channel_id": "31"})
        self.assertTrue(result.success, result.error)
        self.assertEqual([r["reminder_id"] for r in result.data["reminders"]], [str(match)])
        record = (await self.invoke("get_reminder", {"reminder_id": str(match)})).data
        self.assertEqual((record["guild_id"], record["channel_id"], record["message"]), ("21", "31", "Dentist refill 100%"))
        self.assertEqual(datetime.fromisoformat(record["scheduled_at_utc"]), self.scheduled)
        self.assertEqual(datetime.fromisoformat(record["scheduled_at_local"]), self.local)
        self.assertIsNotNone(datetime.fromisoformat(record["created_at_utc"]).tzinfo)
        self.assertIsNone(record["updated_at_utc"])
        for _ in range(10):
            self.seed(message="Dentist additional reminder")
        first = (await self.invoke("list_reminders", LIST)).data
        second = (await self.invoke("list_reminders", {**LIST, "offset": first["next_offset"]})).data
        self.assertEqual(first["reminders"][0]["reminder_id"], str(before_range))
        self.assertEqual((first["returned_count"], first["truncated"], second["returned_count"], second["truncated"]),
                         (10, True, 4, False))
        self.assertTrue(set(r["reminder_id"] for r in first["reminders"]).isdisjoint(r["reminder_id"] for r in second["reminders"]))
        bad = await self.invoke("list_reminders", {**LIST, "after": "2029-04-04T15:00", "before": "2029-04-05"})
        self.assertEqual(bad.error["code"], "INVALID_REMINDER_TIME")

    async def test_guessed_ids_cannot_cross_owners_guilds_channels_or_direct_messages(self):
        self.reminders.initialize()
        same_guild = self.context(self.owner, self.add_channel(34, self.guild))
        other_guild = self.context(self.owner, self.add_channel(35, self.add_guild(22)))
        dm = self.context(self.owner, self.add_channel(36, None, kind=ChannelType.private, recipient=self.owner))
        other = self.context(self.other, self.channel)
        blocked = ((other, self.seed(message="First owner's private text")),
                   (same_guild, self.seed(message="Different channel text")),
                   (other_guild, self.seed(message="Different guild text")),
                   (self.principal, self.seed(dm, message="Direct-only text")), (dm, self.seed(message="Guild-only text")))
        before = self.sql("SELECT id, owner_id, guild_id, channel_id, message FROM Reminders ORDER BY id")
        for ctx, identifier in blocked:
            for tool, arguments in (("get_reminder", {}), ("delete_reminder", {}),
                                    ("update_reminder", {**UPDATE, "message": "Crossed boundary"})):
                denied = await self.invoke(tool, {"reminder_id": str(identifier), **arguments}, ctx=ctx)
                self.assertEqual(denied.error["code"], "REMINDER_NOT_FOUND")
                self.assertIsNone(denied.data)
                self.assertEqual(denied.side_effect, "none")
        foreign_list = await self.invoke("list_reminders", {**LIST, "destination_channel_id": "36"})
        self.assertEqual(foreign_list.error["code"], "REMINDER_ACCESS_DENIED")
        direct = await self.invoke("list_reminders", LIST, ctx=dm)
        self.assertTrue(direct.success)
        self.assertEqual([row["message"] for row in direct.data["reminders"]], ["Direct-only text"])
        automatic = await self.invoke("list_reminders", LIST, dispatcher=self.dispatcher(prompted=False))
        self.assertEqual(automatic.error["code"], "REMINDER_ACCESS_DENIED")
        self.assertEqual(self.sql("SELECT id, owner_id, guild_id, channel_id, message FROM Reminders ORDER BY id"), before)
        self.channel.permissions_for.return_value = Permissions.none()
        denied = await self.invoke("list_reminders", LIST)
        self.assertEqual(denied.error["code"], "REMINDER_ACCESS_DENIED")
        self.assertIsNone(denied.data)

    async def test_private_thread_membership_is_verified_before_returning_reminder_text(self):
        self.reminders.initialize()
        thread = self.add_channel(32, self.guild, kind=ChannelType.private_thread, parent=self.channel)
        ctx = self.context(self.owner, thread)
        identifier = self.seed(ctx, message="Private thread fixture")
        opened = await self.invoke("get_reminder", {"reminder_id": str(identifier)}, ctx=ctx)
        self.assertEqual(opened.data["message"], "Private thread fixture")
        self.assertEqual(thread.fetch_member.await_count, 2)
        thread.fetch_member.side_effect = ClientException("Permission could not be verified")
        denied = await self.invoke("get_reminder", {"reminder_id": str(identifier)}, ctx=ctx)
        self.assertEqual(denied.error["code"], "RESOURCE_UNAVAILABLE")
        self.assertIsNone(denied.data)

    async def test_edits_and_cancellation_preserve_ownership_destination_and_unspecified_fields(self):
        self.reminders.initialize()
        identifier = self.seed()

        async def edit(**fields):
            return await self.invoke("update_reminder", {"reminder_id": str(identifier), **UPDATE, **fields})

        before = self.get_row(identifier)
        content = await edit(message="Dentist, bring paperwork")
        self.assertEqual((content.data["status"], content.side_effect), ("updated", "completed"))
        self.assertEqual(self.get_row(identifier).remind_at_utc, before.remind_at_utc)
        self.assertEqual((await edit(message="Dentist, bring paperwork")).data["status"], "unchanged")
        shifted = await edit(shift_seconds=7200)
        self.assertEqual(datetime.fromisoformat(shifted.data["scheduled_at_utc"]), self.scheduled + timedelta(hours=2))
        self.assertEqual(self.get_row(identifier).message, "Dentist, bring paperwork")
        date = self.local.date() + timedelta(days=3)
        date_only = await edit(when=date.isoformat())
        local = datetime.fromisoformat(date_only.data["scheduled_at_local"])
        self.assertEqual((local.date(), local.hour, local.minute), (date, 17, 30))
        both = await edit(when="09:45", message="Dentist check-in")
        self.assertEqual(both.data["reminder_id"], str(identifier))
        row = self.get_row(identifier)
        self.assertEqual((row.owner_id, row.author_id, row.guild_id, row.channel_id, row.message),
                         (before.owner_id, before.author_id, before.guild_id, before.channel_id, "Dentist check-in"))
        self.assertEqual(as_utc(row.remind_at_utc).astimezone(ZoneInfo(DEFAULT_TZ)).isoformat(), both.data["scheduled_at_local"])
        self.assertEqual(row.created_at_utc, before.created_at_utc)
        self.assertIsNotNone(row.updated_at_utc)
        for result, code in ((await edit(), "INVALID_REMINDER_UPDATE"),
                             (await edit(when="09:00", shift_seconds=60), "INVALID_REMINDER_UPDATE"),
                             (await edit(when="2000-01-01 12:00"), "INVALID_REMINDER_TIME"),
                             (await edit(when="99:00"), "INVALID_REMINDER_TIME"),
                             (await edit(owner_id="12"), "INVALID_ARGUMENT"),
                             (await edit(channel_id="40"), "INVALID_ARGUMENT"),
                             (await self.invoke("get_reminder", {"reminder_id": "guess"}), "INVALID_REMINDER_ID")):
            self.assertEqual((result.error["code"], result.side_effect), (code, "none"))
        self.assertEqual(self.get_row(identifier), row)
        absolute = self.local + timedelta(days=4)
        timed = await edit(when=absolute.isoformat())
        self.assertEqual(datetime.fromisoformat(timed.data["scheduled_at_utc"]), absolute)
        now = datetime.now(timezone.utc)
        relative = await edit(when="in 2 hours")
        relative_time = datetime.fromisoformat(relative.data["scheduled_at_utc"])
        self.assertLessEqual(now + timedelta(hours=2), relative_time)
        self.assertLessEqual(relative_time, datetime.now(timezone.utc) + timedelta(hours=2))
        dispatch = self.dispatcher()
        call = {"reminder_id": str(identifier)}
        removed = await self.invoke("delete_reminder", call, dispatcher=dispatch)
        replay = await self.invoke("delete_reminder", call, dispatcher=dispatch)
        self.assertEqual((removed.data, removed.side_effect), ({"reminder_id": str(identifier), "status": "cancelled"}, "completed"))
        self.assertTrue(replay.replayed)
        self.assertEqual((await self.invoke("get_reminder", call)).error["code"], "REMINDER_NOT_FOUND")
        self.assertEqual(self.sql("SELECT id FROM Reminders"), [])

    async def test_scheduler_respects_updated_time_and_cancellation_across_connections(self):
        self.reminders.initialize()
        keep = self.seed(message="Rescheduled")
        remove = self.seed(message="Cancelled")
        await self.invoke("update_reminder", {"reminder_id": str(keep), **UPDATE, "shift_seconds": 86400})
        await self.invoke("delete_reminder", {"reminder_id": str(remove)})
        delivered = Mock(spec=TextChannel, guild=self.guild)
        self.channels[self.channel.id] = delivered
        await self.reminders.dispatch_due()
        delivered.send.assert_not_awaited()
        self.sql("UPDATE Reminders SET remind_at_utc = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND WHERE id = %s", (keep,))

        async def reschedule_during_send(*args, **kwargs):
            self.sql("UPDATE Reminders SET remind_at_utc = %s WHERE id = %s", (self.scheduled, keep))

        delivered.send.side_effect = reschedule_during_send
        await self.reminders.dispatch_due()
        delivered.send.assert_awaited_once()
        self.assertIn("Rescheduled", delivered.send.await_args.args[0])
        self.assertEqual(self.sql("SELECT id, remind_at_utc FROM Reminders"), [(keep, self.scheduled.replace(tzinfo=None))])

    async def test_ordinary_dm_reminders_deliver_only_to_the_stored_recipient(self):
        self.reminders.initialize()
        direct = self.add_channel(37, None, kind=ChannelType.private, recipient=self.owner)
        ctx = self.context(self.owner, direct)
        await Reminders.remind.callback(self.reminders, ctx, args=f"{self.local:%Y-%m-%d %H:%M} / Direct fixture")
        identifier, = self.sql("SELECT id FROM Reminders")[0]
        self.assertEqual(self.get_row(identifier, ctx).owner_id, self.owner.id)
        self.assertTrue((await self.invoke("get_reminder", {"reminder_id": str(identifier)}, ctx=ctx)).success)
        slash = self.context(self.owner, direct, slash=True)
        await Reminders.remind.callback(self.reminders, slash, args="list")
        self.assertIn("Direct fixture", slash.send.await_args.args[0])
        self.assertEqual(slash.send.await_args.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        cached = Mock(spec=DMChannel, recipient=self.owner)
        self.channels[direct.id] = cached
        self.sql("UPDATE Reminders SET remind_at_utc = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND")
        await self.reminders.dispatch_due()
        cached.send.assert_awaited_once()
        self.assertIn("Direct fixture", cached.send.await_args.args[0])

    async def test_dm_reminders_reject_unprompted_creation_and_misdirected_delivery(self):
        self.reminders.initialize()
        direct = self.add_channel(37, None, kind=ChannelType.private, recipient=self.owner)
        dm = self.context(self.owner, direct, slash=True)
        automatic = self.dispatcher(dm, prompted=False)
        blocked = await self.invoke("remind", {"when": "tomorrow", "message": "Unrequested"}, ctx=dm, dispatcher=automatic)
        self.assertEqual(blocked.error["code"], "TOOL_UNAVAILABLE")
        self.assertEqual(self.sql("SELECT id FROM Reminders"), [])
        for wrong_channel in (Mock(spec=TextChannel, guild=self.guild), Mock(spec=DMChannel, recipient=self.other)):
            await Reminders.remind.callback(self.reminders, dm, args="tomorrow / Private fixture")
            self.assertIn("Reminder #", dm.send.await_args.args[0])
            self.channels[direct.id] = wrong_channel
            self.sql("UPDATE Reminders SET remind_at_utc = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND")
            with self.assertLogs("discord.karn.reminders", level="WARNING"):
                await self.reminders.dispatch_due()
            wrong_channel.send.assert_not_awaited()

    async def test_dm_tool_lifecycle_stays_in_the_original_dm_through_delivery(self):
        self.reminders.initialize()
        direct = self.add_channel(37, None, kind=ChannelType.private)
        dm = self.context(self.owner, direct)
        args = {"when": "tomorrow", "message": "continue programming"}
        created = await self.invoke("remind", args, ctx=dm)
        self.assertTrue(created.success, created.error)
        identifier = created.data["reminder_id"]
        target = {"reminder_id": str(identifier)}
        row = self.get_row(identifier, dm)
        self.assertEqual((row.owner_id, row.author_id, row.guild_id, row.channel_id), (11, 11, 0, direct.id))
        listed = await self.invoke("list_reminders", LIST, ctx=dm)
        self.assertEqual([r["reminder_id"] for r in listed.data["reminders"]], [str(identifier)])
        changed = await self.invoke("update_reminder", {**target, **UPDATE, "shift_seconds": 3600,
                                                        "message": "Private programming <@12>"}, ctx=dm)
        self.assertEqual(changed.side_effect, "completed")
        inspection = (await self.invoke("get_reminder", target, ctx=dm)).data
        self.assertEqual((inspection["message"], inspection["guild_id"], inspection["channel_id"]),
                         ("Private programming <@12>", None, str(direct.id)))
        self.assertEqual(datetime.fromisoformat(inspection["scheduled_at_utc"]), as_utc(row.remind_at_utc) + timedelta(hours=1))
        await Reminders.remind.callback(self.reminders, dm, args="list")
        self.assertIn(inspection["message"], dm.send.await_args.args[0])

        self.assertEqual((await self.invoke("list_reminders", LIST)).data["reminders"], [])
        await Reminders.remind.callback(self.reminders, self.principal, args="list")
        self.assertNotIn(inspection["message"], self.principal.send.await_args.args[0])
        for name, fields in (("get_reminder", {}), ("update_reminder", {**UPDATE, "message": "Public"}), ("delete_reminder", {})):
            rejected = await self.invoke(name, {**target, **fields})
            self.assertEqual(rejected.error["code"], "REMINDER_NOT_FOUND")
            self.assertNotIn(inspection["message"], rejected.to_json())

        second = await self.invoke("remind", {**args, "message": "Cancel this"}, ctx=dm)
        cancelled = await self.invoke("delete_reminder", {"reminder_id": str(second.data["reminder_id"])}, ctx=dm)
        self.assertEqual(cancelled.data["status"], "cancelled")
        self.assertEqual(self.sql("SELECT id FROM Reminders"), [(identifier,)])
        self.sql("UPDATE Reminders SET remind_at_utc = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND")
        del self.channels[direct.id]
        destination = self.bot.fetch_channel.return_value = Mock(spec=DMChannel, recipient=self.owner)
        await self.reminders.dispatch_due()
        self.bot.fetch_channel.assert_awaited_once_with(direct.id)
        destination.send.assert_awaited_once()
        self.assertIn(inspection["message"], destination.send.await_args.args[0])
        self.assertEqual(destination.send.await_args.kwargs["allowed_mentions"].to_dict(), {"users": [11], "parse": []})
        self.assertEqual(self.sql("SELECT id FROM Reminders"), [])

    async def test_uncertain_commit_is_not_retried_and_persistence_failures_have_safe_results(self):
        self.reminders.initialize()
        identifier = self.seed()
        dispatcher = self.dispatcher()
        commit = self.reminders.conn.commit

        def lost_ack():
            commit()
            raise OperationalError("Unexpected provider detail")

        args = {"reminder_id": str(identifier), **UPDATE, "shift_seconds": 7200}
        with patch.object(self.reminders.conn, "commit", side_effect=lost_ack):
            failed = await self.invoke("update_reminder", args, dispatcher=dispatcher)
        self.assertEqual((failed.error["code"], failed.side_effect), ("REMINDER_WRITE_UNCERTAIN", "uncertain"))
        self.assertNotIn("provider detail", failed.to_json())
        self.assertTrue((await self.invoke("update_reminder", args, dispatcher=dispatcher)).replayed)
        blocked = await self.invoke("update_reminder", {**args, "shift_seconds": 3600}, dispatcher=dispatcher)
        self.assertEqual(blocked.error["code"], "UNCONFIRMED_ACTION")
        self.assertEqual(as_utc(self.get_row(identifier).remind_at_utc), self.scheduled + timedelta(hours=2))
        with patch("src.Cogs.Reminder.get_cursor", side_effect=OperationalError("Query failed")):
            failed = await self.invoke("delete_reminder", {"reminder_id": str(identifier)})
        self.assertEqual((failed.error["code"], failed.side_effect), ("REMINDER_STORAGE_ERROR", "none"))
        self.assertEqual(self.get_row(identifier).id, identifier)
