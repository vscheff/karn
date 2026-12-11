from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from mysql.connector import Error
from mysql.connector.errorcode import ER_BAD_FIELD_ERROR, ER_NO_SUCH_TABLE

from src.memory import STORAGE_LIMITS, MemoryOperationError, MemoryRecord
from src.memory_store import ACTIVE, CURRENT_EMBEDDING, FIELDS, MIGRATION, fingerprint


MAINTENANCE_MIGRATION = MIGRATION.with_name("004_memory_maintenance.sql")
EXECUTION_MIGRATION = MIGRATION.with_name("006_memory_maintenance_execution.sql")
PERSONAL_LIMIT = STORAGE_LIMITS["user"]
ACTIVE_PERSONAL = (f"m.scope = 'user' AND m.owner_id > 0 AND {ACTIVE} "
                   "AND ((m.disclosure IN ('public', 'private') AND m.guild_id = 0) "
                   "OR (m.disclosure = 'guild' AND m.guild_id > 0 AND m.source_guild_id = m.guild_id))")
COLLECTION_FIELDS = ", ".join(f"m.{name}" for name in FIELDS.split(", "))
LEASE_HELD = "EXISTS (SELECT 1 FROM MemoryMaintenanceLease WHERE id = 1 AND run_id = %s AND expires_at > UTC_TIMESTAMP(6))"


def partition_fields(disclosure):
    fields = ("scope", "owner_id", "disclosure", "guild_id", "expires_at")
    return fields + ("source_guild_id", "source_channel_id") if disclosure == "guild" else fields


def partition(row):
    return tuple(getattr(row, key) for key in partition_fields(row.disclosure))


async def require_execution_lease(cursor, run_id):
    # Keep the lease row locked until the write transaction ends, and recheck its database expiry before commit.
    try:
        await cursor.execute("SELECT id FROM MemoryMaintenanceLease WHERE id = 1 AND run_id = %s "
                             "AND expires_at > UTC_TIMESTAMP(6) FOR UPDATE", (run_id,))
        held = await cursor.fetchone()
    except (Error, OSError):
        raise MemoryOperationError("lease_unverified", "The maintenance execution lease could not be checked.") from None
    if held is None:
        raise MemoryOperationError("lease_lost", "The maintenance execution lease is no longer held.")


async def record_rollback_block(cursor, memory_id, signature):
    try:
        await cursor.execute("INSERT INTO MemoryMaintenanceReviews (memory_id, checked_at, blocked_fingerprint) "
                             "VALUES (%s, UTC_TIMESTAMP(6), %s) ON DUPLICATE KEY UPDATE "
                             "blocked_fingerprint = VALUES(blocked_fingerprint), blocked_mutations = NULL", (memory_id, signature))
    except Error as error:
        if error.errno == ER_BAD_FIELD_ERROR:
            raise MemoryOperationError("MAINTENANCE_SCHEMA_REQUIRED", f"Apply {EXECUTION_MIGRATION.name}.") from None
        raise


@dataclass(frozen=True)
class MaintenanceRow:
    memory: MemoryRecord
    embedding: Optional[bytes] = field(default=None, repr=False)
    checked_at: Optional[datetime] = None
    reviewed_revision: Optional[int] = None
    group_fingerprint: Optional[bytes] = None
    actionable: bool = False
    blocked_fingerprint: Optional[bytes] = None
    blocked_mutations: Optional[int] = None


