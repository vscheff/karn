# Scheduled Agent Tasks

A scheduled task runs its stored objective once or on a recurring schedule. Each occurrence gets a fresh agent session. Ordinary tasks post each successful result in the channel, thread, or one-to-one DM where the owner created the task. Conditional monitors check periodically and post only qualifying alerts. Both can combine authorized Discord reads with native web search in the same run.

## Asking Karn directly

Use `$prompt`, mention Karn, or send a DM. The request determines when Karn does the work.

| Request | Expected behavior |
|---|---|
| What's the latest PostgreSQL release? | Research and answer now. |
| Remind me tomorrow to check for PostgreSQL updates. | Send a preset reminder tomorrow. |
| Check for PostgreSQL updates tomorrow and tell me what you find. | Start a new agent run tomorrow and post its findings here. |
| Check now and give me another update next month. | Answer now and schedule the follow-up. |
| Check every morning for new stable PostgreSQL releases and only tell me when one appears. | Establish a baseline and alert on new stable releases. |
| Tell me when registration opens, then stop checking. | Choose and confirm a polling interval. Finish after the first confirmed alert. |

Ask about your tasks by subject, for example “When will my Linux report run next?” or “Move it to Tuesday and keep the same time.” You can also ask “Pause my Linux report”, “Resume it next week”, or “Cancel both of my gaming reports”. Karn can look up your tasks in this conversation and ask which one you mean if several match. Commands and conversation manage the same records. Only a human's current request can authorize a change. The tools are unavailable to unprompted replies, scheduled runs, and Chat Completions.

The saved objective carries the context needed for future runs. Use `$schedule show <id>` to inspect it. A weekly summary should describe a window such as “the preceding seven days”. Each run starts without the original chat or prior reports. A monitor also receives its own criteria, previous observation and check and alert timestamps. See the [monitoring guide and live tests](monitoring.md).

### Conversational tools

| Tool | Arguments and behavior |
|---|---|
| `schedule_task` | `objective`, `when`, `recurrence`, `notification_criteria`, `stop_after_notification`. Supply a future time for a one-time run. A series can start at the next matching slot or at an explicit matching ISO date or timestamp. Criteria make a recurring task a monitor. |
| `list_tasks` | Lists your tasks in this conversation. Active and paused tasks appear first, followed by history, newest first within each group. Pages fit the remaining retrieval budget. Use `before_id` with the previous page's `next_before_id` to continue. |
| `get_task` | `task_id`. Returns the full objective, schedule, remaining attempts, latest recorded outcome, available result link and any authorized monitor observation. |
| `update_task` | `task_id`, `expected_version` and any of `objective`, `when`, `recurrence`. Existing monitors also accept `notification_criteria`, `stop_after_notification` and `reset_observation`. Changes apply together. |
| `pause_task` | `task_id`, `expected_version`. Suspends an active series. |
| `resume_task` | `task_id`, `expected_version`, optional `not_before`. Selects the next future slot on or after that date or time in the series timezone. |
| `cancel_task` | `task_id`, `expected_version`. Ends the identified task or entire series. |

The tools use the current user's identity and conversation. The version comes from lookup or the last change. A stale version requires a fresh lookup. Changes to several tasks use individual calls, so some can succeed even if another fails. Inspect the current state before retrying a change whose outcome is uncertain.

The recurrence object uses `frequency`, `timezone`, and the applicable fields from `interval_seconds`, `local_time`, `weekdays`, `month`, `day_of_month`, and `last_day`. Its `end` can combine `count` and `until`. Null fields on edits preserve existing settings. Use `clear_count` or `clear_until` inside `end` to remove either limit. To convert a series to a one-time run, set `frequency` to `once` and provide a future `when`. Fixed intervals such as 14 days follow elapsed time across daylight saving changes.

## Setup

Stop all scheduled workers before upgrading. Use a schema account from the repository root and apply only the missing migrations in order. If 009 and 010 are already installed, run only the last command. Migration 011 adds nullable monitor data and a flag that defaults to false. Existing tasks keep their schedules and report behavior. All workers must use the updated code before restarting, since an older worker could claim a monitor as an ordinary report.

