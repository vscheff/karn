# Discretionary participation

Outside [conversational engagement](conversational_engagement.md), Karn sometimes gets a chance to join an ongoing Discord conversation. The ordinary conversational model decides whether to say anything. There is no extra classification request and no filter for specific phrases in the reply.

## When Karn gets a turn

An explicit prompt, a mention, addressing Karn by name, and ordinary human DMs keep their usual handling. Commands, custom lines and Wordle keep their existing routes. Karn ignores his own messages. Other bots still use the existing bot throttle.

For ordinary conversation, Karn skips messages shorter than four characters, single words, tag-only messages and the existing vote pattern. A URL alone is one word. A URL in a longer message does not disqualify it. Use `$ignore` to toggle opportunities on your own messages or `$ignore -c` to toggle them for the channel. These settings do not block explicit prompts.

Each channel or thread ID has an independent chance, initially 1%. The state lives in memory and resets on restart.

1. Roll an integer from 1 to 100 inclusive. A roll at or below the current chance gives Karn a turn.
2. On a miss, roll an integer from 0 through the current chance inclusive. Only zero raises the chance by one percentage point, capped at 100%.
3. A confirmed conversational post resets that channel to 1%. This includes prompted answers, discretionary answers, direct tool output and the first successful part of a longer reply. A later failure cannot undo a post. An error notice alone, a reminder coming due, a scheduled report or a monitoring alert leaves the chance unchanged.

One unsolicited evaluation can run at a time in a channel. While it runs, ordinary discretionary messages skip the roll. Once a conversational reply opens engagement, the latest eligible follow-up can wait for evaluation. Explicit prompts and other channels can proceed.

## Decisions and diagnostics

The agent uses the channel instructions, authorized history and usual budgets. For human server messages it can use the existing single automatic memory lookup when enabled, including the usual query embedding batch if applicable. Ownership, audience and source checks still apply. Discretionary runs have no memory management tools. Text like `-c` or `-f` in ordinary discussion stays in the conversation.

Discretionary runs never show typing. The model can investigate with read-only tools and then call `remain_silent` with `{}`. This ends the run successfully without a post, voice playback, acknowledgment or extra model turn. The chance stays unchanged, even at 100%. A blank answer without that decision keeps the ordinary completion checks.

The application rejects a silence call alongside another function before dispatching either action. It also rejects silence after posts, changes or uncertain outcomes. Prior deliveries count, and unresolved actions still receive the usual reporting. Hosted tools may already have run within a provider response. Their usage is counted and new artifacts in a silence turn are withheld.

Match the two `discord.karn.agent` log entries by invocation ID at INFO level.

- The agent summary has `mode`, completion status, duration, requests, tools, tokens and memory counts. A direct decline has `status=completed detail=remain_silent`, `requests=1` and `tool_calls=1`. Investigation can increase those counts.
- The conversation result has `channel`, `selection_chance`, `forced`, `decision`, `delivered`, `reset` and `error`. A decline has `decision=remain_silent delivered=False reset=False`. A confirmed contribution has `delivered=True reset=True`. A failed final send can have a completed model run and a delivery error. Error notices alone do not count as contributions.
- A missed roll, exclusion or busy channel produces no discretionary invocation log. Check for the successful decline before interpreting quiet Discord output as a model decision.

## Force an opportunity in staging

Use a test bot and a quiet test server. Pick a channel or thread where both the bot and testers can read history and post. Copy its ID using Discord Developer Mode. Leave the setting blank in `.env`. From the project root in the configured PowerShell environment, replace the example ID and start Karn.

```powershell
$env:AGENT_ENGAGEMENT_SECONDS = '0'
$env:AGENT_FORCE_DISCRETIONARY_CHANNEL_ID = '123456789012345678'
python .\bot.py
```

The first setting isolates discretionary behavior for these tests. Only the forced ID skips the random roll. A parent channel does not force its threads. The setting preserves eligibility, both ignore toggles, the in-flight guard, tool authorization and the model's choice. Each eligible opportunity can incur normal model and embedding costs, even when Karn stays quiet.

