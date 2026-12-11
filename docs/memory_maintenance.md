# Memory Maintenance Operations

Karn can apply eligible personal-memory proposals through the local administrative CLI or its existing scheduler. See the [README](../README.md#memory-maintenance) for analysis settings, selection limits, and read-only diagnostics.

## Controlled Execution and Recovery

Apply any outstanding migrations in order with a schema account. Apply `005` before controlled execution or recovery, and `006` before upgrading processes that perform rollback or enabling autonomous execution.

```powershell
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/005_memory_maintenance_journal.sql"
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/006_memory_maintenance_execution.sql"
```

Migration `005` creates `MemoryMaintenanceJournal` for receipts and recovery payloads and `MemoryMaintenanceJournalLinks` for identifier lineage. The bot account needs `SELECT` and `UPDATE` on the journal and `SELECT` and `DELETE` on the links for forgetting and cleanup. The account applying or reversing proposals needs `INSERT` on both tables and the existing memory and review grants, including the bot account when it applies proposals. Migration `006` adds two columns to the existing reviews table. These columns track an unchanged partition after rollback or an oversized proposal. Existing grants on the entire reviews table cover the columns. A diagnostic account can keep its analysis-only grants.

Use the local CLI from an interactive terminal on the bot host.

```powershell
python -m src.memory_maintenance_cli --user-id 123456789012345678 --apply
python -m src.memory_maintenance_cli --inspect PROPOSAL_ID
python -m src.memory_maintenance_cli --rollback PROPOSAL_ID
```

`--apply` prints the candidates, expected revisions, proposed operations, unresolved conflicts, and recovery period. Type the printed ID of one current full-partition proposal to confirm it in the same process. The confirmation applies the displayed proposal. The CLI has no proposal-file import. The ordinary `--user-id` command, semantic groups, and exact-ID groups are read-only in every mode. `--rollback` displays the available receipt and recovery data before requiring the proposal ID again.

Application and rollback each commit their authoritative changes, recovery state, and review tracking together. Ordinary saves, edits, and deletes share an owner-scoped write lock with the executor. A full-partition apply checks the current complete set of IDs and revisions under that lock. New, deleted, expired, edited, or moved entries invalidate the snapshot. Keeps preserve their current revision and embeddings. Retirements remove active rows. Replacement rows inherit the source partition, including the exact original expiration and applicable guild-source metadata. Embedding synchronization runs after commit, with backfill available as usual.

`MEMORY_MAINTENANCE_RECOVERY_DAYS` defaults to 30 and accepts 1 through 365. Each payload expires at the earlier of the recovery deadline and the original memory expiration. The memory cog purges up to 100 expired payloads and their lineage links at startup and each hour, independently of the analysis scheduler. Expired payloads are unavailable immediately. A compact receipt remains for outcome verification and idempotency. Rollback restores original IDs with higher revisions, clears the affected partition's review progress, and records the restored snapshot for scheduled execution.

Rollback is rejected when a surviving source or replacement has changed, disappeared, or expired, an original ID is already in use, restoration violates the quota or exact-content uniqueness, or a later maintenance proposal touched the linked IDs. An eligible receipt means the recovery data is available. The transaction still checks whether those records can safely be restored.

Deleting an active personal memory through a conversation or the memory command removes the related recovery payloads and links in the same transaction. The links track explicit sources and replacements across batches. This is identifier-based forgetting. Other active memories that independently contain similar facts and copies in external logs, old backups, or exported diagnostics follow their own lifecycles. Treat local previews and journal output as private.

On a lost commit acknowledgment or interruption, use `--inspect` with the displayed proposal ID. The persisted receipt can confirm the outcome. An unresolved outcome calls for inspection of the current records before any fresh analysis and approval.

On staging, preview a small full partition containing a duplicate or bundled entry. Apply it, inspect the receipt, and compare conversational search and revisions before and after rollback. On a separate fixture, delete a surviving replacement and verify that inspection shows the recovery data is gone and rollback is rejected.

## Autonomous Execution and Rollout

Autonomous execution applies the exact validated full-partition proposal from the current scheduled run. The shared executor rechecks the current personal partition under the owner-scoped write lock and verifies the scheduler's lease inside the transaction. Unrelated valid edits can proceed when the same proposal reports an unresolved conflict. Embeddings synchronize after commit within the remaining run time. A transaction that has started can settle past the deadline, after which the run starts no further work. Once the application cannot establish a transaction outcome or its authority to proceed, it stops starting mutations for that run.

A proposal must fit within the remaining budget in full. Keeps, conflicts, and unchanged-content updates cost no mutations. When a proposal fits the configured maximum but exceeds this run's remaining budget, its collection stays eligible for a later run. When the proposal exceeds the per-run maximum, Karn records the required count and full-partition fingerprint. The next run skips analysis of that same snapshot until its membership or revisions change or the configured limit can fit the recorded count. Failed and stale proposals may be reconsidered in future runs. A successful application records the resulting collection as reviewed.

An administrative rollback suppresses automatic reapplication to the exact restored snapshot. Membership or revision changes allow reconsideration. Migration `006` cannot reconstruct snapshots from rollbacks performed before it was installed. Manual inspection, recovery, and application continue to use the existing CLI.

Scheduled run summaries report analyzed groups, proposal and execution outcomes, applied operation counts, review progress, receipt IDs, embedding outcomes, timings, and model usage. Find IDs under `applied_proposals` or in receipt log lines with `trigger=scheduled` and `status=applied`. Recovery cleanup has its own outcome logs. Treat the output of `--inspect PROPOSAL_ID` and `--rollback PROPOSAL_ID` as private.

1. Apply outstanding migrations through `006`, verify the account's grants, and upgrade all memory-writing Karn processes. On staging, confirm controlled application, inspection, and rollback with a synthetic personal-memory fixture.
2. Set `MEMORY_MAINTENANCE_ENABLED=true` and `MEMORY_MAINTENANCE_AUTO_APPLY=false`. Restart the bot and check a scheduled summary for `mode` set to `analysis_only`. Review actionable counts and verify that the fixture's contents and revisions are unchanged.
3. Set `MEMORY_MAINTENANCE_AUTO_APPLY=true` and restart the bot. Keep the defaults for `MEMORY_MAINTENANCE_MAX_APPLIED_PROPOSALS` and `MEMORY_MAINTENANCE_MAX_MUTATIONS` for the first runs. Check for `mode` set to `autonomous`, inspect the first receipt, and compare the resulting memories and conversational recall with the fixture. On staging, roll back the receipt and verify the next unchanged run reports `rollback_suppressed`. Add or revise a related fact, then verify the refreshed partition can be considered. On a separate fixture, explicitly forget an active replacement and verify its receipt no longer provides recovery data.
4. Adjust the two per-run limits only after inspecting actual results. To stop unattended writes immediately, stop the scheduled bot processes. Set `MEMORY_MAINTENANCE_AUTO_APPLY=false` and restart with `MEMORY_MAINTENANCE_ENABLED=true` to retain analysis. Existing receipts remain available for inspection and rollback.
