# Karn logging and usage accounting

## Local logs

Start Karn as usual from the repository root with `python3 bot.py`. The bot uses discord.py's normal console formatter, levels and local timestamps. File logging covers INFO and above from `discord.karn` and its children, including agent, reminder, scheduling, memory, maintenance and inference events. The file uses UTC and UTF-8. Normal application exceptions can include multi-line tracebacks. Raw command prints, unrelated discord.py traffic and third-party HTTP logs stay out of the file.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `KARN_LOG_ENABLED` | `true` | Use `false`, `no`, `off` or `0` to disable file output |
| `KARN_LOG_PATH` | `logs/karn.log` | Absolute path or path relative to the repository root on either OS |
| `KARN_LOG_MAX_BYTES` | `10485760` | Positive rotation target in bytes per file |
| `KARN_LOG_BACKUPS` | `5` | Retain 1–100 numbered backups, newest first |

Restart after changing these settings. Defaults keep about 60 MiB per destination, including the active file. Rotation appends across restarts and occurs between records. Large records or multibyte text can exceed the target. Retention depends on volume. Archive protected copies before the oldest file rolls off. Lowering the backup count does not remove older higher-numbered files.

Use **one writer per destination**. The standalone maintenance CLI uses a sibling file (`logs/karn.maintenance.log` by default). Serialize manual runs or assign each concurrent worker a distinct `KARN_LOG_PATH`. Avoid external rotation of these files. Missing parent directories are created. New files request owner-only permissions on POSIX. Check existing permissions or Windows ACLs yourself. Keep custom paths outside Git or under the ignored `logs/` directory. Existing summaries include Discord IDs and operational metadata. Restrict the raw logs and share only the aggregate JSON.

Invalid settings or an open failure produce a console warning. A write or rotation failure disables that file handler after one warning. Correct the destination, permissions or free space and restart. The bot continues to log to the console. A crash before emission, disabled logging, lost rotations or a failed sink can leave gaps.

## What a record means

Count only `discord.karn.usage Inference` records. Each is one line of JSON emitted when a single SDK call returns or raises, before downstream validation, tool handling and delivery. Several tools in one response still produce one generation event. Agent totals, individual tool outcomes, delivery lines, maintenance summaries and nested automatic memory counters are observations for reconciliation. **Never add them to event totals.**

Version 1 includes UTC completion time, unique event ID, optional internal parent ID, one-based index within the relevant operation series, mode, purpose, API, requested and resolved model, returned tier, provider seconds, status, sanitized error category/HTTP status, usage presence and coverage. Generation includes actual effort, verbosity, tool count, hosted categories and whether `previous_response_id` was used. Chat continuations carry messages and have `continued=false`. DMs use prompted mode. No prompt, tool content, external IDs, generated text or exception bodies are needed. An abbreviated, redacted event follows.

```json
{"v":1,"time":"2026-12-22T00:00:00+00:00","event":"<redacted>","parent":"<redacted>","mode":"engaged","purpose":"initial","index":1,"api":"responses","model":"gpt-6-luna","resolved":"gpt-6-luna","tier":"default","effort":"low","verbosity":"low","continued":false,"tool_count":2,"hosted":[],"seconds":1,"status":"completed","error":null,"usage_present":true,"coverage":"reported","input":100,"cached":10,"writes":30,"writes_30m":20,"writes_12h":10,"ttl_detail":"reported","ordinary":60,"output":20,"reasoning":8}
```

| Activity | Measurement and limits |
| --- | --- |
| Responses and Chat Completions | Initial, continuation, independent stylization and maintenance generation requests. Modes include prompted, discretionary, engaged, scheduled, monitoring and maintenance. A completed SDK response may still fail validation or delivery. |
| Embeddings | One record per submitted batch with input count and returned prompt tokens. Purposes include initial retrieval, explicit search, sync after saves/updates or maintenance, and backfill. Cache hits without a call add nothing. Direct commands may have no parent. |
| Web and image research | Only `tool_usage.web_search.num_requests` supplies billable counts. Opening pages or counting local actions cannot establish charges. Use returned model tokens for context and add only the search fee. No second estimate of search text. |
| Native images | Separate `tool_usage.image_gen` totals, text/image inputs, cached modalities and output details when present. The provider may omit calls with incomplete usage. Missing cache details can leave input unpriced. |
| Code Interpreter | Auto versus reuse request, action and observed container ID presence only. These cannot establish session boundaries, duration or billing. |
| Direct images | `$generate` records one `images` event per SDK request with the requested image count, model, outcome and available image token counts. The analyzer uses the configured model's default image rates. Missing cache details leave input unpriced. |
| Speech | TTS counts submitted Unicode characters. SDK-internal transport retries are invisible at the application boundary. |

