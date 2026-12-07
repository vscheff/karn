import asyncio
from dataclasses import replace
from datetime import timedelta
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from mysql.connector.aio import connect

from src.memory import MemoryAccess, MemoryOperationError, MemoryService, iso_utc, utc_now
from src.memory_store import MemoryStore


@unittest.skipUnless(os.getenv("KARN_TEST_MYSQL_PORT"), "disposable MariaDB integration port not configured")
class MemoryDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = "karn_memory_test_" + uuid4().hex[:16]
        self.options = {"host": "127.0.0.1", "port": int(os.environ["KARN_TEST_MYSQL_PORT"]),
                        "user": os.environ.get("KARN_TEST_MYSQL_USER", "root"),
                        "password": os.environ["KARN_TEST_MYSQL_PASSWORD"],
                        "charset": "utf8mb4", "autocommit": True, "connection_timeout": 4, "ssl_disabled": True}
        async with await connect(**self.options) as conn:
            async with await conn.cursor() as cursor:
                await cursor.execute(f"CREATE DATABASE `{self.database}`")
        self.addAsyncCleanup(self.drop_database)
        self.store = MemoryStore(self.open_database, namespace=self.database)
        self.service = MemoryService(self.store)
        self.dm = MemoryAccess(11, None, 71, 51)
        self.guild = MemoryAccess(11, 21, 31, 52, (31, 32), True, True)
        self.other = MemoryAccess(12, 21, 32, 53, (31, 32), True, True)
        self.foreign_guild = MemoryAccess(11, 22, 33, 54, (33,), True, True)
        self.owner = replace(self.dm, application_owner=True)

    async def open_database(self):
        return await connect(database=self.database, **self.options)

    async def drop_database(self):
        async with await connect(**self.options) as conn:
            async with await conn.cursor() as cursor:
                await cursor.execute(f"DROP DATABASE `{self.database}`")

    async def sql(self, statement, args=None):
        async with await self.open_database() as conn:
            async with await conn.cursor(buffered=True) as cursor:
                await cursor.execute(statement, args)
                return await cursor.fetchall() if cursor.with_rows else None

    async def save(self, access, content, scope="user", **options):
        plan = await self.service.prepare(access, "save", scope=scope, content=content, direct=True, **options)
        return await self.service.apply(access, plan)

    async def test_additive_migration_and_persistence_across_store_instances(self):
        dump = Path("setup/discord.sql").read_text(encoding="utf-8").splitlines(keepends=True)
        async with await self.open_database() as conn:
            async with await conn.cursor(buffered=True) as cursor:
                # The first dump line is a MariaDB CLI directive.
                await cursor.execute("".join(dump[1:]))
                while await cursor.nextset():
                    pass
        await self.sql("INSERT INTO Genesis (channel_id, content) VALUES (%s, %s)", (31, "keep the existing context"))
        await self.store.initialize()
        saved, created = await self.save(self.dm, "Prefer Python, 日本語, and 🎲.")
        self.assertTrue(created)
        reopened = MemoryStore(self.open_database, namespace=self.database)
        await reopened.initialize()
        recovered = await MemoryService(reopened).get(replace(self.dm, message_id=100), saved["memory_id"])
        self.assertEqual(recovered.content, "Prefer Python, 日本語, and 🎲.")
        self.assertEqual(await self.sql("SELECT content FROM Genesis WHERE channel_id = 31"), [("keep the existing context",)])
        self.assertEqual(await self.sql("SELECT created_by, source_message_id FROM Memories"), [(11, 51)])

    async def test_runtime_connection_factory_uses_local_database_configuration(self):
        config = {key: self.options[key] for key in ("user", "password", "host", "port")}
        config["database"] = self.database
        with patch.dict("src.memory_store.SQL_CONN_PARAMS", config, clear=True):
            self.store = MemoryStore(namespace=self.database)
            self.service = MemoryService(self.store)
            await self.store.initialize()
            saved, created = await self.save(self.dm, "Store via the configured database connection.")
            self.assertTrue(created)
            self.assertEqual((await self.service.get(self.dm, saved["memory_id"])).owner_id, self.dm.user_id)

    async def test_genesis_order_upgrade_preserves_existing_rows_and_orders_new_additions(self):
        await self.sql("CREATE TABLE Genesis (channel_id bigint NOT NULL, content varchar(4096) NOT NULL) "
                       "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        insert = "INSERT INTO Genesis (channel_id, content) VALUES (%s, %s)"
        select = "SELECT content FROM Genesis WHERE channel_id = %s ORDER BY context_id"
        legacy = ["Give short answers.\nUse plain text.", "End with a dice 🎲"]
        for content in legacy:
            await self.sql(insert, (31, content))
        await self.sql(insert, (32, "Other channel context"))

        await self.sql(Path("setup/migrations/002_genesis_order.sql").read_text(encoding="utf-8"))
        for channel_id, content in ((31, "Write in two sentences."), (32, "Use pipe delimiters."), (31, "Begin with Ready.")):
            await self.sql(insert, (channel_id, content))

        channel_context = await self.sql(select, (31,))
        self.assertCountEqual(channel_context[:2], [(content,) for content in legacy])
        self.assertEqual(channel_context[2:], [("Write in two sentences.",), ("Begin with Ready.",)])
        self.assertEqual(await self.sql(select, (32,)), [("Other channel context",), ("Use pipe delimiters.",)])

    async def test_private_guild_save_deduplicates_without_revealing_private_metadata(self):
        await self.store.initialize()
        origin = replace(self.guild, public_sources=(), manage_channel=False, manage_guild=False)
        draft = "I use Vim for personal projects."
        saved, created = await self.save(origin, draft, disclosure="private")
        duplicate, repeated = await self.save(self.foreign_guild, draft, disclosure="private")
        self.assertTrue(created)
        self.assertFalse(repeated)
        self.assertEqual(saved, duplicate)
        self.assertEqual(saved, {"scope": "user", "disclosure": "private", "saved": True})
        self.assertFalse(await self.service.listing(origin, scope="user"))
        row, = await self.service.listing(self.dm, scope="user")
        self.assertEqual((row.content, row.source_guild_id), (draft, origin.guild_id))
        with self.assertRaisesRegex(MemoryOperationError, "unavailable"):
            await self.service.get(origin, str(row.id))
        with self.assertRaisesRegex(MemoryOperationError, "DM-origin"):
            await self.service.prepare(self.dm, "update", value=str(row.id), expected_revision=row.revision,
                                       disclosure="public")

    async def test_sql_filters_ownership_audience_provenance_and_counts_before_paging(self):
        await self.store.initialize()
        own_dm, _ = await self.save(self.dm, "Private Python", disclosure="private")
        visible, _ = await self.save(self.guild, "Public Python")
        guild_user, _ = await self.save(self.guild, "Personal server Python", disclosure="guild")
        local, _ = await self.save(self.guild, "Channel Python", scope="channel")
        guild, _ = await self.save(self.guild, "Guild Python", scope="guild")
        public, _ = await self.save(self.owner, "Global Python", scope="global")
        await self.save(replace(self.dm, user_id=12, channel_id=72), "Another private Python", disclosure="private")

        rows = await self.service.listing(self.guild, query="python", limit=2)
        self.assertEqual(len(rows), 3)  # Two requested rows plus one eligible look-ahead.
        self.assertEqual([str(row.id) for row in rows], [public["memory_id"], guild["memory_id"], local["memory_id"]])
        tail = await self.service.listing(self.guild, query="PYTHON", limit=3, offset=3)
        self.assertEqual([str(row.id) for row in tail], [guild_user["memory_id"], visible["memory_id"]])
        self.assertEqual([row.content for row in await self.service.listing(self.foreign_guild, query="python")],
                         ["Global Python", "Public Python"])
        self.assertEqual([row.content for row in await self.service.listing(self.other, query="python")],
                         ["Global Python", "Guild Python"])
        self.assertEqual([row.content for row in await self.service.listing(self.dm, scope="user")],
                         ["Public Python", "Private Python"])
        for access, hidden in ((self.guild, own_dm), (self.other, own_dm), (self.other, local),
                               (self.foreign_guild, guild_user), (replace(self.guild, public_sources=(32,)), guild)):
            with self.subTest(access=access, scope=hidden["scope"]):
                with self.assertRaisesRegex(MemoryOperationError, "unavailable"):
                    await self.service.get(access, hidden["memory_id"])
        self.assertFalse(await self.service.listing(self.other, query="Private"))

    async def test_literal_keyword_search_expiry_quota_and_concurrent_creation(self):
        await self.store.initialize()
        with patch.dict("src.memory_store.STORAGE_LIMITS", user=2):
            duplicate = await asyncio.gather(*(self.save(self.dm, "I use Python 100% of the time.") for _ in range(6)))
            self.assertEqual(sum(created for _, created in duplicate), 1)
            self.assertEqual(len({row["memory_id"] for row, _ in duplicate}), 1)
            competing = await asyncio.gather(self.save(self.dm, "Second A"), self.save(self.dm, "Second B"),
                                             return_exceptions=True)
            self.assertEqual(sum(isinstance(outcome, MemoryOperationError) and outcome.code == "MEMORY_LIMIT_REACHED"
                                 for outcome in competing), 1)
            self.assertEqual(len(await self.service.listing(self.dm)), 2)
            self.assertEqual(len(await self.service.listing(self.dm, query="python 100%")), 1)
            self.assertFalse(await self.service.listing(self.dm, query="%_"))
            self.assertFalse(await self.service.listing(self.dm, query="' OR 1=1"))

            first_id = duplicate[0][0]["memory_id"]
            await self.sql("UPDATE Memories SET expires_at = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND WHERE id = %s", (int(first_id),))
            with self.assertRaises(MemoryOperationError):
                await self.service.get(self.dm, first_id)
            self.assertEqual(len(await self.service.listing(self.dm)), 1)
            replacement, created = await self.save(self.dm, "I use Python 100% of the time.")
            self.assertTrue(created)
            self.assertNotEqual(replacement["memory_id"], first_id)
            self.assertEqual(await self.sql("SELECT id FROM Memories WHERE id = %s", (int(first_id),)), [])

    async def test_ranked_recall_prefers_keyword_overlap_and_pages_only_visible_memories(self):
        await self.store.initialize()
        python = "I prefer Python for personal programming projects"
        go = "I use Go for work programming"
        postgres = "I prefer PostgreSQL for new database projects"
        for content in (python, go, postgres):
            await self.save(self.guild, content)
        await self.save(self.dm, "My private Python programming preferences", disclosure="private")
        await self.save(self.other, "Someone else's Python programming preferences")

        query = "What do you remember about my Python programming preferences?"
        self.assertFalse(await self.service.listing(self.foreign_guild, scope="user", query="programming preferences"))
        ranked = await self.service.listing(self.foreign_guild, scope="user", query=query, ranked=True)
        self.assertEqual([row.content for row in ranked], [python, go])
        first = await self.service.listing(self.foreign_guild, scope="user", limit=1)
        tail = await self.service.listing(self.foreign_guild, scope="user", limit=2, offset=1)
        self.assertEqual([row.content for row in first], [postgres, go])
        self.assertEqual([row.content for row in tail], [go, python])

    async def test_revision_edits_deletion_and_atomic_concurrency(self):
        await self.store.initialize()
        saved, _ = await self.save(self.dm, "Favorite tool is Ruby.",
                                   expires_at=iso_utc(utc_now() + timedelta(days=3)))
        value = saved["memory_id"]
        prior = await self.service.get(self.dm, value)
        with self.assertRaises(MemoryOperationError):
            await self.service.prepare(self.dm, "update", value=value, expected_revision=1, content="unapplied",
                                       expires_at="2000-01-01T12:00:00Z", direct=True)
        self.assertEqual(await self.service.get(self.dm, value), prior)
        first = await self.service.prepare(self.dm, "update", value=value, expected_revision=1, content="Python", direct=True)
        second = await self.service.prepare(self.dm, "update", value=value, expected_revision=1, content="Rust", direct=True)
        updates = await asyncio.gather(self.service.apply(self.dm, first), self.service.apply(self.dm, second),
                                        return_exceptions=True)
        self.assertEqual(sum(isinstance(result, MemoryOperationError) and result.code == "MEMORY_STATE_CHANGED"
                             for result in updates), 1)
        current = await self.service.get(self.dm, value)
        self.assertEqual((current.id, current.created_at, current.revision, current.expires_at),
                         (prior.id, prior.created_at, 2, prior.expires_at))
        removal = await self.service.prepare(self.dm, "delete", value=value, expected_revision=2)
        edit = await self.service.prepare(self.dm, "update", value=value, expected_revision=2, disclosure="public",
                                          clear_expiration=True)
        result = await asyncio.gather(self.service.apply(self.dm, removal), self.service.apply(self.dm, edit), return_exceptions=True)
        self.assertEqual(sum(isinstance(item, MemoryOperationError) and item.code == "MEMORY_STATE_CHANGED" for item in result), 1)
        if isinstance(result[0], MemoryOperationError):
            new = await self.service.get(self.guild, value)
            self.assertEqual((new.disclosure, new.expires_at, new.revision), ("public", None, 3))
            latest = await self.service.prepare(self.dm, "delete", value=value, expected_revision=3)
            await self.service.apply(self.dm, latest)
        self.assertEqual(await self.sql("SELECT id FROM Memories WHERE id = %s", (int(value),)), [])
        with self.assertRaises(MemoryOperationError):
            await self.service.apply(self.dm, edit)
