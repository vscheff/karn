# One-Time Scheduled Agent Tasks

Scheduled tasks run the stored objective once and post a bounded text result in the channel, thread, or one-to-one DM where the owner created it. The worker uses the existing agent loop with its own execution budget and tool allowlist.

## Setup

Apply the additive migration with a schema account from the repository root. The Karn runtime account needs `SELECT`, `INSERT`, and `UPDATE` on `ScheduledAgentTasks`.

```powershell
mariadb -u YOUR_SCHEMA_USER -p discord -e "source setup/migrations/009_scheduled_agent_tasks.sql"
```

Set `SCHEDULED_TASKS_ENABLED=true` and restart the bot to enable creation and execution. The default is `false`. Listing, inspecting, and cancelling existing tasks are available when execution is disabled.

| Setting | Default | Scope |
|---|---:|---|
| `SCHEDULED_TASKS_MAX_PENDING_PER_OWNER` | 5 | Active tasks per owner across destinations |
| `SCHEDULED_TASKS_MAX_RUNS_PER_HOUR` | 12 | Claims across workers sharing the database, over a rolling hour |
| `SCHEDULED_TASKS_MAX_REQUESTS` | 16 | Model requests per run |
| `SCHEDULED_TASKS_MAX_TOOL_CALLS` | 32 | Custom tool calls per run |
| `SCHEDULED_TASKS_MAX_SECONDS` | 240 | Agent execution time per run, with separate time for authorization and delivery |

Each worker runs at most one scheduled invocation at a time. A database claim prevents duplicate execution of a task across workers.

## Commands

- `$schedule tomorrow at 9am / Research recent Immich releases and summarize the changes`
- `$schedule list` shows the ten most recent owned tasks in this conversation.
- `$schedule show 123` shows the objective, timestamps, outcome, and the result link when available.
- `$schedule cancel 123` cancels the task up to the start of delivery.

The slash command takes the same argument text. Enter local times in `America/Detroit` or include a time offset. Karn verifies the owner and destination again before it starts work and before posting. Text web search and authorized Discord reads can be combined in one run, subject to the deployment's existing tool configuration. Discretion about confidential search terms is model guidance.

## Downtime and failures

An unclaimed task that came due while Karn was offline can run after restart. An expired claim becomes interrupted, or delivery uncertain if posting had begun. These attempts remain available for inspection. A send already in flight can still arrive during a shutdown or permission change.

On staging, schedule a short Discord-and-web research task, then inspect its recorded result. Try inspecting it from a different account and conversation. Cancel another task before it is due and verify its retained status.
