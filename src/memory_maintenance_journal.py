from json import dumps, loads
from logging import getLogger
from pathlib import Path
from time import monotonic
from uuid import UUID

from mysql.connector import Error
from mysql.connector.errorcode import ER_NO_SUCH_TABLE

from src.memory import MemoryOperationError, iso_utc


JOURNAL_MIGRATION = Path(__file__).resolve().parents[1] / "setup" / "migrations" / "005_memory_maintenance_journal.sql"
CLEANUP_LIMIT = 100
logger = getLogger("discord.karn.memory.maintenance")


def schema_required():
    return MemoryOperationError("MAINTENANCE_SCHEMA_REQUIRED", "Apply 005_memory_maintenance_journal.sql")


def placeholders(values):
    return ", ".join(["%s"] * len(values))


def journal_json(value):
    return dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


async def clear_recovery(cursor, proposals, state):
    if not proposals:
        return 0
    ids = placeholders(proposals)
    await cursor.execute("UPDATE MemoryMaintenanceJournal SET payload = NULL, owner_id = NULL, state = %s "
                         f"WHERE proposal_id IN ({ids}) AND payload IS NOT NULL", (state, *proposals))
    cleared = cursor.rowcount
    await cursor.execute(f"DELETE FROM MemoryMaintenanceJournalLinks WHERE proposal_id IN ({ids})", tuple(proposals))
    return cleared


async def forget_recovery(cursor, memory_id):
    try:
        await cursor.execute("SELECT j.proposal_id FROM MemoryMaintenanceJournal j "
                             "JOIN MemoryMaintenanceJournalLinks l ON l.proposal_id = j.proposal_id "
                             "WHERE l.memory_id = %s AND j.payload IS NOT NULL FOR UPDATE", (memory_id,))
    except Error as error:
        if error.errno != ER_NO_SUCH_TABLE:
            raise
        # Older installations have no recovery data. A missing link table on a migrated installation fails closed.
        try:
            await cursor.execute("SELECT 1 FROM MemoryMaintenanceJournal LIMIT 0")
        except Error as error:
            if error.errno == ER_NO_SUCH_TABLE:
                return 0
            raise
        raise schema_required() from None
    proposals = [row["proposal_id"] for row in await cursor.fetchall()]
    return await clear_recovery(cursor, proposals, "forgotten")


