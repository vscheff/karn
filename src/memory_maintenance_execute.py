from asyncio import CancelledError
from collections import Counter
from dataclasses import replace
from datetime import datetime
from json import loads
from logging import getLogger
from os import getenv
from secrets import token_bytes
from time import monotonic

from mysql.connector import Error
from openai import APIError

from src.LLM.memory_maintenance import ProposalError, parse_proposal, proposed_mutations, validate_proposal, validate_storage
from src.memory import MAX_REVISION, STORAGE_LIMITS, MemoryOperationError, MemoryRecord, iso_utc, memory_text, utc_now
from src.memory_embeddings import EmbeddingUsage
from src.memory_maintenance import FULL_PARTITION_SIZE_LIMIT, MaintenancePreview, eligible, review_signature, snapshot_is_current
from src.memory_maintenance_journal import MemoryMaintenanceJournal, journal_json, placeholders
from src.memory_maintenance_store import partition, record_rollback_block, require_execution_lease
from src.memory_store import ACTIVE, FIELDS, RECORD_FIELDS, commit_write, delete_row, fingerprint, insert_row


DEFAULT_RECOVERY_DAYS = 30
EMBEDDING_SECONDS = 20
STAMP_FIELDS = ("created_at", "updated_at", "expires_at")
SNAPSHOT_FIELDS = (*RECORD_FIELDS, "created_by", "updated_by")
logger = getLogger("discord.karn.memory.maintenance")


def recovery_days_from_env():
    return int(getenv("MEMORY_MAINTENANCE_RECOVERY_DAYS") or DEFAULT_RECOVERY_DAYS)


def record(row):
    return MemoryRecord(**{name: row[name] for name in RECORD_FIELDS})


def original_state(row):
    return {name: iso_utc(row[name]) if name in STAMP_FIELDS else row[name] for name in SNAPSHOT_FIELDS}


def state_hash(row):
    return fingerprint(journal_json({**original_state(row), "fingerprint": row["fingerprint"].hex()})).hex()


def restore_state(row):
    return {name: datetime.fromisoformat(value.removesuffix("Z")) if name in STAMP_FIELDS and value else value
            for name, value in row.items()}


def failure(code, message):
    return MemoryOperationError(code, message)


def stale():
    return failure("stale", "The full partition changed since analysis.")


def rollback_conflict(message):
    return failure("rollback_conflict", message)


async def locked_inventory(cursor, owner_id):
    # The owner lock coordinates Karn writers. The prefix range lock also fences inserts at the storage boundary.
    await cursor.execute(f"SELECT {FIELDS}, created_by, updated_by, fingerprint, {ACTIVE} AS active "
                         "FROM Memories FORCE INDEX (memory_expiration) WHERE scope = 'user' AND owner_id = %s FOR UPDATE",
                         (owner_id,))
    return {row["id"]: row for row in await cursor.fetchall()}


def check_final_state(current, removed, replacements):
    if len(current) - len(removed) + len(replacements) > STORAGE_LIMITS["user"]:
        raise failure("storage_limit", "The final personal collection would exceed its storage quota.")
    unique = {(row["disclosure"], row["guild_id"], row["fingerprint"]) for i, row in current.items() if i not in removed}
    for row in replacements:
        key = row.disclosure, row.guild_id, fingerprint(row.content)
        if key in unique:
            raise failure("duplicate_replacement", "The final collection would contain an exact duplicate.")
        unique.add(key)


async def stage_fingerprints(cursor, updates, current, final_rows):
    # Unique indexes are immediate. Temporary digests let valid swaps and cycles use the existing index.
    occupied = {row["fingerprint"] for row in current.values()} | {fingerprint(row.content) for row in final_rows}
    for row in updates:
        digest = token_bytes(32)
        while digest in occupied:
            digest = token_bytes(32)
        occupied.add(digest)
        await cursor.execute(f"UPDATE Memories SET fingerprint = %s WHERE id = %s AND revision = %s AND {ACTIVE}",
                             (digest, row.id, row.revision))
        if cursor.rowcount != 1:
            raise stale()


