# Scheduled Agent Tasks

A scheduled task runs its stored objective once or on a recurring schedule. Each occurrence gets a fresh agent session and posts a text result in the channel, thread, or one-to-one DM where the owner created the task. Karn can combine authorized Discord reads with native web search in the same run.

## Setup

Stop the scheduled workers before upgrading. Apply migration 010 with a schema account from the repository root. On a fresh installation, apply 009 first. Migration 010 preserves existing one-time tasks and carries forward their recent claims for the hourly limit.

```powershell
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/010_scheduled_task_recurrence.sql"
```

The runtime database account needs `SELECT`, `INSERT`, and `UPDATE` on `ScheduledAgentTasks` and `SELECT`, `INSERT`, and `DELETE` on `ScheduledAgentTaskClaims`. The claims table retains timestamps for the rolling quota and prunes them during worker polling.

| Setting | Default | Scope |
|---|---:|---|
| `SCHEDULED_TASKS_ENABLED` | `false` | Creation, resumption, and worker execution |
| `SCHEDULED_TASKS_MAX_PENDING_PER_OWNER` | `5` | Active tasks per owner across destinations. Resuming a paused task requires an available slot. |
| `SCHEDULED_TASKS_MAX_RUNS_PER_HOUR` | `12` | Claims across workers sharing the database, over a rolling hour |
| `SCHEDULED_TASKS_MIN_INTERVAL_SECONDS` | `300` | Minimum fixed interval for `every`. Calendar patterns run at most once on each selected local date. |
| `SCHEDULED_TASKS_MAX_REQUESTS` | `16` | Model requests per invocation |
| `SCHEDULED_TASKS_MAX_TOOL_CALLS` | `32` | Custom tool calls per invocation |
| `SCHEDULED_TASKS_MAX_SECONDS` | `240` | Agent execution time per invocation, with separate time for authorization and delivery |

Set `SCHEDULED_TASKS_ENABLED=true` and restart Karn when ready. Each worker runs one scheduled invocation at a time. A database lease coordinates workers sharing the same database. Raising the minimum pauses stored intervals that are too short when they next come due. Edit the schedule and resume to reactivate them.

## Command syntax

Use `$schedule <when or recurrence> / <objective>` in the destination conversation. The `/schedule` slash command accepts the same argument text. Put spaces around `/`. A one-time task accepts the existing time syntax, including `tomorrow at 9am` or a date and time with an explicit UTC offset.

| Recurrence | Syntax |
|---|---|
| Fixed elapsed interval | `every <amount><s\|m\|h\|d>` |
| Daily | `daily at <HH:MM>` |
| Weekly | `weekly <weekday[,weekday...]> at <HH:MM>` |
| Monthly by date | `monthly <day> at <HH:MM>` |
| Monthly on the last day | `monthly last at <HH:MM>` |
| Annual | `annual <MM-DD> at <HH:MM>` |

Separate recurring options with `;` and supply each at most once.

- `tz <IANA timezone>` sets the schedule's timezone. The default is `America/Detroit`.
- `start <ISO date or date and time>` sets the first future occurrence. A date alone uses the rule's clock time, or local midnight for a fixed interval. An unqualified time uses the schedule's timezone. For a calendar schedule, the first occurrence must match the rule.
- `count <number>` limits the number of execution attempts.
- `until <YYYY-MM-DD or ISO timestamp with offset>` sets an inclusive end. A date includes the whole day in the schedule's timezone. Combine `count` and `until` to stop at the first applicable limit. Omit both for indefinite recurrence.

```text
$schedule tomorrow at 9am / Research recent Immich releases and summarize the changes.
$schedule every 6h ; count 4 / Research the latest telescope launch updates.
$schedule daily at 08:00 ; tz America/Detroit / Summarize recent technology news.
$schedule weekly friday at 15:00 / Summarize this channel's technical discussions from the past week.
$schedule weekly monday,wednesday,friday at 15:00 / Research recent developments for this server's game.
$schedule monthly 15 at 09:00 / Summarize the server's upcoming events.
$schedule monthly last at 18:00 / Summarize this month's significant server discussions.
$schedule annual 12-15 at 09:00 / Research upcoming software releases.
```