class MemoryMaintenanceJournal:
    def __init__(self, cursor):
        self.cursor = cursor

    @staticmethod
    async def row(cursor, proposal_id, *, lock=False):
        try:
            suffix = " FOR UPDATE" if lock else ""
            await cursor.execute("SELECT proposal_id, run_id, owner_id, applied_at, recover_until, state, rolled_back_at, blocked_by, "
                                 "(recover_until > UTC_TIMESTAMP(6)) AS live, "
                                 "IF(recover_until > UTC_TIMESTAMP(6), payload, NULL) AS payload "
                                 f"FROM MemoryMaintenanceJournal WHERE proposal_id = %s{suffix}", (proposal_id,))
        except Error as error:
            if error.errno == ER_NO_SUCH_TABLE:
                raise schema_required() from None
            raise
        return await cursor.fetchone()

    async def inspect(self, proposal_id):
        async with self.cursor() as (_, cursor):
            row = await self.row(cursor, proposal_id)
        if not row:
            return {"status": "not_found"}
        state = "expired" if row["state"] == "applied" and not row["live"] else row["state"]
        result = {"status": state, "proposal_id": UUID(bytes=bytes(row["proposal_id"])).hex,
                  "run_id": UUID(bytes=bytes(row["run_id"])).hex, "owner_id": row["owner_id"],
                  "applied_at": iso_utc(row["applied_at"]), "recover_until": iso_utc(row["recover_until"]),
                  "rolled_back_at": iso_utc(row["rolled_back_at"]), "eligible_for_rollback": bool(row["payload"] and not row["blocked_by"])}
        if row["blocked_by"]:
            result["blocked_by"] = UUID(bytes=bytes(row["blocked_by"])).hex
        if row["payload"]:
            result["recovery"] = loads(row["payload"])
        return result

    @staticmethod
    async def record(cursor, proposal, run_id, owner_id, retention_days, original_expiry, payload, related_ids):
        await cursor.execute("INSERT INTO MemoryMaintenanceJournal (proposal_id, run_id, owner_id, applied_at, recover_until, payload) "
                             "VALUES (%s, %s, %s, UTC_TIMESTAMP(6), "
                             "LEAST(TIMESTAMPADD(DAY, %s, UTC_TIMESTAMP(6)), COALESCE(%s, '9999-12-31')), %s)",
                             (proposal, run_id, owner_id, retention_days, original_expiry, journal_json(payload)))
        await cursor.execute("SELECT j.proposal_id FROM MemoryMaintenanceJournal j "
                             "JOIN MemoryMaintenanceJournalLinks l ON l.proposal_id = j.proposal_id "
                             f"WHERE j.owner_id = %s AND j.recover_until > UTC_TIMESTAMP(6) AND l.memory_id IN ({placeholders(related_ids)}) "
                             "AND j.payload IS NOT NULL FOR UPDATE", (owner_id, *sorted(related_ids)))
        earlier = tuple(sorted({bytes(row["proposal_id"]) for row in await cursor.fetchall()}))
        linked = set()
        if earlier:
            # Every live batch in a connected lineage carries the same identifiers. Forgetting still works
            # after another batch in that lineage has expired or its recovery payload has been consumed.
            indexed = placeholders(earlier)
            await cursor.execute(f"SELECT proposal_id, memory_id FROM MemoryMaintenanceJournalLinks "
                                 f"WHERE proposal_id IN ({indexed}) FOR UPDATE", earlier)
            linked = {(bytes(row["proposal_id"]), row["memory_id"]) for row in await cursor.fetchall()}
            related_ids = related_ids | {memory_id for _, memory_id in linked}
            await cursor.execute(f"UPDATE MemoryMaintenanceJournal SET blocked_by = %s WHERE proposal_id IN ({indexed}) "
                                 "AND blocked_by IS NULL", (proposal, *earlier))
        additions = [(batch, memory_id) for batch in (*earlier, proposal) for memory_id in sorted(related_ids)
                     if (batch, memory_id) not in linked]
        await cursor.executemany("INSERT INTO MemoryMaintenanceJournalLinks (proposal_id, memory_id) VALUES (%s, %s)", additions)

    @staticmethod
    async def rolled_back(cursor, proposal_id):
        await clear_recovery(cursor, (proposal_id,), "rolled_back")
        await cursor.execute("UPDATE MemoryMaintenanceJournal SET rolled_back_at = UTC_TIMESTAMP(6) WHERE proposal_id = %s",
                             (proposal_id,))

    async def cleanup(self):
        started = monotonic()
        async with self.cursor() as (conn, cursor):
            await conn.start_transaction(isolation_level="READ COMMITTED")
            try:
                await cursor.execute("SELECT proposal_id FROM MemoryMaintenanceJournal WHERE state = 'applied' "
                                     "AND recover_until <= UTC_TIMESTAMP(6) AND payload IS NOT NULL "
                                     "ORDER BY recover_until, proposal_id LIMIT %s FOR UPDATE", (CLEANUP_LIMIT,))
            except Error as error:
                if error.errno == ER_NO_SUCH_TABLE:
                    return 0
                raise
            proposals = [row["proposal_id"] for row in await cursor.fetchall()]
            cleared = await clear_recovery(cursor, proposals, "expired")
            await conn.commit()
        if cleared:
            logger.info("Memory maintenance recovery cleanup purged=%s seconds=%.3f", cleared, monotonic() - started)
        return cleared
