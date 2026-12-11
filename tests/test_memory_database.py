import asyncio
from dataclasses import replace
from datetime import timedelta
from json import loads
import os
from pathlib import Path
from struct import pack
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from mysql.connector.aio import connect

from src.memory import MemoryAccess, MemoryOperationError, MemoryService, iso_utc, utc_now
from src.memory_embeddings import EmbeddingSettings, EmbeddingUsage, MemoryEmbeddings, pack_vector
from src.memory_maintenance import MemoryMaintenance, MemoryMaintenanceSettings
from src.memory_maintenance_store import MAINTENANCE_MIGRATION, MemoryMaintenanceStore
from src.memory_store import MIGRATION, MemoryStore
from tests.test_memory_embeddings import embedding_response
from tests.test_memory_maintenance import model_reply, proposal, retire, update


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

    def use_embeddings(self, provider, settings=EmbeddingSettings(dimensions=2)):
        sdk = SimpleNamespace(embeddings=SimpleNamespace(create=provider))
        self.service.embeddings = MemoryEmbeddings(self.store, sdk, settings)
        return self.service.embeddings

    @staticmethod
    def provider_vectors(**request):
        same_direction = [1] + [0] * (request["dimensions"] - 1)
        return embedding_response(enumerate([same_direction] * len(request["input"])), model=request["model"])

    async def install_maintenance(self):
        await self.store.initialize()
        async with await self.open_database() as conn, await conn.cursor(buffered=True) as cursor:
            await cursor.execute(MAINTENANCE_MIGRATION.read_text(encoding="utf-8"))
            while await cursor.nextset():
                pass

    def maintenance(self, request, *, store=None, **options):
        store = store or MemoryMaintenanceStore(self.store.cursor)
        client = SimpleNamespace(request_memory_maintenance=request)
        return MemoryMaintenance(store, client, MemoryMaintenanceSettings(**options), EmbeddingSettings(dimensions=2))

    async def test_maintenance_requires_only_the_additive_migration(self):
        await self.store.initialize()
        request = AsyncMock()
        report = await self.maintenance(request, enabled=True).run()
        self.assertEqual(report.status, "MAINTENANCE_SCHEMA_REQUIRED")
        request.assert_not_awaited()
        saved, created = await self.save(self.dm, "Ordinary memory without a maintenance schema.")
        self.assertTrue(created)
        before = await self.service.get(self.dm, saved["memory_id"])
        await self.install_maintenance()
        await self.install_maintenance()
        self.assertEqual(await self.service.get(self.dm, saved["memory_id"]), before)

    async def test_manual_maintenance_partitions_and_proposals_are_read_only(self):
        await self.install_maintenance()
        embedding = AsyncMock(side_effect=self.provider_vectors)
        self.use_embeddings(embedding)
        saved = {}
        expires = iso_utc(utc_now() + timedelta(days=1))
        for access, name, scope, options in (
            (self.dm, "Public project.", "user", {}),
            (self.guild, "Public project paraphrase.", "user", {}),
            (self.dm, "Private fixture.", "user", {"disclosure": "private"}),
            (self.guild, "Guild-disclosed personal fixture.", "user", {"disclosure": "guild"}),
            (replace(self.guild, channel_id=32), "Different guild source.", "user", {"disclosure": "guild"}),
            (self.foreign_guild, "Different guild disclosure.", "user", {"disclosure": "guild"}),
            (self.dm, "Fixed retention.", "user", {"expires_at": expires}),
            (self.dm, "Same fixed retention.", "user", {"expires_at": expires}),
            (self.dm, "Expired fixture.", "user", {}),
            (self.other, "Other owner fixture.", "user", {}),
            (self.guild, "Channel fixture.", "channel", {}),
            (self.guild, "Guild fixture.", "guild", {}),
            (self.owner, "Global fixture.", "global", {}),
        ):
            data, _ = await self.save(access, name, scope=scope, **options)
            saved[name] = int(data["memory_id"])
        await self.sql("UPDATE Memories SET expires_at = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND WHERE id = %s",
                       (saved["Expired fixture."],))
        await self.sql("UPDATE Memories SET embedding_model = 'older-model' WHERE id = %s",
                       (saved["Public project paraphrase."],))
        embedding.reset_mock()
        original = await self.sql("SELECT * FROM Memories ORDER BY id")
        credentials = {"user": f"karn_review_{uuid4().hex[:12]}", "password": uuid4().hex}
        identity = credentials["user"], "127.0.0.1"
        await self.sql("CREATE USER %s@%s IDENTIFIED BY %s", (*identity, credentials["password"]))
        self.addAsyncCleanup(self.sql, "DROP USER %s@%s", identity)
        await self.sql(f"GRANT SELECT ON {self.database}.Memories TO %s@%s", identity)
        await self.sql(f"GRANT SELECT, INSERT, UPDATE ON {self.database}.MemoryMaintenanceLease TO %s@%s", identity)

        async def diagnostic_connection():
            return await connect(database=self.database, **{**self.options, **credentials})

        store = MemoryMaintenanceStore(MemoryStore(diagnostic_connection).cursor)
        first, second = (saved[name] for name in ("Public project.", "Public project paraphrase."))
        valid = model_reply(proposal(retire(str(second), covered_by=(str(first),))))
        malicious = model_reply(proposal(update(str(saved["Other owner fixture."]))))
        provider = AsyncMock(side_effect=[valid, malicious, model_reply("invalid json"), OSError("masked error"), model_reply()])
        maintenance = self.maintenance(provider, store=store)
        for denied_group in (
            (first, saved["Private fixture."]),
            (first, saved["Guild-disclosed personal fixture."]),
            (saved["Guild-disclosed personal fixture."], saved["Different guild source."]),
            (saved["Guild-disclosed personal fixture."], saved["Different guild disclosure."]),
            (first, saved["Fixed retention."]),
            *((saved[name],) for name in ("Expired fixture.", "Other owner fixture.", "Channel fixture.", "Guild fixture.", "Global fixture.")),
        ):
            with self.subTest(denied_group=denied_group):
                rejected = await maintenance.run(owner_id=11, memory_ids=denied_group)
                self.assertEqual(rejected.status, "invalid_selection")
        provider.assert_not_awaited()
        for outcome in ("current", "unknown_memory_id", "malformed_json", "provider_error"):
            with self.subTest(outcome=outcome):
                report = await maintenance.run(owner_id=11, memory_ids=(first, second))
                analysis, = report.analyses
                self.assertEqual(analysis["status"], outcome)
                self.assertEqual([int(row["memory_id"]) for row in analysis["candidates"]], [first, second])
                self.assertEqual(await self.sql("SELECT * FROM Memories ORDER BY id"), original)
        allowed_expiry = (saved["Fixed retention."], saved["Same fixed retention."])
        report = await maintenance.run(owner_id=11, memory_ids=allowed_expiry)
        self.assertEqual(report.analyses[0]["status"], "current")
        provider.side_effect = None
        provider.return_value = model_reply()
        report = await maintenance.run(owner_id=11)
        candidate_ids = {tuple(int(row["memory_id"]) for row in item["candidates"]) for item in report.analyses}
        self.assertEqual(candidate_ids, {allowed_expiry, (first, second), (saved["Private fixture."],),
                                        (saved["Guild-disclosed personal fixture."],), (saved["Different guild source."],),
                                        (saved["Different guild disclosure."],)})
        self.assertTrue(all(item["selection"] == "full_partition" for item in report.analyses))
        self.assertEqual(await self.sql("SELECT * FROM Memories ORDER BY id"), original)
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceReviews"))
        embedding.assert_not_awaited()

    async def test_full_partition_progress_tracks_membership_revisions_and_actionable_proposals(self):
        await self.install_maintenance()
        embedding = AsyncMock(side_effect=self.provider_vectors)
        self.use_embeddings(embedding)
        initial, _ = await self.save(self.dm, "The user's backup project uses PostgreSQL.")
        value = int(initial["memory_id"])
        request = AsyncMock(return_value=model_reply(proposal(update(str(value), content="The user backs up PostgreSQL."))))
        maintenance = self.maintenance(request, enabled=True, max_groups=1)
        original = await self.sql("SELECT * FROM Memories ORDER BY id")
        report = await maintenance.run()
        self.assertEqual((report.counts["reviews_recorded"], report.counts["actionable"]), (1, 1))
        self.assertEqual(report.counts["full_partition_requests"], 1)
        state = await self.sql("SELECT memory_id, reviewed_revision, group_fingerprint, actionable FROM MemoryMaintenanceReviews")
        self.assertEqual((state[0][0], state[0][1], state[0][3]), (value, 1, True))
        self.assertEqual(await self.sql("SELECT * FROM Memories ORDER BY id"), original)

        reopened = self.maintenance(request, enabled=True, max_groups=1)
        report = await reopened.run()
        self.assertEqual(report.outcomes, {"unchanged": 1})
        request.assert_awaited_once()
        review_rows = await self.sql("SELECT * FROM MemoryMaintenanceReviews")
        manual = await reopened.run(owner_id=11)
        self.assertEqual(manual.analyses[0]["selection"], "full_partition")
        self.assertEqual(await self.sql("SELECT * FROM MemoryMaintenanceReviews"), review_rows)
        self.assertEqual(request.await_count, 2)
        neighbor, _ = await self.save(self.dm, "The PostgreSQL backup project also verifies restores.")
        report = await reopened.run()
        self.assertEqual(report.counts["reviews_recorded"], 1)
        group = loads(request.await_args.kwargs["content"])["memories"]
        self.assertEqual({row["memory_id"] for row in group}, {str(value), neighbor["memory_id"]})
        self.assertNotEqual(await self.sql("SELECT group_fingerprint FROM MemoryMaintenanceReviews WHERE memory_id = %s", (value,)),
                            [(state[0][2],)])
        request.reset_mock()
        await reopened.run()
        request.assert_not_awaited()

        plan = await self.service.prepare(self.dm, "update", value=str(value), expected_revision=1,
                                          content="The backup project now supports separate PostgreSQL clusters.")
        await self.service.apply(self.dm, plan)
        request.return_value = model_reply()
        report = await reopened.run()
        self.assertEqual(report.counts["reviews_recorded"], 1)
        self.assertEqual(await self.sql("SELECT revision FROM Memories WHERE id = %s", (value,)), [(2,)])
        analyzed = [row["revision"] for row in loads(request.await_args.kwargs["content"])["memories"]
                    if row["memory_id"] == str(value)]
        self.assertEqual(analyzed, [2])

        third, _ = await self.save(self.dm, "Independent third fact.")
        self.assertEqual((await reopened.run()).counts["reviews_recorded"], 1)
        plan = await self.service.prepare(self.dm, "delete", value=neighbor["memory_id"], expected_revision=1, direct=True)
        await self.service.apply(self.dm, plan)
        self.assertEqual((await reopened.run()).counts["reviews_recorded"], 1)
        self.assertEqual([row["memory_id"] for row in loads(request.await_args.kwargs["content"])["memories"]],
                         [str(value), third["memory_id"]])

        await self.sql("UPDATE Memories SET expires_at = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND WHERE id = %s", (third["memory_id"],))
        before = await self.sql("SELECT * FROM Memories ORDER BY id")
        self.assertEqual((await reopened.run()).counts["reviews_recorded"], 1)
        self.assertEqual([row["memory_id"] for row in loads(request.await_args.kwargs["content"])["memories"]], [str(value)])
        request.reset_mock()
        self.assertEqual((await reopened.run()).outcomes, {"unchanged": 1})
        request.assert_not_awaited()
        self.assertEqual(await self.sql("SELECT * FROM Memories ORDER BY id"), before)

    async def test_prior_semantic_review_uses_a_distinct_fingerprint_for_the_same_ids(self):
        await self.install_maintenance()
        self.use_embeddings(AsyncMock(side_effect=self.provider_vectors))
        for text in ("First related fact.", "Second related fact."):
            await self.save(self.dm, text)
        request = AsyncMock(return_value=model_reply())
        maintenance = self.maintenance(request, enabled=True, max_groups=1, max_full_partition_size=1)
        initial = await maintenance.run()
        self.assertEqual((initial.counts["reviews_recorded"], initial.counts["full_partition_requests"]), (1, 0))
        self.assertEqual((await maintenance.run()).outcomes["unchanged"], 2)
        request.assert_awaited_once()
        maintenance.settings = replace(maintenance.settings, max_full_partition_size=2)
        full = await maintenance.run()
        self.assertEqual((full.counts["reviews_recorded"], full.counts["full_partition_requests"]), (1, 1))
        self.assertEqual([len(loads(call.kwargs["content"])["memories"]) for call in request.await_args_list], [2, 2])

    async def test_scheduled_maintenance_validates_freshness_after_edits_and_deletes(self):
        await self.install_maintenance()
        for operation in ("update", "delete"):
            with self.subTest(operation=operation):
                access = replace(self.dm, user_id=11 if operation == "update" else 14)
                saved, _ = await self.save(access, f"A background review before a live {operation}.")
                value = saved["memory_id"]
                options = {"content": "The newer user-authored state."} if operation == "update" else {}
                change = await self.service.prepare(access, operation, value=value, expected_revision=1, **options)

                async def change_in_flight(**request):
                    await self.service.apply(access, change)
                    return model_reply(proposal(update(value)))

                request = AsyncMock(side_effect=change_in_flight)
                maintenance = self.maintenance(request, enabled=True, max_groups=1)
                with patch.object(maintenance.store, "owners", new=AsyncMock(return_value=[access.user_id])):
                    result = await maintenance.run()
                self.assertEqual(result.outcomes["stale"], 1)
                state = await self.sql("SELECT reviewed_revision, group_fingerprint FROM MemoryMaintenanceReviews WHERE memory_id = %s",
                                       (value,))
                self.assertEqual(state, [(None, None)] if operation == "update" else [])
                row = await self.sql("SELECT content, revision FROM Memories WHERE id = %s", (value,))
                self.assertEqual(row, [("The newer user-authored state.", 2)] if operation == "update" else [])
        request = AsyncMock(return_value=model_reply())
        report = await self.maintenance(request, enabled=True).run()
        self.assertEqual(report.counts["reviews_recorded"], 1)
        request.assert_awaited_once()

    async def test_lease_coordinates_processes_and_cancelled_work_remains_due(self):
        await self.install_maintenance()
        first, _ = await self.save(self.dm, "A memory waiting for maintenance.")
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def wait(**request):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        scheduled = self.maintenance(AsyncMock(side_effect=wait), enabled=True)
        request = AsyncMock(return_value=model_reply())
        manual = self.maintenance(request)
        task = asyncio.create_task(scheduled.run())
        try:
            await asyncio.wait_for(entered.wait(), 3)
            busy = await manual.run(owner_id=11)
            self.assertEqual(busy.status, "busy")
            request.assert_not_awaited()
            await asyncio.wait_for(self.save(self.other, "A normal save while the reviewer is waiting."), 3)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(cancelled.is_set())
        self.assertEqual(await self.sql("SELECT run_id, expires_at FROM MemoryMaintenanceLease"), [(None, None)])
        self.assertEqual(await self.sql("SELECT reviewed_revision FROM MemoryMaintenanceReviews"), [(None,)])
        result = await manual.run(owner_id=11, memory_ids=(int(first["memory_id"]),))
        self.assertEqual(result.analyses[0]["status"], "current")
        self.assertEqual(await self.sql("SELECT reviewed_revision FROM MemoryMaintenanceReviews"), [(None,)])
        scheduled = self.maintenance(request, enabled=True)
        await scheduled.run()
        self.assertEqual(await self.sql("SELECT reviewed_revision FROM MemoryMaintenanceReviews WHERE memory_id = %s",
                                        (first["memory_id"],)), [(1,)])

    async def test_review_commit_checks_revisions_after_the_final_inventory_read(self):
        await self.install_maintenance()
        saved, _ = await self.save(self.dm, "An initial preference.")
        value = saved["memory_id"]
        plan = await self.service.prepare(self.dm, "update", value=value, expected_revision=1, content="A corrected preference.")
        store = MemoryMaintenanceStore(self.store.cursor)
        reviewed = store.reviewed

        async def revise_before_commit(*args, **kwargs):
            await self.service.apply(self.dm, plan)
            return await reviewed(*args, **kwargs)

        request = AsyncMock(return_value=model_reply(proposal(update(value))))
        maintenance = self.maintenance(request, store=store, enabled=True)
        with patch.object(store, "reviewed", side_effect=revise_before_commit):
            report = await maintenance.run()
        self.assertEqual(report.outcomes["stale"], 1)
        self.assertEqual(await self.sql("SELECT reviewed_at, group_fingerprint FROM MemoryMaintenanceReviews"), [(None, None)])
        self.assertEqual(await self.sql("SELECT content, revision FROM Memories"), [("A corrected preference.", 2)])

    async def test_full_partition_rejects_a_new_member_during_inference_or_at_review_commit(self):
        await self.install_maintenance()
        for phase, access in (("inference", self.dm), ("commit", replace(self.dm, user_id=17))):
            with self.subTest(phase=phase):
                initial, _ = await self.save(access, f"Review begins before {phase} change.")
                store = MemoryMaintenanceStore(self.store.cursor)
                reviewed = store.reviewed

                async def respond(**request):
                    if phase == "inference":
                        await self.save(access, "New member during inference.")
                    return model_reply()

                async def record(*args, **kwargs):
                    if phase == "commit":
                        await self.save(access, "New member after the final inventory read.")
                    return await reviewed(*args, **kwargs)

                provider = AsyncMock(side_effect=respond)
                maintenance = self.maintenance(provider, store=store, enabled=True, max_groups=1)
                with patch.object(store, "owners", new=AsyncMock(return_value=[access.user_id])), \
                        patch.object(store, "reviewed", side_effect=record):
                    result = await maintenance.run()
                self.assertEqual(result.outcomes["stale"], 1)
                self.assertEqual(await self.sql("SELECT group_fingerprint FROM MemoryMaintenanceReviews WHERE memory_id = %s",
                                                (initial["memory_id"],)), [(None,)])
                provider.side_effect = None
                provider.return_value = model_reply()
                with patch.object(store, "owners", new=AsyncMock(return_value=[access.user_id])):
                    result = await maintenance.run()
                self.assertEqual(result.counts["reviews_recorded"], 1)
                self.assertEqual(len(loads(provider.await_args.kwargs["content"])["memories"]), 2)

    async def test_scheduled_maintenance_rotates_owners_even_when_a_review_fails(self):
        await self.install_maintenance()
        for access, content in ((self.dm, "Older owner."), (self.dm, "Another first-owner memory."),
                                (self.other, "Second owner."), (replace(self.dm, user_id=13), "Third owner.")):
            await self.save(access, content)
        provider = AsyncMock(side_effect=[model_reply("invalid json"), model_reply(), model_reply(), model_reply()])
        maintenance = self.maintenance(provider, enabled=True, max_groups=1)
        for outcome in ("malformed_json", "valid", "valid", "valid"):
            self.assertEqual((await maintenance.run()).outcomes[outcome], 1)
        actual = [loads(call.kwargs["content"])["memories"][0]["content"] for call in provider.await_args_list]
        self.assertEqual(actual, ["Older owner.", "Second owner.", "Third owner.", "Older owner."])

    async def test_embedding_migration_preserves_legacy_rows_and_backfill_resumes_after_restart(self):
        # The old schema represents a restored backup made before embeddings existed.
        await self.sql(MIGRATION.read_text(encoding="utf-8"))
        saved, _ = await self.save(self.dm, "The user prefers Linux Mint.", disclosure="private")
        other, _ = await self.save(self.guild, "Guild board game nights are Fridays.", scope="guild")
        edit = await self.service.prepare(self.dm, "update", value=saved["memory_id"], expected_revision=1,
                                          expires_at=iso_utc(utc_now() + timedelta(days=1)), direct=True)
        await self.service.apply(self.dm, edit)
        before = await self.service.get(self.dm, saved["memory_id"])
        provider = AsyncMock(side_effect=self.provider_vectors)
        self.use_embeddings(provider)
        await self.store.initialize()
        await self.store.initialize()
        provider.assert_not_awaited()
        self.assertEqual(await self.sql("SELECT embedding, embedding_model FROM Memories ORDER BY id"), [(None, None)] * 2)
        self.assertEqual(await self.service.get(self.dm, saved["memory_id"]), before)

        self.assertEqual((await self.service.embeddings.backfill(limit=1)).stored, 1)
        self.store = MemoryStore(self.open_database, namespace=self.database)
        await self.store.initialize()
        self.service = MemoryService(self.store)
        self.use_embeddings(provider)
        self.assertEqual((await self.service.embeddings.backfill(limit=1)).stored, 1)
        self.assertEqual([call.kwargs["input"] for call in provider.await_args_list], [[before.content], ["Guild board game nights are Fridays."]])
        self.assertEqual(await self.service.get(self.dm, saved["memory_id"]), before)
        self.assertEqual(await self.sql("SELECT id, revision, embedding_model, embedding_dimensions, "
                                        "embedding_fingerprint = fingerprint FROM Memories ORDER BY id"),
                         [(int(saved["memory_id"]), 2, "text-embedding-3-small", 2, 1),
                          (int(other["memory_id"]), 1, "text-embedding-3-small", 2, 1)])

    async def test_legacy_database_without_alter_permission_stays_usable_until_migrated(self):
        await self.sql(MIGRATION.read_text(encoding="utf-8"))
        credentials = {"user": f"karn_runtime_{uuid4().hex[:12]}", "password": uuid4().hex}
        identity = credentials["user"], "127.0.0.1"
        await self.sql("CREATE USER %s@%s IDENTIFIED BY %s", (*identity, credentials["password"]))
        self.addAsyncCleanup(self.sql, "DROP USER %s@%s", identity)
        await self.sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{self.database}`.* TO %s@%s", identity)

        async def restricted_connection():
            return await connect(database=self.database, **{**self.options, **credentials})

        runtime_store = MemoryStore(restricted_connection, namespace=self.database)
        with self.assertLogs("discord.karn.memory", level="WARNING"):
            await runtime_store.initialize()
        self.assertFalse(runtime_store.has_embeddings)
        self.service = MemoryService(runtime_store)
        provider = AsyncMock(side_effect=self.provider_vectors)
        self.service.embeddings = MemoryEmbeddings(runtime_store, SimpleNamespace(embeddings=SimpleNamespace(create=provider)),
                                                   EmbeddingSettings(dimensions=2))
        saved, _ = await self.save(self.dm, "A retained preference for Rust.")
        hits = await self.service.listing(self.dm, ranked=True, query="Rust")
        self.assertEqual([str(row.id) for row in hits], [saved["memory_id"]])
        provider.assert_not_awaited()

        await self.store.initialize()
        await runtime_store.initialize()
        self.assertTrue(runtime_store.has_embeddings)
        self.assertEqual((await self.service.embeddings.backfill()).stored, 1)

    async def test_embedding_sync_reuses_duplicates_and_metadata_edits_and_keeps_failed_writes(self):
        await self.store.initialize()
        provider = AsyncMock(side_effect=self.provider_vectors)
        self.use_embeddings(provider)
        saved, created = await self.save(self.dm, "  Python is my favorite.\r\n日本語  ")
        value = saved["memory_id"]
        self.assertTrue(created)
        self.assertEqual(provider.await_args.kwargs["input"], ["Python is my favorite.\n日本語"])
        original = await self.sql("SELECT embedding, embedding_fingerprint, fingerprint FROM Memories")
        self.assertEqual(original[0][0], pack_vector([1, 0], 2))
        self.assertEqual(original[0][1], original[0][2])
        duplicate, created = await self.save(self.dm, "Python is my favorite.\n日本語")
        self.assertFalse(created)
        self.assertEqual(duplicate["memory_id"], value)
        metadata = await self.service.prepare(self.dm, "update", value=value, expected_revision=1, disclosure="private",
                                              expires_at=iso_utc(utc_now() + timedelta(days=1)))
        await self.service.apply(self.dm, metadata)
        self.assertEqual(await self.sql("SELECT embedding, embedding_fingerprint, fingerprint FROM Memories"), original)
        self.assertEqual(provider.await_count, 1)

        provider.side_effect = TimeoutError
        plan = await self.service.prepare(self.dm, "update", value=value, expected_revision=2, content="Prefer Rust now.")
        updated, changed = await self.service.apply(self.dm, plan)
        self.assertEqual((updated["revision"], changed), (3, True))
        another, created = await self.save(self.dm, "Prefer Vim for editing.")
        self.assertTrue(created)
        self.assertEqual(await self.sql("SELECT id, embedding, embedding_model, embedding_dimensions, embedding_fingerprint "
                                        "FROM Memories ORDER BY id"),
                         [(int(value), None, None, None, None), (int(another["memory_id"]), None, None, None, None)])
        self.assertEqual([row.content for row in await self.service.listing(self.dm, query="Rust")], ["Prefer Rust now."])

    async def test_disabled_index_and_short_deadline_leave_work_for_backfill(self):
        await self.store.initialize()
        provider = AsyncMock(side_effect=self.provider_vectors)
        index = self.use_embeddings(provider)
        saved, _ = await self.save(self.dm, "Prefers Rust.")
        value = saved["memory_id"]
        provider.reset_mock()
        index.settings = replace(index.settings, enabled=False)
        await index.backfill()
        self.assertEqual([row.content for row in await self.service.listing(self.dm, query="Rust", ranked=True)], ["Prefers Rust."])
        self.assertEqual(await self.sql("SELECT embedding FROM Memories"), [(pack_vector([1, 0], 2),)])
        plan = await self.service.prepare(self.dm, "update", value=value, expected_revision=1, content="Prefers Python.")
        await self.service.apply(self.dm, plan)
        self.assertEqual(await self.sql("SELECT embedding FROM Memories"), [(None,)])
        index.settings = replace(index.settings, enabled=True)
        plan = await self.service.prepare(self.dm, "save", scope="user", content="Prefers Vim.")
        change, created = await self.service.apply(self.dm, plan, embedding_deadline=monotonic() + 1)
        self.assertTrue(created)
        provider.assert_not_awaited()
        self.assertIsNone((await self.service.get(self.dm, change["memory_id"])).expires_at)
        self.assertEqual((await index.backfill()).stored, 2)

    async def test_late_embedding_cannot_follow_an_update_or_recreate_a_deleted_row(self):
        await self.store.initialize()
        for delete in (False, True):
            with self.subTest(delete=delete):
                started, release = asyncio.Event(), asyncio.Event()
                pending = f"A delayed revision, delete={delete}."

                async def provide(**request):
                    if request["input"] == [pending]:
                        started.set()
                        await release.wait()
                        return embedding_response([(0, [0, 1])])
                    return self.provider_vectors(**request)

                self.use_embeddings(AsyncMock(side_effect=provide))
                saved, _ = await self.save(self.dm, f"An indexed revision, delete={delete}.")
                value = saved["memory_id"]
                usage = EmbeddingUsage()
                plan = await self.service.prepare(self.dm, "update", value=value, expected_revision=1, content=pending)
                work = asyncio.create_task(self.service.apply(self.dm, plan, embedding_usage=usage))
                try:
                    await asyncio.wait_for(started.wait(), timeout=1)
                    self.assertEqual(await self.sql("SELECT revision, embedding FROM Memories WHERE id = %s", (value,)), [(2, None)])
                    if delete:
                        next_plan = await self.service.prepare(self.dm, "delete", value=value, expected_revision=2)
                    else:
                        next_plan = await self.service.prepare(self.dm, "update", value=value, expected_revision=2, content="Current.")
                    await self.service.apply(self.dm, next_plan)
                finally:
                    release.set()
                    await work
                self.assertEqual((usage.stored, usage.skipped_writes), (0, 1))
                expected = [] if delete else [("Current.", 3, pack_vector([1, 0], 2))]
                self.assertEqual(await self.sql("SELECT content, revision, embedding FROM Memories WHERE id = %s", (value,)), expected)

    async def test_backfill_repairs_corrupt_and_incompatible_vectors_and_skips_expired_rows(self):
        await self.store.initialize()
        saved, _ = await self.save(self.dm, "The user works with Go.")
        expired, _ = await self.save(self.dm, "No longer active.")
        await self.sql("UPDATE Memories SET expires_at = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND WHERE id = %s", (expired["memory_id"],))
        provider = AsyncMock(side_effect=self.provider_vectors)
        index = self.use_embeddings(provider)
        self.assertEqual((await index.backfill()).stored, 1)
        value = saved["memory_id"]
        await self.sql("UPDATE Memories SET embedding = %s WHERE id = %s", (pack("<2f", float("nan"), 1), value))
        self.assertEqual((await index.backfill()).stored, 1)
        await self.sql("UPDATE Memories SET embedding_fingerprint = %s WHERE id = %s", (b"x" * 32, value))
        self.assertEqual((await index.backfill()).stored, 1)
        index.settings = replace(index.settings, dimensions=3)
        self.assertEqual((await index.backfill()).stored, 1)
        index.settings = replace(index.settings, model="text-embedding-3-large")
        self.assertEqual((await index.backfill()).stored, 1)
        self.assertEqual(await self.sql("SELECT embedding_model, embedding_dimensions, OCTET_LENGTH(embedding) FROM Memories WHERE id = %s",
                                        (value,)), [("text-embedding-3-large", 3, 12)])
        self.assertEqual(await self.sql("SELECT embedding FROM Memories WHERE id = %s", (expired["memory_id"],)), [(None,)])
        self.assertTrue(all(call.kwargs["input"] == ["The user works with Go."] for call in provider.await_args_list))

    async def test_backfill_keeps_progress_after_failed_rows_and_respects_limits(self):
        await self.store.initialize()
        for content in ("Bad row", "Second row", "Third row", "Fourth row"):
            await self.save(self.dm, content)

        def provide(**request):
            return embedding_response((index, [1, 0]) for index, content in enumerate(request["input"]) if content != "Bad row")

        provider = AsyncMock(side_effect=provide)
        index = self.use_embeddings(provider)
        self.assertIsNone(await index.backfill(seconds=0))
        self.assertEqual(await self.sql("SELECT COUNT(*) FROM Memories WHERE embedding IS NOT NULL"), [(0,)])
        first = await index.backfill(limit=2)
        second = await index.backfill(limit=2)
        wrap = await index.backfill(limit=2)
        third = await index.backfill(limit=2)
        self.assertEqual(wrap.inputs, 0)
        self.assertEqual((first.inputs, second.inputs, third.inputs), (2, 2, 1))
        self.assertEqual((first.stored, second.stored, third.stored), (1, 2, 0))
        self.assertEqual(await self.sql("SELECT content FROM Memories WHERE embedding IS NULL"), [("Bad row",)])
        self.assertGreater(index.next_backfill, monotonic())
        self.assertIsNone(await index.backfill(limit=2))
        self.assertEqual(provider.await_count, 3)

    async def test_hybrid_search_keeps_literal_matches_and_pages_conceptual_matches(self):
        await self.store.initialize()
        linux = "The user prefers Linux Mint."
        audit = "The user uses ISO-27001 for audits."
        missing = "The user collects ZX-81 hardware."
        unrelated = "The user collects fountain pens."

        def provide(**request):
            values = {audit: [0, 1], unrelated: [-1, 0]}
            return embedding_response((index, values.get(text, [1, 0])) for index, text in enumerate(request["input"]))

        await self.save(self.dm, missing)
        provider = AsyncMock(side_effect=provide)
        index = self.use_embeddings(provider)
        for content in (linux, audit, unrelated):
            await self.save(self.dm, content)
        provider.reset_mock()
        self.assertFalse(await self.service.listing(self.dm, query="desktop operating systems"))
        provider.assert_not_awaited()
        metrics = {}
        found = await self.service.listing(self.dm, query="desktop operating systems", ranked=True, metrics=metrics)
        self.assertEqual([row.content for row in found], [linux])
        self.assertEqual(metrics, {"retrieval": "hybrid", "semantic_candidates": 3})
        usage = EmbeddingUsage()
        query = "ISO-27001 operating systems"
        first = await self.service.listing(self.dm, query=query, ranked=True, limit=1, embedding_usage=usage)
        tail = await self.service.listing(self.dm, query=query, ranked=True, limit=1, offset=1, embedding_usage=usage)
        self.assertEqual([row.content for row in first], [audit, linux])
        self.assertEqual([row.content for row in tail], [linux])
        self.assertEqual((usage.requests, usage.cache_hits), (1, 1))
        found = await self.service.listing(self.dm, query="ZX-81", ranked=True)
        self.assertEqual([row.content for row in found], [missing, linux])

        provider.side_effect = TimeoutError
        found = await self.service.listing(self.dm, query="ISO-27001 Linux", ranked=True, metrics=metrics)
        self.assertEqual([row.content for row in found], [audit, linux])
        self.assertEqual(metrics["retrieval"], "lexical")
        index.settings = replace(index.settings, model="text-embedding-3-large")
        provider.reset_mock()
        found = await self.service.listing(self.dm, query="Linux", ranked=True)
        self.assertEqual([row.content for row in found], [linux])
        provider.assert_not_awaited()

    async def test_semantic_candidates_respect_audience_expiry_and_live_source_recheck(self):
        await self.store.initialize()
        provider = AsyncMock(side_effect=self.provider_vectors)
        self.use_embeddings(provider)
        saved = {}
        for access, name, scope, disclosure in (
            (self.guild, "Personal portable", "user", None),
            (self.guild, "Personal guild only", "user", "guild"),
            (self.guild, "Origin channel", "channel", None),
            (self.guild, "Origin guild", "guild", None),
            (self.owner, "Application rules", "global", None),
            (self.dm, "Private owner", "user", "private"),
            (self.other, "Different user", "user", None),
            (self.other, "Neighboring channel", "channel", None),
            (self.foreign_guild, "Other guild", "guild", None),
            (self.guild, "Expired preference", "user", None),
        ):
            entry, _ = await self.save(access, name, scope=scope, disclosure=disclosure)
            saved[name] = int(entry["memory_id"])
        await self.sql("UPDATE Memories SET expires_at = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND WHERE id = %s",
                       (saved["Expired preference"],))
        expected = ["Application rules", "Origin guild", "Origin channel", "Personal guild only", "Personal portable"]
        vectors = await self.store.semantic_vectors(self.guild.audiences(), "text-embedding-3-small", 2)
        self.assertEqual({row["id"] for row in vectors}, {saved[name] for name in expected})

        query, metrics = "desktop recommendations", {}
        rows = await self.service.listing(self.guild, query=query, ranked=True, metrics=metrics)
        self.assertEqual([row.content for row in rows], expected)
        self.assertEqual(metrics["semantic_candidates"], len(expected))
        page = await self.service.listing(self.guild, query=query, ranked=True, limit=1, offset=4)
        self.assertEqual([row.content for row in page], ["Personal portable"])
        self.assertFalse(await self.service.listing(self.guild, query=query, ranked=True, offset=5))

        dm = await self.service.listing(self.dm, query=query, ranked=True, scope="user")
        self.assertEqual([row.content for row in dm], ["Private owner", "Personal portable"])
        recheck = AsyncMock(return_value=replace(self.guild, public_sources=(32,)))
        refreshed = await self.service.listing(self.guild, query=query, ranked=True, refresh_access=recheck)
        self.assertEqual([row.content for row in refreshed], ["Application rules", "Origin channel", "Personal portable"])
        recheck.assert_awaited_once()
        for other, hidden in ((self.guild, "Private owner"), (self.guild, "Other guild"), (self.other, "Origin channel")):
            with self.subTest(hidden=hidden), self.assertRaises(MemoryOperationError):
                await self.service.get(other, str(saved[hidden]))

        # The automatic path uses the same SQL audiences and refreshes them before scoring the batch.
        provider.reset_mock()
        metrics = {}
        queries = [query, "Personal portable"]
        rankings = await self.service.context_search(self.guild, queries, usage=EmbeddingUsage(), deadline=monotonic() + 3,
                                                     refresh_access=recheck, metrics=metrics)
        self.assertEqual([row.content for row in rankings[0]], ["Application rules", "Origin channel", "Personal portable"])
        self.assertEqual(rankings[1][0].content, "Personal portable")
        self.assertEqual((metrics["authorized_candidates"], metrics["semantic_candidates"]), (3, 3))
        provider.assert_awaited_once()
        self.assertEqual(provider.await_args.kwargs["input"], queries)
        self.assertTrue(await self.service.context_is_current(self.guild, rankings[0]))
        self.assertFalse(await self.service.context_is_current(self.other, rankings[0]))

        provider.side_effect = TimeoutError
        usage = EmbeddingUsage()
        rankings = await self.service.context_search(self.guild, ["Private", "Foreign", "Application rules"], usage=usage,
                                                     deadline=monotonic() + 3, refresh_access=recheck, metrics={})
        self.assertEqual([[row.content for row in rank] for rank in rankings], [[], [], ["Application rules"]])
        provider.side_effect = self.provider_vectors
        recovered = await self.service.listing(self.guild, query="Application rules", ranked=True, embedding_usage=usage,
                                               refresh_access=recheck)
        self.assertEqual([row.content for row in recovered], ["Application rules", "Origin channel", "Personal portable"])
        self.assertEqual(usage.requests, 2)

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