Manage your tasks in the same conversation. The list shows the ten most recent owned tasks. Inspection shows the schedule, remaining attempts, latest outcome, and latest confirmed result link when available.

```text
$schedule list
$schedule show 123
$schedule edit 123 objective / Summarize the most important changes and cite the release notes.
$schedule edit 123 schedule / weekly friday at 15:30 ; tz America/Detroit
$schedule edit 123 schedule / daily at 08:00 ; start 2027-06-21 ; count 3 ; until 2027-06-30
$schedule pause 123
$schedule resume 123
$schedule cancel 123
```

Replace `123` with the ID Karn returns. Use a future `start` date. An objective edit keeps the schedule and allowance. A recurrence edit keeps the timezone, remaining allowance, and end unless explicitly changed. `count N` sets the remaining allowance from the time of the edit. `count none` and `until none` clear those limits. A schedule edit can switch between a recurrence and a future one-time schedule. Turning a paused recurrence into a one-time task arms it and requires an active-task slot. Use `cancel` to end an active or paused series. Completed and cancelled records remain available for inspection.

## Occurrences and failures

- Fixed intervals follow elapsed time from the original anchor. Calendar schedules follow local wall time. They skip invalid dates, move a nonexistent time forward by the DST gap, and use the first occurrence of an ambiguous local time.
- After downtime or a quota delay, a due series can run once for its most recent eligible missed slot. Settlement advances to the next aligned future slot. Any slot that comes due while an invocation holds the lease is skipped. Pausing keeps the remaining allowance, and resuming schedules the next future slot without catch-up.
- Karn records and charges one attempt after checking Discord authorization and immediately before starting the agent. Failed model calls, failed delivery, and interruptions after this point consume that attempt. A process can stop between recording the start and sending the first model request. Skipped slots, failed preflight checks, and competing claims use no attempt allowance.
- The worker advances after failures and after recovering expired claims. An in-flight send can leave delivery uncertain. These occurrences are never replayed automatically. A paused task that reaches its end completes, and an expired series does no catch-up work.
- Confirmed Discord permission or destination loss pauses future work when eligible occurrences remain. Restore access and resume in the original conversation. If the conversation is gone, the paused record frees its owner's active-task slot. A temporary Discord outage advances to the next eligible occurrence.
- Edits, pauses, and cancellation invalidate the old version. The old worker holds its lease until it exits or the lease expires. A Discord send already dispatched can still arrive. An obsolete worker cannot settle against the new configuration.

Karn rechecks the owner and destination before starting, then revalidates permissions and applicable sources before delivery. Calendar state, quota timestamps, and the latest outcome are stored. Model outputs and prior conversation state are kept out of subsequent invocations. Guidance on confidential search terms relies on model judgment.

## Staging smoke test

1. From a staging channel with recent discussion, create a two-attempt series and note the returned task ID.

   ```text
   $schedule every 5m ; count 2 / Summarize a recent discussion in this channel and check the project's current public release notes.
   ```

2. Run `$schedule show 123` with the returned ID. After the first result, verify that the message combines Discord and web information, the result link opens, and the remaining allowance is `1`. Use a different account in the channel to verify that it cannot inspect the task.
3. Run `$schedule pause 123` before the next slot. Leave it paused through that slot, then run `$schedule resume 123`. Verify that inspection shows a future aligned slot and the same remaining allowance. After that result, the status should be `completed`.
4. Create another series, then use `$schedule edit 123 objective / Check only the official release notes.` followed by `$schedule show 123`. Verify its ID and next slot are unchanged. Use `$schedule cancel 123` and verify its status and that it sends no result.
5. For a restart check, stop the staging worker until several slots of a due series have passed. After startup, confirm one result followed by the next future slot. In a test channel, revoke the owner's access between runs and verify that the worker pauses the task without starting the model. Restore access to inspect and resume it.