class MemoryMaintenanceStore:
    def __init__(self, cursor):
        self.cursor = cursor

    async def acquire(self, run_id, seconds):
        async with self.cursor() as (_, cursor):
            try:
                await cursor.execute("INSERT IGNORE INTO MemoryMaintenanceLease (id) VALUES (1)")
                await cursor.execute("UPDATE MemoryMaintenanceLease SET run_id = %s, "
                                     "expires_at = TIMESTAMPADD(SECOND, %s, UTC_TIMESTAMP(6)) WHERE id = 1 "
                                     "AND (run_id IS NULL OR expires_at <= UTC_TIMESTAMP(6))", (run_id, seconds))
            except Error as error:
                if error.errno == ER_NO_SUCH_TABLE:
                    raise MemoryOperationError("MAINTENANCE_SCHEMA_REQUIRED", "Apply 004_memory_maintenance.sql") from None
                raise
            return cursor.rowcount == 1

    async def release(self, run_id):
        async with self.cursor() as (_, cursor):
            await cursor.execute("UPDATE MemoryMaintenanceLease SET run_id = NULL, expires_at = NULL "
                                 "WHERE id = 1 AND run_id = %s", (run_id,))

    async def execution_ready(self):
        async with self.cursor() as (_, cursor):
            for statement, migration in (
                ("SELECT blocked_fingerprint, blocked_mutations FROM MemoryMaintenanceReviews LIMIT 0", EXECUTION_MIGRATION.name),
                ("SELECT j.proposal_id, l.memory_id FROM MemoryMaintenanceJournal j "
                 "JOIN MemoryMaintenanceJournalLinks l ON l.proposal_id = j.proposal_id LIMIT 0", "005_memory_maintenance_journal.sql"),
            ):
                try:
                    await cursor.execute(statement)
                    await cursor.fetchall()
                except Error as error:
                    if error.errno in (ER_NO_SUCH_TABLE, ER_BAD_FIELD_ERROR):
                        raise MemoryOperationError("MAINTENANCE_SCHEMA_REQUIRED", f"Apply {migration}.") from None
                    raise

    async def owners(self, limit):
        async with self.cursor() as (_, cursor):
            await cursor.execute("SELECT m.owner_id FROM Memories m LEFT JOIN MemoryMaintenanceReviews r ON m.id = r.memory_id "
                                 f"WHERE {ACTIVE_PERSONAL} GROUP BY m.owner_id "
                                 "ORDER BY COALESCE(MAX(r.checked_at), MIN(m.created_at)), MIN(m.id) LIMIT %s", (limit,))
            return [row["owner_id"] for row in await cursor.fetchall()]

    async def collection(self, owner_id, embedding, *, progress, memory_ids=(), execution=False):
        review = ("r.checked_at, r.reviewed_revision, r.group_fingerprint, r.actionable" if progress else
                  "NULL AS checked_at, NULL AS reviewed_revision, NULL AS group_fingerprint, 0 AS actionable")
        blocks = ("r.blocked_fingerprint, r.blocked_mutations" if progress and execution else
                  "NULL AS blocked_fingerprint, NULL AS blocked_mutations")
        join = "LEFT JOIN MemoryMaintenanceReviews r ON m.id = r.memory_id" if progress else ""
        ids = ", ".join(["%s"] * len(memory_ids))
        selection = f"AND m.id IN ({ids})" if memory_ids else ""

        async with self.cursor() as (_, cursor):
            query = (f"SELECT {COLLECTION_FIELDS}, {{vector}} AS embedding, {review}, {blocks} FROM Memories m {join} "
                     f"WHERE {ACTIVE_PERSONAL} AND m.owner_id = %s {selection} ORDER BY m.id LIMIT %s")
            args = owner_id, *memory_ids, PERSONAL_LIMIT + 1
            if embedding.enabled and not memory_ids:
                try:
                    await cursor.execute(query.format(vector=f"IF({CURRENT_EMBEDDING}, embedding, NULL)"),
                                         (embedding.model, embedding.dimensions, embedding.dimensions * 4, *args))
                except Error as error:
                    if error.errno != ER_BAD_FIELD_ERROR:
                        raise
                    await cursor.execute(query.format(vector="NULL"), args)
            else:
                await cursor.execute(query.format(vector="NULL"), args)
            rows = await cursor.fetchall()

        entries = []
        for row in rows:
            metadata = {field: row.pop(field) for field in ("embedding", "checked_at", "reviewed_revision", "group_fingerprint",
                                                           "actionable", "blocked_fingerprint", "blocked_mutations")}
            entries.append(MaintenanceRow(MemoryRecord(**row), **metadata))
        return entries

    async def inventory(self, owner_id):
        async with self.cursor() as (_, cursor):
            await cursor.execute("SELECT id, owner_id, scope, revision, disclosure, guild_id, source_guild_id, source_channel_id, "
                                 f"expires_at, fingerprint, {ACTIVE} AS active FROM Memories WHERE scope = 'user' AND owner_id = %s "
                                 "ORDER BY id LIMIT %s", (owner_id, PERSONAL_LIMIT + 1))
            return {row["id"]: row for row in await cursor.fetchall()}

    async def checked(self, seed, run_id):
        async with self.cursor() as (_, cursor):
            await cursor.execute("INSERT INTO MemoryMaintenanceReviews (memory_id, checked_at) "
                                 "SELECT id, UTC_TIMESTAMP(6) FROM Memories WHERE id = %s AND scope = 'user' "
                                 f"AND {ACTIVE} AND {LEASE_HELD} ON DUPLICATE KEY UPDATE checked_at = VALUES(checked_at)",
                                 (seed.id, run_id))

    async def reviewed(self, seed, group, signature, actionable, run_id, *, full_partition=False, blocked_mutations=None):
        # Check the lease and the analyzed snapshot in the same statement that writes review progress.
        revisions = ", ".join(["(%s, %s, %s)"] * len(group))
        snapshot = tuple(value for row in group for value in (row.id, row.revision, fingerprint(row.content)))
        matches = f"(id, revision, fingerprint) IN ({revisions})"
        if full_partition:
            fields = " AND ".join(f"{name} <=> %s" for name in partition_fields(seed.disclosure))
            current = f"(SELECT COUNT(*) = %s AND SUM({matches}) = %s FROM Memories WHERE {ACTIVE} AND {fields})"
            args = (len(group), *snapshot, len(group), *partition(seed))
        else:
            current = f"(SELECT COUNT(*) FROM Memories WHERE scope = 'user' AND owner_id = %s AND {ACTIVE} AND {matches}) = %s"
            args = (seed.owner_id, *snapshot, len(group))
        block_fields = ", blocked_fingerprint, blocked_mutations" if blocked_mutations is not None else ""
        block_values = ", %s, %s" if blocked_mutations is not None else ""
        block_args = (signature, blocked_mutations) if blocked_mutations is not None else ()
        block_update = (", blocked_fingerprint = VALUES(blocked_fingerprint), blocked_mutations = VALUES(blocked_mutations)"
                        if blocked_mutations is not None else "")
        async with self.cursor() as (_, cursor):
            await cursor.execute("INSERT INTO MemoryMaintenanceReviews (memory_id, checked_at, reviewed_at, reviewed_revision, "
                                 f"group_fingerprint, actionable{block_fields}) "
                                 f"SELECT %s, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6), %s, %s, %s{block_values} "
                                 f"WHERE {LEASE_HELD} AND {current} "
                                 "ON DUPLICATE KEY UPDATE checked_at = VALUES(checked_at), reviewed_at = VALUES(reviewed_at), "
                                 "reviewed_revision = VALUES(reviewed_revision), group_fingerprint = VALUES(group_fingerprint), "
                                 f"actionable = VALUES(actionable){block_update}",
                                 (seed.id, seed.revision, signature, actionable, *block_args, run_id, *args))
            return cursor.rowcount > 0