async def clear_review_marks(cursor, ids, *, signature=None):
    if not ids:
        return
    matching = " AND group_fingerprint = %s AND actionable = 1" if signature is not None else ""
    args = (*ids, signature) if signature is not None else tuple(ids)
    await cursor.execute("UPDATE MemoryMaintenanceReviews SET reviewed_at = NULL, reviewed_revision = NULL, "
                         f"group_fingerprint = NULL, actionable = NULL WHERE memory_id IN ({placeholders(ids)}){matching}", args)


async def record_reviewed_partition(cursor, rows):
    signature = review_signature(rows, full_partition=True)
    await cursor.executemany("INSERT INTO MemoryMaintenanceReviews (memory_id, checked_at, reviewed_at, reviewed_revision, "
                             "group_fingerprint, actionable) VALUES (%s, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6), %s, %s, 0) "
                             "ON DUPLICATE KEY UPDATE checked_at = VALUES(checked_at), reviewed_at = VALUES(reviewed_at), "
                             "reviewed_revision = VALUES(reviewed_revision), group_fingerprint = VALUES(group_fingerprint), actionable = 0",
                             [(row.id, row.revision, signature) for row in rows])


async def assert_active_partition(cursor, inventory, key, expected):
    # The owner range is still locked. Check the database clock again after staging the changes.
    await cursor.execute("SELECT UTC_TIMESTAMP(6) AS now")
    now = (await cursor.fetchone())["now"]
    rows = [record(row) for row in inventory.values() if row["expires_at"] is None or row["expires_at"] > now]
    result = [row for row in rows if partition(row) == key]
    if {row.id for row in result} != expected:
        raise stale()
    return result


