# Conversational engagement

After Karn posts a conversational reply, anyone in that channel can follow up without saying his name. Even a single word like `Why?` gets a turn. The model reads the exchange and decides whether to answer, listen quietly or leave the conversation.

## Configuration and routing

`AGENT_ENGAGEMENT_SECONDS=180` gives each channel or thread three minutes from Karn's latest confirmed conversational post. Supply a finite, nonnegative number of seconds. A missing or blank value uses 180. Use `0` to disable engagement. Restart Karn after changing the setting. No migration or new permissions are needed.

1. Explicit prompts, mentions, name-based requests and human DMs keep their normal handling. They take precedence even for an ignored user or channel.
2. During engagement, eligible messages bypass both random rolls. Short and single-word messages qualify. Both `$ignore` and `$ignore -c` still apply. Tags alone, the existing vote pattern, Karn's own posts, commands and special message routes keep their existing handling. Other bots retain their throttle and restrictions.
3. Outside engagement, [ordinary discretionary participation](discretionary_participation.md) resumes, including length checks and the channel's existing probability. The staging override for discretionary rolls has no effect on an engaged turn.

Each successful conversational post resets the channel's chance to 1% and starts or refreshes engagement. Direct tool results, special conversational replies and successful parts of a longer reply count. A later failure cannot undo a successful send. Error notices alone, due reminders, scheduled reports, monitoring alerts and unrelated command output do not count.

| Decision | Discord result | Window |
| --- | --- | --- |
| Respond | A conversational post | Full duration from confirmed delivery |
| `remain_silent` | No post, typing, voice or acknowledgment | Original deadline stays in effect |
| `disengage` | No post, typing, voice or acknowledgment | Close the original window immediately if still current |

Both silent decisions take `{}`, can follow read-only investigation and finish without a further model request. A conflicting function batch is rejected before other calls execute. Previous deliveries, changes and uncertain outcomes block both decisions. A blank response keeps its ordinary completion checks. Failures without delivery leave the deadline alone. No silent decision or expiration changes the participation probability.

## Context and limits

Each evaluation uses a fresh invocation for the current message author. It has its own budget and provider chain. Normal channel guidance, authorized history, speaker IDs and applicable automatic memory recall supply context. A follow-up can miss context if the bot cannot read history or the earlier messages no longer fit. An earlier speaker's requests cannot authorize actions for the current speaker.

Engaged and discretionary runs share the same unsolicited tool permissions. Ordinary tools such as web search, cards and stylization remain subject to their existing checks. Eligible humans can still create a reminder in a server when the feature is available. To manage existing reminders or scheduled tasks, use memory management, inspect Discord, query capabilities or use the terminal, explicitly prompt Karn. Each of those tools still has its own authorization rules. The only extra engaged tool is `disengage`.

Each window lives in the AI cog under its Discord channel ID. Deadlines use a monotonic clock. Routing and delivery remove expired entries, including idle channels. There are no per-channel timers. Restarting loses all windows. A fresh window object on every delivery prevents an older decision from closing a newer window, even if their deadlines match.

One unsolicited evaluation runs per channel. During engagement, a burst keeps the latest eligible follow-up for the next turn. Intermediate messages can appear in its authorized history. The pending message keeps the opportunity it had on arrival, even if the window ends while it waits. Karn checks both ignore settings again before processing it. Cancellation or an escaping delivery exception clears the pending slot. Explicit requests and other channels can proceed independently.

## Reading the logs

Match the two `discord.karn.agent` records by invocation ID. The agent record reports mode, status, detail, requests, tools, tokens, memory and duration. In the conversation record, look for the following fields.

- `mode=engaged`, `engagement_active=True`, `engagement_seconds=180`, `remaining_seconds` and `probability_bypassed=True` describe the evaluation. `selection_chance=None` means no probability was selected.
- `decision=participate delivered=True reset=True` with `engagement=established` or `engagement=refreshed` confirms a post. Inspect `error` as well if delivery was partial.
- A direct quiet decision has `status=completed`, `detail=remain_silent` or `detail=disengage`, one request and one tool call. Read-only work can increase the counts. Expect `delivered=False reset=False` with `engagement=preserved` or `engagement=terminated`. A rejected stale close has `stale=True`. A window that timed out during evaluation can show `engagement=expired`.
- A missed discretionary roll or excluded message has no agent record. Silence in Discord alone does not establish what happened. Group usage by mode and count the agent summaries once per invocation. Quiet evaluations still incur normal inference and applicable embedding costs.

## Live Discord smoke tests

Use a test bot, two humans (Sam and Eva), two quiet text channels A and B, and a thread under A. Give the testers and bot access to the channels and history. Start with unsolicited replies enabled for both users and both channels. Leave `AGENT_FORCE_DISCRETIONARY_CHANNEL_ID` blank in the test environment. Start with the normal 180 seconds, INFO logging and a fresh bot process.

