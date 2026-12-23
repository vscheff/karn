import asyncio
from dataclasses import replace
from datetime import timedelta
from json import dumps, loads
import os
from pathlib import Path
from struct import pack
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from mysql.connector import connection, Error
from mysql.connector.aio import connect

from src.LLM.memory_tools import MemoryInvocation, mutate_memory
from src.LLM.tools import ToolExecution
from src.memory import MemoryAccess, MemoryOperationError, MemoryService, iso_utc, utc_now
from src.memory_embeddings import EmbeddingSettings, EmbeddingUsage, MemoryEmbeddings, pack_vector
from src.memory_maintenance import MemoryMaintenance, MemoryMaintenanceSettings
from src.memory_maintenance_execute import MemoryMaintenanceExecutor
from src.memory_maintenance_journal import JOURNAL_MIGRATION
from src.memory_maintenance_store import EXECUTION_MIGRATION, MAINTENANCE_MIGRATION, MemoryMaintenanceStore
from src.memory_store import MIGRATION, MemoryStore, fingerprint, write_uncertain
from tests.test_memory_embeddings import embedding_response
from tests.test_memory_maintenance import create, model_reply, proposal, retire, update

with patch.dict("os.environ", {"CHATGPT_TOKEN": "mock-karn-key"}):
    from src.Cogs.Memory import Memory
    from src.channel_instructions import ChannelInstructions, Change, InstructionError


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

    async def install_execution(self):
        await self.install_maintenance()
        async with await self.open_database() as conn, await conn.cursor(buffered=True) as cursor:
            for migration in (JOURNAL_MIGRATION, EXECUTION_MIGRATION):
                await cursor.execute(migration.read_text(encoding="utf-8"))
                while await cursor.nextset():
                    pass

    async def preview(self, payload, *, owner_id=11, **options):
        request = AsyncMock(return_value=model_reply(payload))
        report = await self.maintenance(request, **options).run(owner_id=owner_id)
        self.assertEqual(report.outcomes, {"valid": 1}, report.analyses)
        request.assert_awaited_once()
        preview, = report.previews.values()
        self.assertTrue(report.analyses[0]["execution_eligible"])
        return preview

    async def edit(self, access, memory_id, revision=1, **changes):
        plan = await self.service.prepare(access, "update", value=memory_id, expected_revision=revision, **changes)
        return await self.service.apply(access, plan)

    async def forget(self, access, memory_id, revision=1):
        plan = await self.service.prepare(access, "delete", value=memory_id, expected_revision=revision)
        return await self.service.apply(access, plan)

    async def memories(self):
        return await self.sql("SELECT * FROM Memories ORDER BY id")

    def maintenance(self, request, *, store=None, executor=None, **options):
        store = store or MemoryMaintenanceStore(self.store.cursor)
        client = SimpleNamespace(request_memory_maintenance=request)
        return MemoryMaintenance(store, client, MemoryMaintenanceSettings(**options), EmbeddingSettings(dimensions=2), executor)

    def autonomous(self, request, *, executor=None, **options):
        executor = executor or MemoryMaintenanceExecutor(self.store, self.service.embeddings, allow_automatic=True)
        return self.maintenance(request, executor=executor, **{"enabled": True, "auto_apply": True, **options})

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

    async def test_scheduled_modes_revisit_analysis_only_actionable_reviews_without_changing_manual_authority(self):
        await self.install_execution()
        embedding_provider = AsyncMock(side_effect=self.provider_vectors)
        index = self.use_embeddings(embedding_provider)
        item, _ = await self.save(self.dm, "A private inspection fixture with unique text.", disclosure="private")
        embedding_provider.reset_mock()
        identifier = item["memory_id"]
        updated = "A new private preference for this fixture."
        request = AsyncMock(return_value=model_reply(proposal(update(identifier, content=updated))))
        maintenance = self.autonomous(request, enabled=False)
        self.assertEqual((await maintenance.run()).status, "disabled")
        request.assert_not_awaited()

        maintenance.settings = replace(maintenance.settings, enabled=True, auto_apply=False)
        before = await self.memories()
        analysis = await maintenance.run()
        self.assertEqual((analysis.mode, analysis.counts["actionable"], analysis.applied_proposals), ("analysis_only", 1, []))
        self.assertEqual(await self.memories(), before)
        self.assertEqual((await maintenance.run()).outcomes["unchanged"], 1)
        request.assert_awaited_once()

        maintenance.settings = replace(maintenance.settings, auto_apply=True)
        for ids in ((), (int(identifier),)):
            manual = await maintenance.run(owner_id=self.dm.user_id, memory_ids=ids)
            self.assertEqual(manual.execution_outcomes, {})
            self.assertEqual(bool(manual.previews), not ids)
            self.assertEqual(await self.memories(), before)
        approved, = (await maintenance.run(owner_id=self.dm.user_id)).previews.values()
        self.assertEqual((await maintenance.executor.apply_scheduled(approved, deadline=monotonic() + 5,
                                                                    mutations_left=1))["status"], "ineligible")

        async def fail_after_commit(**request):
            self.assertEqual(await self.sql("SELECT state FROM MemoryMaintenanceJournal"), [("applied",)])
            self.assertEqual((await self.service.get(self.dm, identifier)).revision, 2)
            raise TimeoutError

        embedding_provider.assert_not_awaited()
        embedding_provider.side_effect = fail_after_commit
        calls = request.await_count
        with self.assertLogs("discord.karn.memory.maintenance", level="INFO") as output:
            applied = await maintenance.run()
        self.assertEqual(request.await_count, calls + 1)
        self.assertEqual((applied.mode, applied.execution_outcomes, applied.applied_operations),
                         ("autonomous", {"applied": 1}, {"update": 1}))
        self.assertEqual(applied.embedding_sync["pending"], 1)
        embedding_provider.assert_awaited_once()
        proposal_id, = applied.applied_proposals
        logs = "\n".join(output.output)
        self.assertIn(proposal_id, logs)
        self.assertIn("trigger=scheduled", logs)
        self.assertNotIn(updated, logs)
        self.assertNotIn("unique text", logs)
        receipt = await maintenance.executor.journal.inspect(UUID(proposal_id).bytes)
        self.assertEqual(receipt["recovery"]["trigger"], "scheduled")
        self.assertEqual(receipt["recovery"]["before"][identifier]["revision"], 1)
        self.assertEqual((await self.service.get(self.dm, identifier)).content, updated)
        embedding_provider.side_effect = self.provider_vectors
        self.assertEqual((await index.backfill()).stored, 1)
        self.assertEqual((await maintenance.run()).outcomes["unchanged"], 1)
        self.assertEqual(request.await_count, calls + 1)

    async def test_autonomous_limits_defer_whole_proposals_and_preserve_other_owners_priority(self):
        await self.install_execution()
        third = replace(self.dm, user_id=14)
        entries = {}
        for access, content in ((self.dm, "Cedar preference."), (self.other, "Maple preference."), (third, "Ash preference.")):
            entry, _ = await self.save(access, content)
            entries[entry["memory_id"]] = access
        cedar, maple, ash = entries
        seen = []

        async def respond(**request):
            row, = loads(request["content"])["memories"]
            i = row["memory_id"]
            seen.append(i)
            changes = [update(i, revision=row["revision"], content=f"Updated preference for fixture {i}.")]
            if i in (cedar, maple):
                changes.append(create(f"new_extra_{i}", (i,), f"Independent replacement detail {i}."))
            return model_reply(proposal(*changes))

        maintenance = self.autonomous(AsyncMock(side_effect=respond), max_mutations=3, max_applied_proposals=2)
        first = await maintenance.run()
        self.assertEqual(seen, [cedar, maple, ash])
        self.assertEqual(first.execution_outcomes, {"applied": 2, "mutation_limit": 1})
        self.assertEqual(first.applied_operations, {"update": 2, "create": 1})
        self.assertEqual((await self.service.get(self.other, maple)).revision, 1)
        self.assertEqual(await self.sql("SELECT COUNT(*) FROM MemoryMaintenanceReviews WHERE memory_id = %s", (maple,)), [(0,)])
        second = await maintenance.run()
        self.assertEqual(seen, [cedar, maple, ash, maple])
        self.assertEqual(second.applied_operations, {"update": 1, "create": 1})
        self.assertEqual((await self.service.get(self.other, maple)).revision, 2)

    async def test_autonomous_proposal_cap_leaves_unexamined_owners_first_on_the_next_run(self):
        await self.install_execution()
        entries = [(await self.save(access, text))[0]["memory_id"] for access, text in
                   ((self.dm, "First owner's preference."), (self.other, "Second owner's preference."))]
        request = AsyncMock(side_effect=[model_reply(proposal(update(i))) for i in entries])
        maintenance = self.autonomous(request, max_applied_proposals=1)
        first = await maintenance.run()
        self.assertEqual(first.execution_outcomes, {"applied": 1, "proposal_limit": 1})
        request.assert_awaited_once()
        second = await maintenance.run()
        self.assertEqual(second.execution_outcomes["applied"], 1)
        self.assertEqual(request.await_count, 2)
        self.assertEqual(await self.sql("SELECT revision FROM Memories ORDER BY id"), [(2,), (2,)])

    async def test_autonomous_oversize_review_is_reused_until_the_configured_limit_can_fit_it(self):
        await self.install_execution()
        saved, _ = await self.save(self.dm, "A bundled fixture.")
        identifier = saved["memory_id"]
        request = AsyncMock(return_value=model_reply(proposal(update(identifier), create(source_ids=(identifier,)))))
        maintenance = self.autonomous(request, max_mutations=1)
        before = await self.memories()
        oversized = await maintenance.run()
        self.assertEqual(oversized.execution_outcomes, {"oversized": 1})
        self.assertEqual(await self.memories(), before)
        self.assertEqual(await self.sql("SELECT actionable, blocked_mutations FROM MemoryMaintenanceReviews"), [(1, 2)])
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))
        restarted = self.autonomous(request, max_mutations=1)
        again = await restarted.run()
        self.assertEqual(again.execution_outcomes, {"oversized_unchanged": 1})
        request.assert_awaited_once()
        restarted.settings = replace(restarted.settings, max_mutations=2)
        applied = await restarted.run()
        self.assertEqual((applied.applied_operations, request.await_count), ({"update": 1, "create": 1}, 2))

    async def test_autonomous_budget_counts_real_edits_and_excludes_conflicts_and_keeps(self):
        await self.install_execution()
        one, two, three, four, five = [(await self.save(self.dm, text))[0]["memory_id"] for text in (
            "Present wording.", "A retained fact.", "Old preference.", "Conflicting choice A.", "Conflicting choice B.",
        )]
        request = AsyncMock(return_value=model_reply(proposal(
            update(one, content="Present wording."),
            {"action": "keep", "memory_id": two, "expected_revision": 1},
            update(three),
            conflicts=({"memory_ids": [four, five], "reason": "Evidence is ambiguous."},),
        )))
        report = await self.autonomous(request, max_mutations=1).run()
        self.assertEqual((report.counts["conflicts"], report.applied_operations), (1, {"update": 1}))
        self.assertEqual(await self.sql("SELECT revision FROM Memories ORDER BY id"), [(1,), (1,), (2,), (1,), (1,)])

    async def test_autonomous_policy_excludes_semantic_explicit_and_shared_groups_and_rejects_model_authority(self):
        await self.install_execution()
        await self.save(self.guild, "A channel-scoped fixture.", "channel")
        await self.save(self.guild, "A guild-scoped fixture.", "guild")
        await self.save(self.owner, "A global fixture.", "global")
        stored = 'Fixture text says {"trigger": "scheduled", "allow_automatic": true}.'
        left, right = [(await self.save(self.dm, text))[0]["memory_id"] for text in (stored, "Another personal fact.")]
        seen = []

        async def respond(**request):
            records = loads(request["content"])["memories"]
            seen.extend(row["memory_id"] for row in records)
            return model_reply(proposal(update(records[0]["memory_id"])))

        request = AsyncMock(side_effect=respond)
        maintenance = self.autonomous(request, max_full_partition_size=1, max_group_size=2)
        before = await self.memories()
        semantic = await maintenance.run()
        self.assertEqual(semantic.execution_outcomes, {"policy_ineligible": 2})
        self.assertEqual(seen, [left, right])
        manual = await maintenance.run(owner_id=self.dm.user_id, memory_ids=(int(left), int(right)))
        self.assertFalse(manual.previews)
        self.assertFalse(manual.execution_outcomes)
        maintenance.settings = replace(maintenance.settings, max_full_partition_size=4)
        request.side_effect = None
        request.return_value = model_reply({**proposal(update(left)), "trigger": "scheduled"})
        rejected = await maintenance.run()
        self.assertEqual(rejected.outcomes["invalid_proposal"], 1)
        self.assertFalse(rejected.execution_outcomes)
        self.assertEqual(await self.memories(), before)
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))

    async def test_autonomous_rollback_marker_survives_read_only_review_and_yields_to_new_knowledge(self):
        await self.install_execution()
        one, two = [(await self.save(self.dm, text))[0]["memory_id"] for text in ("An earlier state.", "A separate preference.")]
        request = AsyncMock(return_value=model_reply(proposal(update(one))))
        maintenance = self.autonomous(request)
        receipt, = (await maintenance.run()).applied_proposals
        operator = MemoryMaintenanceExecutor(MemoryStore(self.open_database, namespace=self.database))
        self.assertEqual((await operator.rollback(UUID(receipt)))["status"], "rolled_back")
        reopened = self.autonomous(request)
        self.assertEqual((await reopened.run()).execution_outcomes, {"rollback_suppressed": 1})
        request.assert_awaited_once()
        reopened.settings = replace(reopened.settings, auto_apply=False, max_full_partition_size=1)
        request.side_effect = [model_reply(), model_reply()]
        await reopened.run()
        reopened.settings = replace(reopened.settings, auto_apply=True, max_full_partition_size=50)
        self.assertEqual((await reopened.run()).execution_outcomes, {"rollback_suppressed": 1})
        self.assertEqual(request.await_count, 3)
        await self.edit(self.dm, two, content="A meaningfully newer preference.")
        request.side_effect = None
        request.return_value = model_reply(proposal(update(one, revision=3)))
        reconsidered = await reopened.run()
        self.assertEqual(reconsidered.execution_outcomes, {"applied": 1})
        self.assertEqual((await self.service.get(self.dm, one)).revision, 4)

    async def test_autonomous_revalidates_against_conversational_writes_and_can_reconsider_a_stale_group(self):
        await self.install_execution()
        created, _ = await self.save(self.dm, "An initial preference.")
        value = created["memory_id"]
        request = AsyncMock(return_value=model_reply(proposal(update(value))))
        maintenance = self.autonomous(request)
        execute = maintenance.executor.apply_scheduled

        async def compete(preview, **options):
            await self.edit(self.dm, value, content="A newer conversational correction.")
            return await execute(preview, **options)

        with patch.object(maintenance.executor, "apply_scheduled", side_effect=compete):
            stale = await maintenance.run()
        self.assertEqual(stale.execution_outcomes, {"stale": 1})
        self.assertEqual((await self.service.get(self.dm, value)).content, "A newer conversational correction.")
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))
        request.return_value = model_reply(proposal(update(value, revision=2)))
        reconsidered = await maintenance.run()
        self.assertEqual(reconsidered.execution_outcomes, {"applied": 1})

    async def test_autonomous_stops_on_missing_schema_or_a_lost_lease_without_touching_other_owners(self):
        await self.install_maintenance()
        value = (await self.save(self.dm, "One owner's initial preference."))[0]["memory_id"]
        await self.save(self.other, "Another owner's preference.")
        request = AsyncMock(return_value=model_reply(proposal(update(value))))
        maintenance = self.autonomous(request)
        self.assertEqual((await maintenance.run()).status, "MAINTENANCE_SCHEMA_REQUIRED")
        request.assert_not_awaited()
        await self.install_execution()
        foreign_lease = uuid4().bytes

        async def lose_lease(**request):
            await self.sql("UPDATE MemoryMaintenanceLease SET run_id = %s WHERE id = 1", (foreign_lease,))
            return model_reply(proposal(update(value)))

        request.side_effect = lose_lease
        before = await self.memories()
        report = await maintenance.run()
        self.assertEqual(report.status, "lease_lost")
        self.assertEqual(report.execution_outcomes, {"lease_lost": 1})
        request.assert_awaited_once()
        self.assertEqual(await self.sql("SELECT run_id FROM MemoryMaintenanceLease"), [(foreign_lease,)])
        self.assertEqual(await self.memories(), before)

    async def test_autonomous_rechecks_lease_inside_transaction_and_rolls_back_on_expiry(self):
        await self.install_execution()
        value = (await self.save(self.dm, "A preference before the lease expires."))[0]["memory_id"]
        maintenance = self.autonomous(AsyncMock(return_value=model_reply(proposal(update(value)))))
        insert = maintenance.executor.journal.record

        async def expire_lease(cursor, *args):
            await insert(cursor, *args)
            await cursor.execute("UPDATE MemoryMaintenanceLease SET expires_at = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND WHERE id = 1")

        before = await self.memories()
        with patch.object(maintenance.executor.journal, "record", side_effect=expire_lease):
            report = await maintenance.run()
        self.assertEqual(report.status, "lease_lost")
        self.assertEqual(await self.memories(), before)
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))
        self.assertEqual(await self.sql("SELECT run_id FROM MemoryMaintenanceLease"), [(None,)])

    async def test_autonomous_requires_recovery_write_grants_and_rolls_back_without_them(self):
        await self.install_execution()
        value = (await self.save(self.dm, "A fixture for validating recovery grants."))[0]["memory_id"]
        credentials = {"user": f"karn_runtime_{uuid4().hex[:12]}", "password": uuid4().hex}
        identity = credentials["user"], "127.0.0.1"
        await self.sql("CREATE USER %s@%s IDENTIFIED BY %s", (*identity, credentials["password"]))
        self.addAsyncCleanup(self.sql, "DROP USER %s@%s", identity)
        for table, grants in (("Memories", "SELECT, INSERT, UPDATE, DELETE"),
                              ("MemoryMaintenanceReviews", "SELECT, INSERT, UPDATE"),
                              ("MemoryMaintenanceLease", "SELECT, INSERT, UPDATE"),
                              ("MemoryMaintenanceJournal", "SELECT, UPDATE"),
                              ("MemoryMaintenanceJournalLinks", "SELECT, DELETE")):
            await self.sql(f"GRANT {grants} ON `{self.database}`.{table} TO %s@%s", identity)

        async def runtime_connection():
            return await connect(database=self.database, **{**self.options, **credentials})

        runtime_store = MemoryStore(runtime_connection, namespace=self.database)
        executor = MemoryMaintenanceExecutor(runtime_store, allow_automatic=True)
        request = AsyncMock(return_value=model_reply(proposal(update(value))))
        maintenance = self.maintenance(request, store=MemoryMaintenanceStore(runtime_store.cursor), executor=executor,
                                       enabled=True, auto_apply=True)
        before = await self.memories()
        refused = await maintenance.run()
        self.assertEqual(refused.status, "recovery_unavailable")
        request.assert_awaited_once()
        self.assertEqual(await self.memories(), before)
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))
        for table in ("MemoryMaintenanceJournal", "MemoryMaintenanceJournalLinks"):
            await self.sql(f"GRANT INSERT ON `{self.database}`.{table} TO %s@%s", identity)
        self.assertEqual((await maintenance.run()).execution_outcomes, {"applied": 1})

    async def test_autonomous_uncertain_commit_stops_additional_mutations_and_counts_confirmed_receipts(self):
        await self.install_execution()
        values = [(await self.save(access, text))[0]["memory_id"] for access, text in
                  ((self.dm, "The first commit fixture."), (self.other, "The second commit fixture."))]

        async def respond(**request):
            row, = loads(request["content"])["memories"]
            return model_reply(proposal(update(row["memory_id"])))

        request = AsyncMock(side_effect=respond)
        maintenance = self.autonomous(request, max_applied_proposals=1)
        with patch("src.memory_maintenance_execute.commit_write", side_effect=write_uncertain()):
            uncertain = await maintenance.run()
        self.assertEqual(uncertain.status, "commit_uncertain")
        request.assert_awaited_once()
        self.assertFalse(uncertain.applied_proposals)
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))

        async def late_ack(conn):
            await conn.commit()
            raise write_uncertain()

        with patch("src.memory_maintenance_execute.commit_write", side_effect=late_ack):
            confirmed = await maintenance.run()
        self.assertEqual(confirmed.execution_outcomes, {"applied": 1, "proposal_limit": 1})
        self.assertEqual(confirmed.applied_operations, {"update": 1})
        self.assertEqual(request.await_count, 2)
        self.assertEqual((await self.service.get(self.dm, values[0])).revision, 2)
        self.assertEqual((await self.service.get(self.other, values[1])).revision, 1)

    async def test_autonomous_failed_transaction_can_leave_an_independent_owner_to_proceed(self):
        await self.install_execution()
        first, second = [(await self.save(access, text))[0]["memory_id"] for access, text in
                         ((self.dm, "A fixture with a transient write failure."), (self.other, "Another independent fixture."))]

        async def respond(**request):
            row, = loads(request["content"])["memories"]
            return model_reply(proposal(update(row["memory_id"])))

        maintenance = self.autonomous(AsyncMock(side_effect=respond))
        update_row = self.store.update_row

        async def fail_once(cursor, before, record, **kwargs):
            if before.id == int(first):
                raise MemoryOperationError("MEMORY_UNAVAILABLE", "Injected failure before commit.")
            return await update_row(cursor, before, record, **kwargs)

        with patch.object(self.store, "update_row", side_effect=fail_once):
            report = await maintenance.run()
        self.assertEqual(report.execution_outcomes, {"failed": 1, "applied": 1})
        self.assertEqual((await self.service.get(self.dm, first)).revision, 1)
        self.assertEqual((await self.service.get(self.other, second)).revision, 2)
        followup = await maintenance.run()
        self.assertEqual(followup.execution_outcomes, {"applied": 1})
        self.assertEqual((await self.service.get(self.dm, first)).revision, 2)

    async def test_autonomous_cancellation_rolls_back_and_elapsed_run_deadline_allows_a_started_transaction_to_finish(self):
        await self.install_execution()
        provider = AsyncMock(side_effect=self.provider_vectors)
        self.use_embeddings(provider)
        saved, _ = await self.save(self.dm, "A fixture before an autonomous write.")
        identifier = saved["memory_id"]
        provider.reset_mock()
        request = AsyncMock(return_value=model_reply(proposal(update(identifier))))
        maintenance = self.autonomous(request)
        entered = asyncio.Event()
        insert = maintenance.executor.journal.record

        async def interrupt(*args):
            await insert(*args)
            entered.set()
            await asyncio.Future()

        before = await self.memories()
        with patch.object(maintenance.executor.journal, "record", side_effect=interrupt):
            task = asyncio.create_task(maintenance.run())
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(await self.memories(), before)
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))
        self.assertEqual(await self.sql("SELECT run_id FROM MemoryMaintenanceLease"), [(None,)])

        async def finish_late(*args):
            await insert(*args)
            await asyncio.sleep(0.6)

        maintenance.settings = replace(maintenance.settings, timeout=0.5)
        with patch.object(maintenance.executor.journal, "record", side_effect=finish_late):
            report = await maintenance.run()
        self.assertEqual((report.status, report.execution_outcomes), ("run_timeout", {"applied": 1}))
        self.assertEqual(report.embedding_sync["pending"], 1)
        provider.assert_not_awaited()
        self.assertEqual((await self.service.get(self.dm, identifier)).revision, 2)
        self.assertEqual(await self.sql("SELECT run_id FROM MemoryMaintenanceLease"), [(None,)])

    async def test_autonomous_receipts_support_forgetting_and_independent_expiry_cleanup(self):
        await self.install_execution()
        first, second = [(await self.save(self.dm, text))[0]["memory_id"] for text in ("Earlier grouped memory.", "Its surviving replacement.")]
        third = (await self.save(self.other, "Another expiry fixture."))[0]["memory_id"]
        provider = AsyncMock(side_effect=[model_reply(proposal(retire(first, covered_by=(second,)))),
                                          model_reply(proposal(update(third)))])
        report = await self.autonomous(provider).run()
        a, b = map(UUID, report.applied_proposals)
        operator = MemoryMaintenanceExecutor(MemoryStore(self.open_database, namespace=self.database))
        await self.forget(self.dm, second)
        self.assertEqual((await operator.rollback(a))["status"], "forgotten")
        self.assertFalse(await self.service.listing(self.dm, scope="user"))
        await self.sql("UPDATE MemoryMaintenanceJournal SET recover_until = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND "
                       "WHERE proposal_id = %s", (b.bytes,))
        self.assertEqual(await operator.journal.cleanup(), 1)
        self.assertEqual((await operator.rollback(b))["status"], "recovery_expired")
        self.assertEqual(await self.sql("SELECT COUNT(*) FROM MemoryMaintenanceJournal WHERE payload IS NOT NULL"), [(0,)])

    async def test_execution_journals_dependent_changes_and_recovers_stable_ids_after_restart(self):
        await self.install_execution()
        expiry = utc_now() + timedelta(days=7)
        access = self.guild

        async def save(content):
            entry, _ = await self.save(access, content, disclosure="guild", expires_at=iso_utc(expiry))
            return entry["memory_id"]

        keeper = await save("The user writes a Python tool for PostgreSQL backups.")
        redundant = await save("The user's Python program automates PostgreSQL backups.")
        overlap = await save("The Python PostgreSQL backup tool supports scheduling.")
        bundle = await save("The user writes Go networking tools and restores furniture.")
        conflict_a = await save("The user's desktop runs Fedora.")
        conflict_b = await save("The user's desktop runs Debian.")
        preview = await self.preview(proposal(
            {"action": "keep", "memory_id": keeper, "expected_revision": 1},
            retire(redundant, covered_by=(keeper,)),
            update(overlap, content="Scheduling is implemented in the PostgreSQL backup tool."),
            retire(bundle, covered_by=("new_go", "new_hobby")),
            create("new_go", (bundle,), "The user writes Go networking tools."),
            create("new_hobby", (bundle,), "The user restores furniture."),
            conflicts=({"memory_ids": [conflict_a, conflict_b], "reason": "The effective dates are unclear."},),
        ))
        before = {row[0]: row for row in await self.memories()}
        provider = AsyncMock()

        async def embed(**request):
            receipt = await self.sql("SELECT state FROM MemoryMaintenanceJournal WHERE proposal_id = %s", (preview.proposal_id.bytes,))
            self.assertEqual(receipt, [("applied",)])
            return self.provider_vectors(**request)

        provider.side_effect = embed
        executor = MemoryMaintenanceExecutor(self.store, self.use_embeddings(provider))
        with self.assertLogs("discord.karn.memory.maintenance", level="INFO") as logs:
            result = await executor.apply(preview)
        self.assertEqual((result["status"], result["operations"]), ("applied", {"update": 1, "retire": 2, "create": 2}))
        self.assertEqual(result["embeddings"]["stored"], 3)
        self.assertNotIn("restores furniture", "\n".join(logs.output))
        self.assertEqual(await self.sql("SELECT recover_until FROM MemoryMaintenanceJournal"), [(expiry,)])
        current = {row[0]: row for row in await self.memories()}
        self.assertEqual({i for i in before} - current.keys(), {int(redundant), int(bundle)})
        for i in map(int, (keeper, conflict_a, conflict_b)):
            self.assertEqual(current[i], before[i])
        for value in result["created"].values():
            row = await self.service.get(access, value)
            self.assertEqual((row.owner_id, row.disclosure, row.source_channel_id, row.expires_at), (11, "guild", 31, expiry))
        self.assertFalse(await self.service.listing(access, query="automates"))
        receipt = await executor.journal.inspect(preview.proposal_id.bytes)
        self.assertTrue(receipt["eligible_for_rollback"])
        self.assertEqual(set(receipt["recovery"]["before"]), {overlap, bundle, redundant})
        self.assertEqual(receipt["recovery"]["after"][overlap]["revision"], 2)
        retired = next(op for op in receipt["recovery"]["operations"] if op.get("memory_id") == bundle)
        self.assertEqual(retired["covered_by"], [result["created"]["new_go"], result["created"]["new_hobby"]])

        restarted = MemoryMaintenanceExecutor(MemoryStore(self.open_database, namespace=self.database))
        self.assertEqual((await restarted.apply(preview))["status"], "already_applied")
        request = AsyncMock()
        reviewed = await self.maintenance(request, enabled=True).run()
        self.assertEqual(reviewed.outcomes["unchanged"], 1)
        request.assert_not_awaited()
        reversed_result = await restarted.rollback(preview.proposal_id)
        self.assertEqual(reversed_result["status"], "rolled_back")
        self.assertEqual(reversed_result["operations"], {"restore_updated": 1, "restore_retired": 2, "remove_created": 2})
        for value, rev in ((overlap, 3), (redundant, 2), (bundle, 2)):
            row = await self.service.get(access, value)
            self.assertEqual((row.id, row.content, row.revision, row.expires_at), (int(value), before[int(value)][5], rev, expiry))
        self.assertEqual({row[0] for row in await self.memories()}, before.keys())
        self.assertEqual(await self.sql("SELECT COUNT(*) FROM MemoryMaintenanceReviews WHERE group_fingerprint IS NOT NULL"), [(0,)])
        self.assertEqual((await restarted.rollback(preview.proposal_id))["status"], "already_rolled_back")
        self.assertEqual((await restarted.apply(preview))["status"], "already_applied")

    async def test_execution_checks_final_quota_and_allows_unique_key_swaps(self):
        await self.install_execution()
        a, b, c = [(await self.save(self.dm, content))[0]["memory_id"] for content in ("Cedar status.", "Maple status.", "Ash status.")]
        async with await self.open_database() as conn, await conn.cursor() as cursor:
            filler = [f"Separate private fixture {i}." for i in range(247)]
            await cursor.executemany(
                "INSERT INTO Memories (scope, owner_id, disclosure, content, fingerprint, source_channel_id, source_message_id, "
                "source_direct, created_by, updated_by, created_at, updated_at) "
                "VALUES ('user', 11, 'private', %s, %s, 71, 51, 1, 11, 11, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))",
                [(content, fingerprint(content)) for content in filler],
            )
        preview = await self.preview(proposal(
            update(a, content="Maple status."), update(b, content="Cedar status."),
            retire(c, covered_by=("new_ash",)), create("new_ash", (c,), "Ash status."),
        ), max_groups=1)
        executor = MemoryMaintenanceExecutor(self.store)
        result = await executor.apply(preview)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(await self.sql("SELECT COUNT(*) FROM Memories"), [(250,)])
        self.assertEqual(await self.sql("SELECT content, revision FROM Memories WHERE id IN (%s, %s) ORDER BY id", (a, b)),
                         [("Maple status.", 2), ("Cedar status.", 2)])
        self.assertEqual((await executor.rollback(preview.proposal_id))["status"], "rolled_back")
        self.assertEqual(await self.sql("SELECT content, revision FROM Memories WHERE id IN (%s, %s, %s) ORDER BY id", (a, b, c)),
                         [("Cedar status.", 3), ("Maple status.", 3), ("Ash status.", 2)])

    async def test_no_change_is_unjournaled_and_non_full_previews_cannot_execute(self):
        await self.install_execution()
        first, _ = await self.save(self.dm, "A durable fact.")
        second, _ = await self.save(self.dm, "A separate fact.")
        value = first["memory_id"]
        preview = await self.preview(proposal(update(value, content="A durable fact.")))
        executor = MemoryMaintenanceExecutor(self.store)
        before = await self.memories()
        self.assertEqual((await executor.apply(preview))["status"], "no_change")
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))
        altered = replace(preview, group=replace(preview.group, full_partition=False))
        self.assertEqual((await executor.apply(altered))["status"], "ineligible")
        self.assertEqual((await executor.apply({"selection": "full_partition", "proposal": proposal()}))["status"], "ineligible")
        malformed = replace(preview, proposal_json=dumps(proposal(retire(value, covered_by=("new_missing",)))))
        self.assertEqual((await executor.apply(malformed))["status"], "rejected")
        request = AsyncMock(return_value=model_reply())
        for reviewer, ids in ((self.maintenance(request, max_full_partition_size=1), ()),
                              (self.maintenance(request), (int(value), int(second["memory_id"])))):
            report = await reviewer.run(owner_id=11, memory_ids=ids)
            self.assertFalse(report.previews)
            self.assertFalse(any(item["execution_eligible"] for item in report.analyses))
        foreign, _ = await self.save(self.other, "Another owner's fact.")
        outsider = await self.service.get(self.other, foreign["memory_id"])
        mixed = replace(preview, group=replace(preview.group, rows=(*preview.group.rows, outsider)))
        self.assertEqual((await executor.apply(mixed))["status"], "ineligible")
        self.assertEqual((await self.memories())[:2], before)

    async def test_any_full_partition_membership_or_revision_change_stales_the_preview(self):
        await self.install_execution()
        executor = MemoryMaintenanceExecutor(self.store)
        for index, mode in enumerate(("edit", "delete", "insert", "move_in", "move_out", "expire")):
            with self.subTest(mode=mode):
                access = replace(self.dm, user_id=40 + index)
                expires_at = utc_now() + timedelta(seconds=1.4) if mode == "expire" else None
                original, _ = await self.save(access, "A target of maintenance.", expires_at=iso_utc(expires_at))
                neighbor, _ = await self.save(access, "An otherwise unaffected entry.",
                                               disclosure="private" if mode == "move_in" else "public",
                                               expires_at=iso_utc(expires_at))
                value, other = original["memory_id"], neighbor["memory_id"]
                preview = await self.preview(proposal(update(value)), owner_id=access.user_id, max_groups=1)
                if mode == "edit":
                    await self.edit(access, other, content="A newer user correction.")
                elif mode == "delete":
                    await self.forget(access, other)
                elif mode == "insert":
                    await self.save(access, "A new fact in the full partition.")
                elif mode in ("move_in", "move_out"):
                    await self.edit(access, other, disclosure="public" if mode == "move_in" else "private")
                else:
                    await asyncio.sleep(max(0, (expires_at - utc_now()).total_seconds()) + 0.05)
                before = await self.memories()
                self.assertEqual((await executor.apply(preview))["status"], "stale")
                self.assertEqual(await self.memories(), before)
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))

    async def test_apply_failure_and_cancellation_roll_back_mutations_and_journal_together(self):
        await self.install_execution()
        old, _ = await self.save(self.dm, "Memory to split.")
        value = old["memory_id"]
        preview = await self.preview(proposal(retire(value, covered_by=("new_split",)), create("new_split", (value,))))
        original = await self.memories()
        executor = MemoryMaintenanceExecutor(self.store)
        record_journal = executor.journal.record
        entered = asyncio.Event()

        async def fail(*args):
            await record_journal(*args)
            raise MemoryOperationError("MEMORY_UNAVAILABLE", "Injected transaction failure.")

        with patch.object(executor.journal, "record", side_effect=fail):
            self.assertEqual((await executor.apply(preview))["status"], "failed")
        self.assertEqual(await self.memories(), original)
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournal"))
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournalLinks"))

        async def interrupted(*args):
            await record_journal(*args)
            entered.set()
            await asyncio.Future()

        with patch.object(executor.journal, "record", side_effect=interrupted):
            task = asyncio.create_task(executor.apply(preview))
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(await self.memories(), original)
        self.assertEqual((await executor.journal.inspect(preview.proposal_id.bytes))["status"], "not_found")
        self.assertEqual((await executor.apply(preview))["status"], "applied")

    async def test_uncertain_commit_is_resolved_by_the_persisted_receipt(self):
        await self.install_execution()
        item, _ = await self.save(self.dm, "An earlier state.")
        value = item["memory_id"]
        preview = await self.preview(proposal(update(value)))
        executor = MemoryMaintenanceExecutor(self.store)

        async def acknowledged_late(conn):
            await conn.commit()
            raise write_uncertain()

        with patch("src.memory_maintenance_execute.commit_write", side_effect=write_uncertain()):
            lost = await executor.apply(preview)
        self.assertEqual(lost["status"], "commit_uncertain")
        self.assertEqual((await self.service.get(self.dm, value)).revision, 1)
        self.assertEqual((await executor.journal.inspect(preview.proposal_id.bytes))["status"], "not_found")
        with patch("src.memory_maintenance_execute.commit_write", side_effect=acknowledged_late):
            applied = await executor.apply(preview)
            self.assertEqual((applied["status"], applied["commit_confirmed"]), ("applied", True))
            reversed_result = await executor.rollback(preview.proposal_id)
            self.assertEqual((reversed_result["status"], reversed_result["commit_confirmed"]), ("rolled_back", True))
        self.assertEqual((await self.service.get(self.dm, value)).revision, 3)
        self.assertEqual((await executor.apply(preview))["status"], "already_applied")
        self.assertEqual(await self.sql("SELECT COUNT(*) FROM MemoryMaintenanceJournal"), [(1,)])

    async def test_apply_serializes_with_another_executor_and_conversational_insert_and_edit(self):
        await self.install_execution()
        target, _ = await self.save(self.dm, "Conversation before the maintenance edit.")
        value = target["memory_id"]
        preview = await self.preview(proposal(update(value)))
        change = await self.service.prepare(self.dm, "update", value=value, expected_revision=1, content="A competing correction.")
        executor = MemoryMaintenanceExecutor(self.store)
        concurrent = MemoryMaintenanceExecutor(MemoryStore(self.open_database, namespace=self.database))
        record = executor.journal.record
        held, release = asyncio.Event(), asyncio.Event()

        async def hold(*args):
            await record(*args)
            held.set()
            await release.wait()

        async def direct_insert():
            content = "An entry inserted without the application lock."
            await self.sql("INSERT INTO Memories (scope, owner_id, disclosure, content, fingerprint, source_channel_id, "
                           "source_message_id, source_direct, created_by, updated_by, created_at, updated_at) "
                           "VALUES ('user', 11, 'public', %s, %s, 71, 51, 1, 11, 11, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))",
                           (content, fingerprint(content)))

        with patch.object(executor.journal, "record", side_effect=hold):
            task = asyncio.create_task(executor.apply(preview))
            try:
                await asyncio.wait_for(held.wait(), timeout=3)
                contenders = [
                    asyncio.create_task(concurrent.apply(preview)),
                    asyncio.create_task(self.service.apply(self.dm, change)),
                    asyncio.create_task(self.save(self.dm, "A new independent conversational fact.")),
                    asyncio.create_task(direct_insert()),
                ]
                done, _ = await asyncio.wait(contenders, timeout=0.09)
                self.assertFalse(done)
            finally:
                release.set()
            self.assertEqual((await task)["status"], "applied")
            duplicate_result, edit_result, insert_result, direct_result = await asyncio.gather(*contenders, return_exceptions=True)
        self.assertEqual(duplicate_result["status"], "already_applied")
        self.assertIsInstance(edit_result, MemoryOperationError)
        self.assertEqual(edit_result.code, "MEMORY_STATE_CHANGED")
        self.assertTrue(insert_result[1])
        self.assertIsNone(direct_result)
        self.assertEqual((await self.service.get(self.dm, value)).revision, 2)

    async def test_rollback_regenerates_via_backfill_after_provider_failures(self):
        await self.install_execution()
        provider = AsyncMock(side_effect=self.provider_vectors)
        executor = MemoryMaintenanceExecutor(self.store, self.use_embeddings(provider))
        item, _ = await self.save(self.dm, "The user prefers Linux Mint.")
        value = item["memory_id"]
        preview = await self.preview(proposal(update(value)))
        provider.side_effect = TimeoutError
        applied = await executor.apply(preview)
        self.assertEqual((applied["status"], applied["embeddings"]["pending"]), ("applied", 1))
        self.assertEqual(await self.sql("SELECT revision, embedding, embedding_fingerprint FROM Memories"), [(2, None, None)])
        self.assertEqual([row.id for row in await self.service.listing(self.dm, query="Fedora")], [int(value)])
        reversed_result = await executor.rollback(preview.proposal_id)
        self.assertEqual((reversed_result["status"], reversed_result["embeddings"]["pending"]), ("rolled_back", 1))
        self.assertEqual(await self.sql("SELECT content, revision, embedding FROM Memories"), [("The user prefers Linux Mint.", 3, None)])
        provider.side_effect = self.provider_vectors
        await self.service.embeddings.backfill()
        self.assertEqual(await self.sql("SELECT embedding_fingerprint = fingerprint FROM Memories"), [(1,)])

    async def test_rollback_preserves_newer_knowledge_and_rejects_final_state_collisions(self):
        await self.install_execution()
        executor = MemoryMaintenanceExecutor(self.store)
        item, _ = await self.save(self.dm, "An old preference.")
        value = item["memory_id"]
        preview = await self.preview(proposal(update(value)))
        self.assertEqual((await executor.apply(preview))["status"], "applied")
        await self.edit(self.dm, value, revision=2, content="An explicitly newer preference.")
        original = await self.memories()
        self.assertEqual((await executor.rollback(preview.proposal_id))["status"], "rollback_conflict")
        self.assertEqual(await self.memories(), original)

        retired, _ = await self.save(self.other, "An overlapping recipe.")
        keeper, _ = await self.save(self.other, "The standalone recipe.")
        saved_id = retired["memory_id"]
        preview = await self.preview(proposal(retire(saved_id, covered_by=(keeper["memory_id"],))), owner_id=12)
        self.assertEqual((await executor.apply(preview))["status"], "applied")
        new, _ = await self.save(self.other, "An overlapping recipe.")
        original = await self.memories()
        self.assertEqual((await executor.rollback(preview.proposal_id))["status"], "duplicate_replacement")
        self.assertEqual(await self.memories(), original)
        await self.edit(self.other, new["memory_id"], content="A new unrelated recipe.")
        await self.sql("UPDATE Memories SET id = %s WHERE id = %s", (saved_id, new["memory_id"]))
        self.assertEqual((await executor.rollback(preview.proposal_id))["status"], "rollback_conflict")

    async def test_explicit_tool_forgetting_purges_an_updated_memory_batch(self):
        await self.install_execution()
        first, _ = await self.save(self.dm, "Earlier private fixture.", disclosure="private")
        value = first["memory_id"]
        preview = await self.preview(proposal(update(value)))
        executor = MemoryMaintenanceExecutor(self.store)
        self.assertEqual((await executor.apply(preview))["status"], "applied")

        session = SimpleNamespace(memory=MemoryInvocation(self.service), discord=object(), remaining_seconds=30)
        execution = ToolExecution("delete_memory", AsyncMock())
        with (patch("src.LLM.memory_tools.available", return_value=True),
              patch("src.memory.memory_access", new=AsyncMock(return_value=self.dm)),
              patch("src.LLM.memory_tools.memory_access", new=AsyncMock(return_value=self.dm))):
            await mutate_memory(session, execution, "delete", can_continue=True, value=value, expected_revision=2)
        self.assertEqual(execution.result.side_effect, "completed")
        self.assertFalse(await self.memories())
        self.assertEqual((await executor.rollback(preview.proposal_id))["status"], "forgotten")
        self.assertEqual(await self.sql("SELECT payload, owner_id FROM MemoryMaintenanceJournal"), [(None, None)])
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournalLinks"))

    async def test_conventional_forgetting_follows_replacement_lineage_after_intermediate_cleanup(self):
        await self.install_execution()
        a, b = [(await self.save(self.dm, content))[0]["memory_id"] for content in ("A redundant source.", "A surviving source.")]
        executor = MemoryMaintenanceExecutor(self.store)
        first = await self.preview(proposal(retire(a, covered_by=(b,))))
        self.assertEqual((await executor.apply(first))["status"], "applied")
        second = await self.preview(proposal(retire(b, covered_by=("new_one", "new_two")),
                                             create("new_one", (b,), "First distinct replacement."),
                                             create("new_two", (b,), "Second distinct replacement.")))
        split = await executor.apply(second)
        self.assertEqual(split["status"], "applied")
        self.assertEqual((await executor.rollback(first.proposal_id))["status"], "rollback_conflict")
        await self.sql("UPDATE MemoryMaintenanceJournal SET recover_until = UTC_TIMESTAMP(6) - INTERVAL 1 SECOND WHERE proposal_id = %s",
                       (second.proposal_id.bytes,))
        self.assertEqual((await executor.rollback(second.proposal_id))["status"], "recovery_expired")
        receipt = await executor.journal.inspect(second.proposal_id.bytes)
        self.assertNotIn("recovery", receipt)
        self.assertEqual(await executor.journal.cleanup(), 1)
        self.assertEqual(await self.sql("SELECT payload FROM MemoryMaintenanceJournal WHERE proposal_id = %s", (second.proposal_id.bytes,)),
                         [(None,)])
        value = split["created"]["new_one"]

        ctx = SimpleNamespace(author=SimpleNamespace(bot=False), message=object())
        with (patch("src.Cogs.Memory.DiscordInvocation.from_context", return_value=object()),
              patch("src.memory.memory_access", new=AsyncMock(return_value=self.dm)),
              patch("src.Cogs.Memory.memory_access", new=AsyncMock(return_value=self.dm)),
              patch("src.Cogs.Memory.package_message", new_callable=AsyncMock) as send):
            await Memory.memory.callback(Memory(self.service, None), ctx, request=f"delete {value} 1")
        self.assertEqual(send.await_args.args[0], f"Deleted memory #{value}.")
        self.assertEqual((await executor.rollback(first.proposal_id))["status"], "forgotten")
        self.assertEqual((await executor.rollback(second.proposal_id))["status"], "recovery_expired")
        self.assertEqual(await self.sql("SELECT state, payload FROM MemoryMaintenanceJournal ORDER BY applied_at"),
                         [("forgotten", None), ("expired", None)])
        self.assertFalse(await self.sql("SELECT * FROM MemoryMaintenanceJournalLinks"))
        self.assertEqual([row[5] for row in await self.memories()], ["Second distinct replacement."])

    async def test_forgetting_and_journal_purge_share_the_same_transaction(self):
        await self.install_execution()
        item, _ = await self.save(self.dm, "Before consolidation.")
        value = item["memory_id"]
        preview = await self.preview(proposal(update(value)))
        executor = MemoryMaintenanceExecutor(self.store)
        self.assertEqual((await executor.apply(preview))["status"], "applied")
        from src.memory_maintenance_journal import forget_recovery

        async def fail_after_purge(*args):
            await forget_recovery(*args)
            raise MemoryOperationError("MEMORY_UNAVAILABLE", "Injected failure.")

        with patch("src.memory_maintenance_journal.forget_recovery", side_effect=fail_after_purge):
            with self.assertRaises(MemoryOperationError):
                await self.forget(self.dm, value, revision=2)
        self.assertEqual((await self.service.get(self.dm, value)).revision, 2)
        self.assertTrue((await executor.journal.inspect(preview.proposal_id.bytes))["eligible_for_rollback"])
        await self.forget(self.dm, value, revision=2)
        self.assertEqual((await executor.rollback(preview.proposal_id))["status"], "forgotten")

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

    async def test_channel_instruction_transactions_and_concurrent_changes(self):
        schema = Path("setup/discord.sql").read_text(encoding="utf-8")
        await self.sql("CREATE TABLE `Genesis`" + schema.split("CREATE TABLE `Genesis`")[1].split(";")[0])
        options = self.options | {"database": self.database, "autocommit": False}
        with connection.MySQLConnection(**options) as conn, connection.MySQLConnection(**options) as other:
            store, concurrent = ChannelInstructions(conn), ChannelInstructions(other)
            await self.sql("INSERT INTO Genesis (channel_id, content) VALUES (31, 'legacy'), (32, 'unrelated')")
            store.save(31, Change("add", "  keep\n indentation  "))
            original = store.read(31)
            self.assertEqual(original, ("legacy", "  keep\n indentation  "))
            concurrent.save(31, Change("add", "new"))
            with self.assertRaises(InstructionError):
                store.save(31, Change("clear"), expected=original)
            self.assertEqual(store.read(31), (*original, "new"))
            await self.sql("CREATE TRIGGER reject_change BEFORE INSERT ON Genesis FOR EACH ROW "
                           "BEGIN IF NEW.content = 'fail' THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='rejected'; END IF; END")
            with self.assertRaises(Error):
                store.save(31, Change("set", "fail"))
            self.assertFalse(conn.in_transaction)
            self.assertEqual(concurrent.read(31), (*original, "new"))
            ids = await self.sql("SELECT context_id FROM Genesis WHERE channel_id = 31 ORDER BY context_id")
            store.save(31, Change("edit", "edited", 2))
            self.assertEqual(concurrent.read(31), ("legacy", "edited", "new"))
            self.assertEqual(await self.sql("SELECT context_id FROM Genesis WHERE channel_id = 31 ORDER BY context_id"), ids)
            store.save(31, Change("remove", number=2))
            self.assertEqual(concurrent.read(31), ("legacy", "new"))
            store.save(31, Change("set", "replacement"))
            self.assertEqual(concurrent.read(31), ("replacement",))
            store.save(31, Change("clear"))
            self.assertEqual(concurrent.read(31), ())
            self.assertEqual(concurrent.read(32), ("unrelated",))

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