class MemoryMaintenanceExecutor:
    def __init__(self, store, embeddings=None, *, recovery_days=DEFAULT_RECOVERY_DAYS, allow_automatic=False):
        if type(recovery_days) is not int or not 1 <= recovery_days <= 365:
            raise ValueError("MEMORY_MAINTENANCE_RECOVERY_DAYS must be between 1 and 365")
        self.store = store
        self.journal = MemoryMaintenanceJournal(store.cursor)
        self.embeddings = embeddings
        self.recovery_days = recovery_days
        self.allow_automatic = allow_automatic

    async def apply(self, preview):
        return await self._apply(preview, trigger="manual")

    async def apply_scheduled(self, preview, *, deadline, mutations_left):
        if not self.allow_automatic:
            return {"status": "authority_unavailable"}
        return await self._apply(preview, trigger="scheduled", deadline=deadline, mutations_left=mutations_left)

    async def _apply(self, preview, *, trigger, deadline=None, mutations_left=None):
        if (type(preview) is not MaintenancePreview or preview.trigger != trigger
                or not preview.group.full_partition or not preview.group.rows):
            return {"status": "ineligible", "reason": "Execution requires an authorized full-partition preview."}
        group = preview.group
        seed = group.rows[0]
        owner = seed.owner_id
        ids = {row.id for row in group.rows}
        if (len(ids) != len(group.rows) or len(ids) > FULL_PARTITION_SIZE_LIMIT or owner <= 0
                or not eligible(replace(seed, expires_at=None), owner, utc_now())
                or any(partition(row) != partition(seed) for row in group.rows)):
            return {"status": "ineligible", "reason": "The preview is outside one eligible personal partition."}
        scheduled = trigger == "scheduled"
        report = {"proposal_id": preview.proposal_id.hex, "run_id": preview.run_id.hex,
                  "selection": "full_partition", "trigger": trigger}
        started = monotonic()
        targets = []
        try:
            if scheduled and deadline <= started:
                raise failure("execution_deadline", "The scheduled run deadline elapsed before application.")
            async with self.store.write_transaction("user", owner, isolation="REPEATABLE READ") as (conn, cursor):
                if scheduled:
                    await require_execution_lease(cursor, preview.run_id.bytes)
                result, targets = await self.apply_locked(cursor, preview, deadline=deadline, mutations_left=mutations_left)
                if scheduled and result["status"] == "applied":
                    await require_execution_lease(cursor, preview.run_id.bytes)
                report.update(result)
                if report["status"] == "applied":
                    await commit_write(conn)
        except CancelledError:
            self.log_result("apply", {**report, "status": "cancelled"}, started)
            raise
        except (MemoryOperationError, ProposalError) as error:
            await self.resolve_failure(report, error, preview.proposal_id, "applied")
            if not scheduled and report["status"] not in ("applied", "already_applied", "commit_uncertain", "busy"):
                await self.reconsider(preview)
        return await self.finish("apply", report, targets, started, deadline=deadline)

    async def apply_locked(self, cursor, preview, *, deadline=None, mutations_left=None):
        proposal_id, run_id = preview.proposal_id.bytes, preview.run_id.bytes
        try:
            receipt = await self.journal.row(cursor, proposal_id)
        except (Error, OSError):
            if preview.trigger == "scheduled":
                raise failure("recovery_unavailable", "The recovery journal could not be read.") from None
            raise
        if receipt:
            return {"status": "already_applied", "journal_state": receipt["state"]}, []

        group = preview.group
        seed = group.rows[0]
        current = await locked_inventory(cursor, seed.owner_id)
        if not snapshot_is_current(group, current) or any(record(current[row.id]) != row for row in group.rows):
            raise stale()
        proposed = validate_proposal(parse_proposal(preview.proposal_json), group.rows)
        validate_storage(proposed, group.rows, current)
        mutations = proposed_mutations(proposed, group.rows)
        if not mutations:
            return {"status": "no_change"}, []
        if mutations_left is not None and len(mutations) > mutations_left:
            return {"status": "mutation_limit"}, []
        rows = {row.id: row for row in group.rows}
        updates, creates, retired, lineage, operations = {}, {}, set(), set(), []
        for operation in mutations:
            kind = operation["action"]
            if kind == "create":
                sources = {int(value) for value in operation["source_ids"]}
                lineage.update(sources)
                creates[operation["proposal_id"]] = replace(rows[min(sources)], content=operation["content"])
            else:
                row_id = int(operation["memory_id"])
                original = rows[row_id]
                if kind == "update":
                    if original.revision >= MAX_REVISION - 1:
                        raise failure("revision_capacity", "An updated memory needs a revision for application and recovery.")
                    updates[row_id] = replace(original, content=operation["content"])
                else:
                    if original.revision >= MAX_REVISION:
                        raise failure("revision_capacity", "A retired memory needs a new revision for recovery.")
                    retired.add(row_id)
                lineage.add(row_id)
            operations.append({key: value for key, value in operation.items() if key != "content"})

        final_rows = [*updates.values(), *creates.values()]
        changed = retired | updates.keys()
        check_final_state(current, changed, final_rows)
        self.store.has_embeddings = await self.store.embedding_columns_available(cursor)
        if deadline is not None and deadline <= monotonic():
            raise failure("execution_deadline", "The scheduled run deadline elapsed before application.")
        for row_id in sorted(retired):
            await delete_row(cursor, row_id, rows[row_id].revision)
        await stage_fingerprints(cursor, [rows[row_id] for row_id in updates], current, final_rows)
        for row_id, next_row in updates.items():
            await self.store.update_row(cursor, rows[row_id], next_row, actor_id=current[row_id]["updated_by"])

        created = {}
        targets = [(row_id, row.content) for row_id, row in updates.items()]
        for local_id, new_row in creates.items():
            row_id = await insert_row(cursor, new_row, actor_id=seed.owner_id)
            created[local_id] = row_id
            targets.append((row_id, new_row.content))
        created_ids = set(created.values())
        lineage.update(created_ids)
        for operation in operations:
            if operation["action"] == "retire":
                covers = [created[value] if value in created else int(value) for value in operation["covered_by"]]
                lineage.update(covers)
                operation["covered_by"] = [str(value) for value in covers]

        after = await locked_inventory(cursor, seed.owner_id)
        expected = (rows.keys() - retired) | created_ids
        resulting = await assert_active_partition(cursor, after, partition(seed), expected)
        payload = {"trigger": preview.trigger, "operations": operations,
                   "before": {str(i): original_state(current[i]) for i in sorted(changed)},
                   "after": {str(i): {"revision": after[i]["revision"], "integrity": state_hash(after[i])}
                             for i in sorted(lineage - retired)},
                   "created": {local_id: str(i) for local_id, i in created.items()}}
        try:
            await self.journal.record(cursor, proposal_id, run_id, seed.owner_id, self.recovery_days, seed.expires_at, payload, lineage)
        except (Error, OSError, MemoryOperationError):
            if preview.trigger == "scheduled":
                raise failure("recovery_unavailable", "The recovery journal could not record the proposal.") from None
            raise
        await record_reviewed_partition(cursor, resulting)
        await assert_active_partition(cursor, after, partition(seed), expected)
        return {"status": "applied", "operations": dict(Counter(op["action"] for op in operations)),
                "created": payload["created"], "journal": "recorded"}, targets

    async def rollback(self, proposal_id):
        started = monotonic()
        report = {"proposal_id": proposal_id.hex, "trigger": "manual"}
        targets = []
        try:
            async with self.store.cursor() as (_, cursor):
                initial = await self.journal.row(cursor, proposal_id.bytes)
            self.require_recovery(initial)
            async with self.store.write_transaction("user", initial["owner_id"], isolation="REPEATABLE READ") as (conn, cursor):
                entry = await self.journal.row(cursor, proposal_id.bytes, lock=True)
                self.require_recovery(entry)
                targets, operations = await self.rollback_locked(cursor, entry)
                report.update(status="rolled_back", run_id=entry["run_id"].hex(), journal="consumed", operations=operations)
                await commit_write(conn)
        except CancelledError:
            self.log_result("rollback", {**report, "status": "cancelled"}, started)
            raise
        except (MemoryOperationError, ProposalError) as error:
            await self.resolve_failure(report, error, proposal_id, "rolled_back")
        return await self.finish("rollback", report, targets, started)

    @staticmethod
    def require_recovery(entry):
        if entry is None:
            raise failure("not_found", "The proposal receipt was not found.")
        if entry["state"] == "rolled_back":
            raise failure("already_rolled_back", "The proposal has already been reversed.")
        if entry["state"] == "forgotten":
            raise failure("forgotten", "An explicit deletion removed the recovery data.")
        if not entry["live"] or entry["state"] == "expired":
            raise failure("recovery_expired", "The recovery window has expired.")
        if entry["blocked_by"]:
            raise rollback_conflict("A later maintenance proposal touched related memory IDs.")
        if not entry["payload"] or entry["owner_id"] is None:
            raise failure("recovery_unavailable", "The recovery payload is unavailable.")

    async def rollback_locked(self, cursor, entry):
        current = await locked_inventory(cursor, entry["owner_id"])
        try:
            payload = loads(entry["payload"])
            post = {int(i): (state["revision"], state["integrity"]) for i, state in payload["after"].items()}
            before = {int(i): restore_state(row) for i, row in payload["before"].items()}
            created = {int(i) for i in payload["created"].values()}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise rollback_conflict("The recovery payload is invalid.") from None
        if not created <= post.keys() or created & before.keys():
            raise rollback_conflict("The saved replacement identifiers are invalid.")
        if (not post or any(i not in current or not current[i]["active"] or current[i]["revision"] != revision
                            or state_hash(current[i]) != digest for i, (revision, digest) in post.items())):
            raise rollback_conflict("A surviving memory or replacement changed, expired, or disappeared.")
        revised = before.keys() & post.keys()
        retired = before.keys() - post.keys()
        if retired:
            ids = sorted(retired)
            await cursor.execute(f"SELECT id FROM Memories WHERE id IN ({placeholders(ids)}) FOR UPDATE", tuple(ids))
            if await cursor.fetchall():
                raise rollback_conflict("A retired identifier is already in use.")
        seed = record(current[next(iter(post))])
        now = utc_now()
        desired = {i: record(row) for i, row in before.items()}
        for i, row in desired.items():
            if (row.id != i or partition(row) != partition(seed) or not eligible(row, entry["owner_id"], now)
                    or row.revision >= MAX_REVISION or (i in revised and current[i]["revision"] >= MAX_REVISION)):
                raise rollback_conflict("Original metadata, expiration, or revisions cannot be restored safely.")
            if memory_text(row.content) != row.content:
                raise rollback_conflict("Original content no longer satisfies storage rules.")
        check_final_state(current, created | revised, list(desired.values()))
        self.store.has_embeddings = await self.store.embedding_columns_available(cursor)
        for i in sorted(created):
            await delete_row(cursor, i, current[i]["revision"])
        await stage_fingerprints(cursor, [record(current[i]) for i in sorted(revised)], current, desired.values())
        for i in sorted(revised):
            await self.store.update_row(cursor, record(current[i]), desired[i], actor_id=before[i]["updated_by"])
        for i in sorted(retired):
            await insert_row(cursor, desired[i], actor_id=entry["owner_id"], original=before[i])
        after = await locked_inventory(cursor, entry["owner_id"])
        existing = {i for i, row in current.items() if row["active"] and partition(record(row)) == partition(seed)}
        expected = (existing - created) | retired
        restored = await assert_active_partition(cursor, after, partition(seed), expected)
        await clear_review_marks(cursor, [row.id for row in restored])
        await record_rollback_block(cursor, min(row.id for row in restored), review_signature(restored, full_partition=True))
        self.require_recovery(await self.journal.row(cursor, entry["proposal_id"], lock=True))
        await self.journal.rolled_back(cursor, entry["proposal_id"])
        return ([(i, row.content) for i, row in desired.items()],
                {"restore_updated": len(revised), "restore_retired": len(retired), "remove_created": len(created)})

    async def reconsider(self, preview):
        try:
            async with self.store.cursor() as (_, cursor):
                await clear_review_marks(cursor, [row.id for row in preview.group.rows], signature=preview.group.signature)
        except MemoryOperationError:
            logger.warning("Maintenance review progress could not be cleared for proposal %s", preview.proposal_id.hex)

    async def resolve_failure(self, report, error, proposal_id, expected):
        if isinstance(error, ProposalError):
            report.update(status="rejected", reason=str(error), diagnostic=error.diagnostic)
            return
        if error.uncertain:
            report.update(status="commit_uncertain", journal="uncertain",
                          reason="Inspect the proposal receipt before making another request.")
            try:
                async with self.store.cursor() as (_, cursor):
                    receipt = await self.journal.row(cursor, proposal_id.bytes)
            except MemoryOperationError:
                return
            if receipt and (receipt["state"] == expected or expected == "applied"):
                status = expected if receipt["state"] == expected else "already_applied"
                report.update(status=status, journal_state=receipt["state"], commit_confirmed=True,
                              journal="consumed" if expected == "rolled_back" else "recorded")
                report.pop("reason")
            return
        status = {"MEMORY_STATE_CHANGED": "stale", "MEMORY_BUSY": "busy", "MEMORY_UNAVAILABLE": "failed",
                  "MEMORY_DUPLICATE": "rejected"}.get(error.code, error.code)
        report.update(status=status, reason=str(error))

    async def finish(self, action, report, targets, started, *, deadline=None):
        transaction_seconds = monotonic() - started
        if targets and report["status"] in ("applied", "rolled_back"):
            usage = EmbeddingUsage(parent=report.get("run_id"), mode="maintenance")
            if self.embeddings and self.embeddings.enabled:
                embedding_end = monotonic() + EMBEDDING_SECONDS
                if deadline is not None:
                    embedding_end = min(embedding_end, deadline)
                for row_id, content in targets:
                    if embedding_end <= monotonic():
                        break
                    try:
                        await self.embeddings.sync(row_id, content, usage=usage, deadline=embedding_end)
                    except (APIError, OSError, TimeoutError, MemoryOperationError):
                        usage.index_failures += 1
            report["embeddings"] = {"targets": len(targets), "stored": usage.stored, "failures": usage.failures,
                                    "index_failures": usage.index_failures, "pending": len(targets) - usage.stored}
        self.log_result(action, report, started, transaction_seconds=transaction_seconds)
        return report

    @staticmethod
    def log_result(action, report, started, *, transaction_seconds=None):
        logger.info("Memory maintenance execution action=%s trigger=%s run=%s proposal=%s selection=%s status=%s operations=%s "
                    "journal=%s embeddings=%s transaction_seconds=%s seconds=%.3f",
                    action, report.get("trigger"), report.get("run_id"), report.get("proposal_id"), report.get("selection"), report["status"],
                    report.get("operations", {}), report.get("journal"), report.get("embeddings"),
                    round(transaction_seconds, 3) if transaction_seconds is not None else None, monotonic() - started)
