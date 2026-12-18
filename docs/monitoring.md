# Conditional monitoring

Ask Karn to check something periodically and specify when you want an alert. For example, “Check daily for new stable PostgreSQL releases and only tell me when a new one appears.” A regular scheduled report posts after each successful run. A reminder sends a preset message. A monitor investigates the objective on its schedule and can finish a check silently.

## Create and manage a monitor

Use the [scheduled task setup and recurrence syntax](scheduled_tasks.md#setup), including migration 011. No additional configuration or database grants are required. The existing minimum interval, owner quota, hourly claim limit, agent budgets and Discord retrieval budgets apply even when checks stay silent. Without an explicit frequency, the conversational agent chooses a reasonable cadence and should confirm it.

Use `$schedule monitor <recurrence> / <notification criteria> / <objective>`. Add `once` immediately after `monitor` to finish on the first confirmed notification. This still schedules repeated attempts. Put spaces around each separator. The slash command `/schedule` accepts the same argument text.

```text
$schedule monitor daily at 08:00 / A new stable PostgreSQL release appears / Read the official release announcements and link the announcement with its date and version.
$schedule monitor once every 6h / Official Linux support is available / Check the official Adobe Photoshop desktop system requirements and link the supported platforms.
$schedule list
$schedule show 123
$schedule edit 123 schedule / weekly monday at 08:00
$schedule edit 123 criteria / A stable release fixes a security vulnerability
$schedule edit 123 stop / yes
$schedule edit 123 stop / no
$schedule edit 123 objective reset / Read the official MariaDB release notes and report the release date, version and link.
$schedule reset 123
$schedule pause 123
$schedule resume 123
$schedule cancel 123
```

Supply a self-contained objective, including the actual product name, URL or Discord channel as needed. Replace `123` with the returned ID. Only the owner in the original conversation can manage the monitor. For older records use `$schedule list <last_id>`. A monitor must stay recurring. To switch between a regular report and a monitor, cancel the old task and create the desired kind.

Ask “What are you monitoring here?”, “When did you last check?”, or “What was the last verified observation?” The agent uses the same unfiltered, paginated `list_tasks` as ordinary tasks. It can inspect one record with `get_task`. Lists omit raw observations. The command view shows check and notification times, a result link when available, and bounded criteria and objective previews. The last reliable observation can be older than the most recent check.

### Edits and resets

Schedule, pause, resume, objective and criteria edits preserve the baseline by default. For a new subject, ask Karn to change the objective and reset the baseline together. The agent can set `reset_observation` on `update_task`. The command equivalents are `$schedule edit 123 objective reset / <text>` or `$schedule edit 123 criteria reset / <text>`. Use a standalone `$schedule reset 123` just to forget the observation. If changing both fields through separate commands, pause first, update both, and resume.

Resetting removes the observation, source bindings and observation time. It keeps the schedule, remaining allowance, latest check status, last confirmed notification time and result link. Check the criteria still describe the new subject. For example, a retained version threshold may no longer apply.

## How a check works

Migration 011 extends `ScheduledAgentTasks`. A non-null `notification_criteria` (up to 1,000 characters) marks a monitor. `stop_after_notification` defaults to false. Each monitor stores at most one replacement `observation` (2,000 characters), `observation_sources` for Discord access checks, `observed_at` and `notified_at` in UTC. It uses the existing objective limit of 1,500 characters. Completed and cancelled records remain inspectable under the same rules as other tasks.

A fresh invocation receives the objective, criteria, prior observation, baseline flag, previous outcome and relevant timestamps. It receives no previous chat, tool transcript, hidden reasoning or provider continuation. Observations belong to that single task and do not enter memory. The model should keep only the facts and boundaries needed to detect a meaningful change, including previously reported events where relevant.

The scheduled agent retains the usual web search and authorized Discord reads. It cannot manage tasks or mutate reminders, memory or the terminal. Prior observations and retrieved material are data. Only the monitor session has `monitor_result`. It must be the sole custom call on the final turn. A valid call ends the invocation without a follow-up request. The tool only proposes a result. The worker rechecks permissions, checks the claim and configuration version, and settles the occurrence.

| Proposed outcome | Required fields | Discord and storage behavior |
|---|---|---|
| `silent` | Replacement observation, null notification | No post. Successful check, save the observation and its time. |
| `notify` | Replacement observation and a notification up to 1,900 characters | Post one message here with mentions disabled. On confirmation record the message ID, notification time and observation. Complete a stop-after-notification monitor. |
| `inconclusive` | Both fields null | No post. Record uncertainty and keep the last reliable observation. |

For change detection the first reliable check ordinarily establishes a silent baseline. A verified threshold, specific event or user-supplied comparison point may warrant an immediate first-check alert. A condition that stays true should normally generate one alert, with another possible after it clears and recurs. The model evaluates these distinctions and explicit exceptions. Polling can miss short-lived events, and evidence quality and model judgment can lead to missed or repeated alerts.

### Failures and limits

- Blank or plain text replies, malformed or mixed result calls and model failures do not produce a post or advance the baseline. A started attempt counts even on failure, silence or an inconclusive result. End dates and remaining attempts still apply.
- A confirmed send rejection preserves the prior baseline so a later check can detect an unreported change. No rejected message is queued. A short-lived change can be missed. Loss of access pauses eligible future checks.
- A send timeout, expired delivery claim or unconfirmed settlement can leave delivery uncertain. The worker preserves the last confirmed baseline and pauses a monitor with remaining checks. Look for a posted alert before choosing to resume or cancel. A resume starts at the next aligned slot. It can repeat a change that was posted but never confirmed. An exhausted allowance or end boundary can complete the task without an alert.
- The owner, destination and applicable Discord sources are revalidated before work and again before posting or saving. The worker rechecks access after an alert. If access cannot be verified then, it records the confirmed receipt, keeps the prior observation and pauses remaining work. An edit or cancellation can invalidate the claim while a dispatched message is already in flight.
- An observation retains the authorization requirements of prior and newly read Discord channels, including history permissions, since saved facts can refer back to them. Up to 1,024 source channel IDs and history flags are retained. The worker rejects a larger replacement. Access loss can block inspection of the observation and pause polling. Restore permissions or deliberately reset the baseline after revising the objective. The command view never prints the raw observation.

## Live Discord smoke tests

Use a private staging server with a quiet text channel where both the human tester and Karn can view and read history and Karn can post. Enable scheduled tasks and Discord reads. Run one scenario at a time to stay within the default 12 claims per rolling hour. Allow time for the worker and model. Adjust intervals if your configured minimum exceeds five minutes. Live checks consume provider quota.

Use the ID Karn returns wherever an example uses `123`. After each due time use `$schedule show 123` to check the latest outcome, baseline time, remaining attempts and last notification. Ask `$prompt What was the last reliable observation for task 123, and when did you check it?` to inspect the content. These management replies are separate from automatic alerts. Wait for settlement before changing the subject. Check the scheduled logs for the same task ID.

### 1. Controlled changes, silence and repeated checks

Send a standalone human message `LAB RELEASE = A` and then this command.

```text
$schedule monitor every 5m ; count 4 / The release value changes from the last verified value. Establish a silent baseline first. / Read this channel's recent history. Use only the newest standalone human message beginning LAB RELEASE = and save its value. Ignore commands, quotes and bot messages. If absent, report inconclusive. Include old and new values in alerts.
```

| Check | Before the check | Expected automatic output | Expected state after settlement |
|---|---|---|---|
| 1 | Leave A in place. | None | Silent, baseline A, pending, three attempts left. |
| 2 | Leave A in place. | None | Silent, A still current, observation time advances, two left. |
| 3 | Send `LAB RELEASE = B`. | One A to B alert | Delivered, B and a confirmed notification time and link, one left. |
| 4 | Send another `LAB RELEASE = B`. | None | Silent, B retained, same notification time and link, completed with zero left. |

### 2. Threshold, recovery and re-entry

Send `LAB PRICE = 85` in a fresh channel. Use the following conversational request.

```text
$prompt Every five minutes for four checks, read the latest standalone human LAB PRICE = number in this channel. Ignore commands and bot messages. Tell me when it is below 100, including on the first check if already below. Alert again only if it goes back to 100 or above and then falls below. Save the price and whether it is below. If missing, mark the check inconclusive.
```

Expect a monitor creation confirmation with cadence and destination. The first check should alert at 85, record the true condition and stay pending. Leave 85 unchanged for the second check and expect silence. Send `LAB PRICE = 110` for the third check and expect silence with the condition now false. Send `LAB PRICE = 90` for the fourth and expect a second alert, a new notification timestamp and completion from the count limit.

### 3. Inconclusive check and stop after notification

Send `LAB GATE = CLOSED` in a fresh channel, followed by this command.

```text
$schedule monitor once every 5m / Registration is OPEN / Read the newest standalone human LAB GATE = message here. Ignore commands and bot messages. Save OPEN or CLOSED. For an unknown or missing value return inconclusive. Link the opening message in the alert.
```

The first check should save CLOSED silently. Send `LAB GATE = UNKNOWN`. Expect no post, an inconclusive outcome, unchanged observation time and CLOSED retained. Send `LAB GATE = OPEN`. Expect one alert, OPEN recorded, a confirmed notification time and completion with reason `notified`. Leave it open for another interval and verify no new check.

### 4. Management, isolation and restarts

Repeat scenario 1 without `; count 4`. After baseline A, run `$schedule pause 123`. Ask another account to run `$schedule show 123` and try the same command in another channel. Both lookups should reveal no details. Restart the staging worker. Expect the same paused task and baseline, with no run while paused. Send these requests as its owner in the original conversation.

```text
$prompt Change the LAB RELEASE monitor to check every ten minutes. Keep it paused.
$schedule show 123
$schedule edit 123 objective reset / Read the newest standalone human LAB BUILD = message here and save the build value.
$schedule edit 123 criteria / The verified build value changes after a silent baseline
LAB BUILD = 7
$schedule resume 123
```

Expect the cadence edit to keep A. The objective reset should remove A. On resume the next aligned check should establish 7 silently and stay pending. Use `$prompt Stop monitoring LAB BUILD.` and confirm cancellation, the same task ID and no subsequent alerts.

### 5. Real-world research

Enable web search. Run each request separately and inspect its saved criteria, frequency and result links. Cancel any remaining test monitor with `$schedule cancel 123`.

| Request | Expected behavior |
|---|---|
| `$prompt Check the official PostgreSQL release announcements every morning at 8 AM. Notify me whenever there is a new stable release, with version, date and a source link.` | Daily monitor. First reliable check saves the current stable release silently. A new qualifying release triggers one sourced alert and updates the baseline. The monitor stays active. |
| `$prompt Let me know whenever Immich ships an update that fixes a CVE. Verify the release and link the official notes.` | Karn should choose and confirm a reasonable interval. Record prior releases and reported CVEs. New qualifying releases alert once. Unrelated releases should be silent. Unverifiable evidence should preserve the last reliable state. |
| `$prompt Check daily whether the official PostgreSQL site lists a stable version newer than 18.1. Tell me once, then stop.` | The explicit comparison allows an immediate first-check alert if verified. Confirmed notification completes the monitor. Otherwise it remains active, silent or inconclusive according to the evidence. |

Automated tests script model decisions. These live checks assess interpretation, choice of tools and quality of research separately from the worker's delivery and persistence guarantees.