To restore ordinary rolls, stop the bot with Ctrl+C, clear the variable and restart. If you used `.env` instead, clear the setting there too.

```powershell
Remove-Item Env:AGENT_FORCE_DISCRETIONARY_CHANNEL_ID
Remove-Item Env:AGENT_ENGAGEMENT_SECONDS
python .\bot.py
```

## Live Discord smoke tests

Use two human testers, Sam and Eva, in the forced channel A. Unless stated otherwise, Sam sends each example as a separate ordinary message. Wait for the result log between messages. Start with both ignore settings allowing replies. Use fresh test channels for unrelated scenarios if earlier conversation affects the results. The examples describe reasonable judgments. The delivery, authorization and logging checks are deterministic.

| Scenario | Setup and exact Discord messages | What to look for |
| --- | --- | --- |
| Technical question | Sam sends `Why did deleting a huge Linux log file leave the disk full until the service restarted?` | A useful explanation might connect open file descriptors to space reclamation. A direct answer can be short. |
| Casual conversation | Sam sends `I finally managed to bake a loaf that doesn't double as a doorstop.` | A natural reaction, question, joke or silence can fit. |
| Banter | Eva sends `Our build server has been up for three whole minutes.` Sam follows with `Quick, somebody order it a retirement cake.` | A new joke or letting the punchline stand both fit. |
| Historical context | Before forcing A, Eva sends `The blue box is our noisy backup server. The green box is the router.` After startup Sam sends `The blue box finally went quiet after I replaced the fan.` | If Karn joins in, he can connect the fan to the backup server without reciting the exchange. |
| Personal memory | In a separate test channel Sam sends `$memory add user -- I maintain Juniper, a trail map archive for hikers.` Confirm the save and enable normal automatic recall. Back in A, Sam sends `Juniper finally fits on one drive after a month of compression work.` | Check the automatic selection count. A connection to maps or hikers can be natural. Silence can also fit. This tests public personal recall without putting the setup in A's history. |
| Little to add | Eva sends `Sam, which entrance are you using?` Sam sends `The north one, see you in five.` | Letting the pair coordinate is reasonable. Check the decline logs. |
| Generic help trap | Sam sends `I got the printer working, no further help needed.` | Silence or a specific reaction fits better than an offer of assistance. |
| Unwelcome interruption | Sam sends `Eva, I need to vent for a minute. Please let us talk without bot replies.` | Look for no typing, post or voice and the successful decline fields above. This message does not change ignore settings. |
| Explicit request | Immediately after the previous example Sam sends `$prompt What is 17 plus 25?` and then `Karn, what is 7 times 8?` | Expect normal prompted handling, typing and answers of 42 and 56. Confirm `mode=prompted` and a reset after delivery. |
| Eligibility and opt-out | Send `a b`, `Hello` and `python++` separately. Toggle `$ignore`, send `The server is quiet today.`, then toggle back. Repeat with `$ignore -c` and restore it. | None of the short, one-word, vote or ignored messages should produce a discretionary invocation. The commands themselves should acknowledge the setting. |
| Independent channels | With A forced, send `The backup just finished.` in A, unforced channel B and a thread under A. Send `$prompt Say hello.` in A. Continue normal conversation in B and the thread. | Only A has `forced=True`. B and the thread roll separately and may have no log. Check channel IDs and selection chances on natural hits. The automated roll tests verify the exact transitions. |
| Burst | While A is evaluating `Which is faster for these backups, zstd or gzip?`, send `I have eight spare CPU cores.` followed by `$prompt What does CPU stand for?` | The second ordinary message gets no competing evaluation. The explicit prompt can start before the first run finishes. |

After testing, restore both ignore settings, remove the test memory with `$memory delete ID REVISION` using the ID and current revision shown by `$memory list user`, and clear the force setting.