`null` means unavailable. Zero requires a reported count or a consistent derived partition. `reported`, `partial`, `invalid`, `missing` and `unmetered` distinguish core usage coverage. Optional fields have their own reported counts. Chat lacks the Responses TTL breakdown. For Luna, ordinary input equals total input minus cached reads and aggregate writes when all three are consistent. TTL counts split the writes. Reasoning is already included in output. The existing agent and maintenance summaries retain their cumulative totals and add `usage_coverage` counts. A timeout or cancellation can be billable. An outer deadline can appear as cancellation at the SDK boundary. No event is emitted for work skipped before a provider call.

## Run the analyzer

From the repository root on Debian, use Python 3.11 or newer. No bot startup, credentials, database, provider or other network access is involved. The CLI reads the default active file when no paths are supplied. For a custom destination, pass the actual paths. On Windows use `python -B -m src.usage_report` and supply individual paths or pipe text to `-`.

```bash
python3 -B -m src.usage_report
cat logs/karn.log | python3 -B -m src.usage_report -
python3 -B -m src.usage_report --prices setup/usage_prices.json \
  --start 2026-12-22T00:00:00Z --end 2026-12-23T00:00:00Z \
  logs/karn.log* > /tmp/karn-usage-example.json
```

Use explicit timezone offsets. Start is inclusive and end exclusive. The event timestamp selects attempts. Include adjacent rotations for joins across the boundary. Summary-only records without an unambiguous timestamp cannot be placed into a dated window. Overlap is safe because event IDs are de-duplicated. Historical summaries contribute only separate counts. Truncated or invalid event lines are counted and skipped. Quality diagnostics cover the supplied files, including malformed lines that cannot be dated.

- Start with `quality`, `observed`, `coverage`, `reported_counts` and `unpriced_components`. A parent spanning the interval can cause a count mismatch. A missing summary, delivery or settlement is a gap in the evidence.
- `all` includes every operation, so its input tokens include embeddings. Use `generation` for generation-only comparisons. `by.api`, `by.purpose`, `by.mode`, `by.mode_purpose`, `by.round`, `by.model` and `by.outcome` are overlapping views. Compare engaged/initial with engaged/continuation. Unrecognized model labels are grouped as other.
- Ratios divide summed reads or writes by summed input over requests reporting both counts. Inspect each denominator. Distributions give sample size, median and nearest-rank p95. Requests per parent count generation calls only, including isolated stylization and maintenance groups.
- `parent_outcomes` counts each correlated parent once. `by.outcome` includes its associated work and costs. Inspect `remain_silent`, `disengage`, `monitor_silent`, `inconclusive`, failures, delivery uncertainty and unknown separately. A delivery receipt cannot establish objective quality. Standalone work has no parent.

An excerpt from a synthetic two-round report with explicit split writes and the example prices follows.

```json
{
  "currency": "USD",
  "parent_outcomes": {"remain_silent": 1},
  "all": {
    "attempts": 2, "generation_parents": 1, "usage_present": 2,
    "known_totals": {"input": 1000, "cached": 510, "writes": 60, "ordinary": 430, "output": 40, "reasoning": 16},
    "cache": {"cached": {"requests": 2, "input": 1000, "fraction": 0.51}, "writes": {"requests": 2, "input": 1000, "fraction": 0.06}},
    "provider_seconds": {"n": 2, "p50": 2, "p95": 3},
    "estimated_subtotal": 0.0000781, "unpriced_attempts": 0
  }
}
```

## Pricing and reconciliation

Omit `--prices` for counts only. Copy [the dated example](../setup/usage_prices.json) and pass a different file to reprice the same logs. The bot never reads it. Keep currency, effective date and source URLs. Generation and image token rates are keyed by model then service tier and expressed per million. Use exact returned generation model and tier keys. The hosted image model comes from the tool configuration. Set `long_above` and long multipliers only for models with a threshold. The example applies the higher rates to the entire **individual** Luna request above 272,000 input tokens including cache hits. Version 1 requests no retention override. For Luna aggregate writes without TTL details the estimate uses the documented default 30-minute rate. An invalid split stays unpriced.