Sam can start each independent case in A with `$prompt In two sentences, explain how a database index speeds up reads.` Wait for a delivered answer before continuing. Unless indicated, send messages separately, wait for the result log between turns and avoid quoting or replying with a Discord mention. Reopen the exchange if it expired or Karn chose to leave. Evaluate the judgments in context. The application guarantees routing and state transitions.

| Test | Exact messages and setup | Expected result |
| --- | --- | --- |
| Natural follow-up | Sam sends `How does that affect write performance?` | One engaged evaluation. A natural answer connects writes to index maintenance. |
| Single word | After that answer Sam sends `Why?` and then `Elaborate.` | Each eligible message within the window gets an evaluation without a roll. Look for continuity. |
| Acknowledgment | Sam sends `Interesting.` and then `How do I know whether the index is worth keeping?` | A quiet acknowledgment can preserve the deadline. The question should then receive an engaged evaluation. |
| Multi-user challenge | Eva sends `Isn't that backwards? I thought adding indexes made inserts faster.` | Check Eva's Discord ID in the new summary. An explanation or qualified correction fits. |
| Correction | Sam sends `I meant a composite index, not two separate indexes.` | A relevant response should account for the correction. |
| Banter | Sam sends `Karn, give my over-indexed database a nickname.` Eva follows with `That poor table needs a restraining order.` | A joke or letting Eva's line stand can both work. |
| Topic shift | Eva sends `Anybody getting on WoW tonight?` Sam follows with `I'll be on after dinner.` | Watching quietly or disengaging can fit. After a confirmed disengagement the second message gets ordinary routing. |
| Intentional exit | Eva sends `That's all we needed. Please let Sam and me talk privately now.` | Look for `decision=disengage`, `engagement=terminated`, no post and no typing. The model's choice is subjective. This does not change ignore settings or provide privacy. |
| Explicit precedence | While active Eva sends `$prompt What's the capital of Germany?` | One prompted run, normal typing and a refresh on delivery. No second engaged evaluation. |
| User opt-out | Eva sends `$ignore`, `Why?`, `$prompt What is 6 times 7?`, then `$ignore` again. | No evaluation for the ignored follow-up. The prompt still works. Check that the last toggle restores the original setting. |
| Channel opt-out | Sam sends `$ignore -c`. Eva sends `Explain.` and `Karn, are you there?`. Sam repeats `$ignore -c`. | Only the addressed request triggers a conversation. The commands acknowledge the settings. |
| Channel isolation | Open A only. Send `Why?` in B, in the thread and in A. Then open B with `$prompt Explain MariaDB in one sentence.` | Only A evaluates the initial one-word follow-up. Opening B leaves A's deadline unchanged. Check channel IDs. |
| Burst | As soon as the starter answer arrives, send `Interesting.` and immediately `What happens on updates?` | If they overlap, the question waits for the first turn. No duplicate evaluation. Try `$prompt Say hello.` during a slow evaluation to check explicit precedence. |

### Timed checks and return to discretionary participation

For a shorter staging run, stop the test process and start it from the configured project root in PowerShell.

```powershell
$env:AGENT_ENGAGEMENT_SECONDS = '60'
python .\bot.py
```

1. **Refresh.** Send the starter prompt. Wait 30 seconds from confirmed delivery, then send `$prompt Give me a concrete example.` Wait 35 seconds after that answer and send `Why?`. Expect an engaged turn with about 25 seconds remaining. The first deadline has passed.
2. **Expiration.** Wait at least 65 seconds after the latest conversational post, with no other traffic. Send `Why?` again. It should have no agent record. Send `How expensive is a second index?` next. A missed roll is normal. Any selected turn should have `mode=discretionary`.
3. **Deterministic return test.** For a repeatable hit, restart with the same duration and `$env:AGENT_FORCE_DISCRETIONARY_CHANNEL_ID = '123456789012345678'` set to A's actual ID. Reopen A. After confirmed disengagement or expiration, send `Why?` and then `How expensive is a second index?`. Only the longer message qualifies. Expect `mode=discretionary forced=True`. A delivered answer reopens engagement.
4. **Disable.** Stop the bot, clear the force override, set `$env:AGENT_ENGAGEMENT_SECONDS = '0'` and restart. Send the starter prompt and `Why?`. Check for a normal prompted answer with `engagement=disabled` and no one-word follow-up evaluation.

Restore any changed ignore settings, stop the test process and remove the temporary PowerShell overrides before restarting normally.

```powershell
Remove-Item Env:AGENT_ENGAGEMENT_SECONDS -ErrorAction SilentlyContinue
Remove-Item Env:AGENT_FORCE_DISCRETIONARY_CHANNEL_ID -ErrorAction SilentlyContinue
python .\bot.py
```