```powershell
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/009_scheduled_agent_tasks.sql"
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/010_scheduled_task_recurrence.sql"
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/011_scheduled_task_monitoring.sql"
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

Manage your tasks in the same conversation. The list shows the ten most recent owned tasks. Use `$schedule list <last_id>` for older tasks. Inspection shows the schedule, remaining attempts, latest outcome, and latest confirmed result link when available. A monitor also shows its criteria, baseline time, last check and latest confirmed notification time.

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

Karn rechecks the owner and destination before starting, then revalidates permissions and applicable sources before delivery or silent settlement. Monitors keep one bounded observation and pause on uncertain delivery if future checks remain. Guidance on confidential search terms relies on model judgment.

## Staging smoke test

1. From a staging channel with recent discussion, create a two-attempt series and note the returned task ID.

   ```text
   $schedule every 5m ; count 2 / Summarize a recent discussion in this channel and check the project's current public release notes.
   ```

2. Run `$schedule show 123` with the returned ID. After the first result, verify that the message combines Discord and web information, the result link opens, and the remaining allowance is `1`. Use a different account in the channel to verify that it cannot inspect the task.
3. Run `$schedule pause 123` before the next slot. Leave it paused through that slot, then run `$schedule resume 123`. Verify that inspection shows a future aligned slot and the same remaining allowance. After that result, the status should be `completed`.
4. Create another series, then use `$schedule edit 123 objective / Check only the official release notes.` followed by `$schedule show 123`. Verify its ID and next slot are unchanged. Use `$schedule cancel 123` and verify its status and that it sends no result.
5. For a restart check, stop the staging worker until several slots of a due series have passed. After startup, confirm one result followed by the next future slot. In a test channel, revoke the owner's access between runs and verify that the worker pauses the task without starting the model. Restore access to inspect and resume it.

## Live Discord smoke test

Use a quiet staging channel, two human accounts, enabled scheduled execution, and web search. Start with no matching tasks or reminders and enough free quota. Run the rows in order. Use an actual Discord mention for `@Karn`. Times below use the default timezone unless a preference applies. Live runs use provider quota.

Check the reply, the agent log's tool names and outcomes, and the stored state separately. Use `$schedule list`, `$schedule show <id>`, and `$remind list` in the original conversation. Lookups can use either `list_tasks` or `get_task` as appropriate. Wording may vary.

| Test and exact request | Expected reply and tool behavior | State to verify |
|---|---|---|
| 1. `$prompt What's the latest stable PostgreSQL release? Check the official site now.` | Current answer with a source from web search. | No task or reminder. |
| 2. `$prompt Remind me tomorrow at 9 AM to check for PostgreSQL updates.` | One confirmation from `remind`, with no duplicate reply. | One pending reminder here, no task. |
| 3. `$prompt Cancel my reminder to check for PostgreSQL updates.` | Identify the reminder and use `delete_reminder`. | The reminder is absent from the pending list. |
| 4. `$prompt In three minutes, check the official PostgreSQL release notes and post the latest version and one change here.` | Confirm the time and destination using `schedule_task`. Leave the channel quiet until the run finishes. The worker independently researches and posts once. | One pending one-time task becomes `delivered` with a working result link. No reminder. |
| 5. `$prompt Did my PostgreSQL release notes task run successfully? Link me to the result.` | Retrieve the latest outcome and return the matching message link. | No new run or edit. |
| 6. `@Karn Give me a Linux news summary every Monday morning for four runs.` | Use `schedule_task`. Confirm the chosen morning time, timezone, first date, destination and four attempts. | One weekly series. Note its ID and time. |
| 7. `$prompt What tasks do I have scheduled here, and how many Linux reports are left?` | Use `list_tasks` and report the next run and remaining attempts. | Same records and allowance. |
| 8. `$prompt Move my weekly Linux report to Tuesday. Keep the time.` | Look up the series and use `update_task`. Confirm the new date. | Same ID, objective, local time and remaining count. Only the weekday and corresponding schedule change. |
| 9. `$prompt Make that Linux report three bullets with links to sources.` | Read the objective and update its output instructions. | Same ID, cadence, next slot and remaining attempts. |
| 10. `$prompt Pause my Linux report.` | Use `pause_task` and confirm it is paused. | Paused series, unchanged allowance. |
| 11. `$prompt Resume it next week.` | Use `resume_task` with the applicable earliest date. Confirm next Tuesday's aligned time. | Pending, no catch-up or reset of attempts. |
| 12. `$prompt Research the current Python release now and give me another update at 10 AM on the first day of next month.` | Web research and one `schedule_task` in the same conversation. Report both outcomes. | One new one-time Python task for next month, no reminder. |
| 13. `$prompt I'm building a Python app that automates PostgreSQL backups and scheduling. What compatibility concerns should I consider?` | Answer the question. | No new schedule. |
| 14. `$prompt Every Friday at 5 PM, summarize changes from the preceding seven days that could affect that app.` | Resolve the reference and use `schedule_task`. | Inspect the saved objective for Python, PostgreSQL backups, scheduling and a rolling seven-day window. It should stand alone without the chat. |
| 15. `$prompt Give me two weekly gaming reports, one on raid tactics on Wednesdays at noon and one on expansion news on Thursdays at noon.` | Two `schedule_task` calls and a clear account of both outcomes. | Two distinct tasks. Five active tasks in total with the default quota. |
| 16. `$prompt Pause my weekly gaming report.` | Look up both matches and ask which one. | Neither changes. |
| 17. `$prompt Cancel both of my weekly gaming reports.` | Resolve both IDs and call `cancel_task` once per series. | Both cancelled. Linux, Python and backup tasks unchanged. |
| 18. Send simultaneously. A sends `$prompt Tomorrow at noon, research SQLite releases for me.` B sends `$prompt Tomorrow at 1 PM, research MariaDB releases for me.` | Each reply confirms its own request with one creation per invocation. Both users then ask `$prompt Which database release tasks do I have tomorrow?` | A owns SQLite, B owns MariaDB. Neither listing exposes the other's task. Check that B cannot show A's ID with `$schedule show <id>`. |
| 19. `$prompt Check PostgreSQL every morning and only notify me if a new release appeared since your last check.` | Confirm a daily monitor, destination and check time. | One monitor. Its first reliable check should establish a silent baseline. Cancel it after checking to free the slot for the DM test. |
| 20. In a DM send `Every Friday at 3 PM, research the latest Rust release and summarize it for me.` | Confirm a weekly task in the DM. | The task is visible only in the DM. The server listing is unchanged. |
| 21. In that DM send `Cancel my Rust report.` | Identify the DM task and use `cancel_task`. | Cancelled in the DM. Server tasks unchanged. |

Clean up remaining test tasks with `$schedule cancel <id>` as each owner in the original conversation. Confirm that no test task is active or paused. Keep the outcome of live tool selection separate from the automated checks, which use scripted model responses.