Embedding rates use the returned model per million tokens. Speech uses the configured model per million characters on completed calls. Search rates are per thousand billable searches. Image rates distinguish text, pixels, cached text, cached pixels and image output. The example image model outputs images only. Missing rates, uncertain units, unsupported models or tiers, and containers remain unpriced. A partially priced attempt contributes known components and an unpriced count. The subtotal excludes discounts, regional premiums and account-specific adjustments. Split windows when prices change.

Compare against the [OpenAI usage dashboard](https://platform.openai.com/usage) for the same UTC range, organization, project and models after reporting settles. Separate any other applications using the project. Compare generation counts, input, reads, writes where available, output and embeddings before comparing costs by service. Check missing and partial calls, time boundaries, internal retries, tool usage, container sessions, rate changes and retention gaps. Reconcile unexplained differences with billing records.

The example uses the [Luna model card](https://developers.openai.com/api/docs/models/gpt-6-luna), [pricing](https://developers.openai.com/api/docs/pricing), [prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching), [Responses reference](https://developers.openai.com/api/reference/python/resources/responses/methods/create), [Chat Completions reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create), [reasoning guide](https://developers.openai.com/api/docs/guides/reasoning), [image model](https://developers.openai.com/api/docs/models/gpt-image-2.5-flare), [embedding model](https://developers.openai.com/api/docs/models/text-embedding-3-small) and [speech model](https://developers.openai.com/api/docs/models/tts-1).

## Smoke test and baseline

1. Without contacting paid services, run `python3 -B -m unittest -q tests.test_usage.LoggingTests` in the test environment. This uses a temporary log directory and checks rotation, restart, console output and failure handling.
2. After deploying, restart with logging enabled. Verify normal terminal output and inspect `tail -f logs/karn.log` privately. Check the UTC prefix and one JSON line per inference. Normal bot operation can already use paid services.
3. The remaining live checks incur usage. In an authorized test channel ask a simple question, then request a real short reminder. Check a single creation, confirmation and correlated continuation if the model uses one. Verify the reminder arrives once.
4. Observe a natural engaged exchange where Karn chooses silence. Check the decision and summed usage. An absent reply alone is insufficient. Check an existing monitor's next no-trigger settlement if available.
5. Request legitimate current research. Compare web actions with reported searches. Try authorized personal recall or a read-only maintenance preview as described in the README. Check embedding batches, maintenance groups and their parent counts. Image generation, voice and containers are optional paid checks.
6. Start a clean baseline **after** smoke traffic, before tuning. On Debian run the first block from the deployed checkout. Keep the resulting directory and use the same shell for the second block. For a deployment without Git, substitute its exact build commit. Record any local modifications, feature settings, workload mix and exclusions separately without secrets.

```bash
umask 077
baseline=$(mktemp -d "$HOME/karn-baseline.XXXXXXXX")
git rev-parse HEAD > "$baseline/commit"
git status --short > "$baseline/worktree"
date -u +%FT%TZ > "$baseline/start"
cp setup/usage_prices.json "$baseline/prices.json"
echo "$baseline"
```

End the window before logs expire or the version changes. Include manual maintenance logs if present. For longer windows collect protected snapshots of rotations along the way and pass their paths too.

```bash
date -u +%FT%TZ > "$baseline/end"
shopt -s nullglob
files=(logs/karn.log* logs/karn.maintenance.log*)
python3 -B -m src.usage_report --prices "$baseline/prices.json" \
  --start "$(cat "$baseline/start")" --end "$(cat "$baseline/end")" \
  "${files[@]}" > "$baseline/report.json"
python3 -c 'import json,sys
r=json.load(open(sys.argv[1]))
for k in ("interval","observed","quality","parent_outcomes","generation"):
    print(k,r[k])' "$baseline/report.json"
```

Keep the version, UTC boundaries, price snapshot and report together. Compare subsequent versions on similar traffic and the same fixed benchmark. Retain separate smoke and baseline intervals. Review unknowns before drawing conclusions about cache reuse, silence or cost.
