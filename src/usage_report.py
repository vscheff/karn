"""Read local Karn inference logs without importing the bot or loading environment settings."""
from argparse import ArgumentParser, ArgumentTypeError
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime, timezone
from itertools import chain
from json import dumps, loads
from math import ceil, isfinite
from pathlib import Path
from re import compile, fullmatch, search
from statistics import median
import sys


ROOT = Path(__file__).resolve().parents[1]
GENERATION = ("responses", "chat_completions")
APIS = (*GENERATION, "embeddings", "tts", "images")
MODES = ("prompted", "engaged", "discretionary", "scheduled", "monitoring", "maintenance", "direct")
PURPOSES = ("initial", "continuation", "stylization", "maintenance", "retrieval", "search", "sync", "backfill",
            "embedding", "speech", "image")
STATUS = ("completed", "incomplete", "failed", "refused", "timeout", "cancelled")
COVERAGE = ("reported", "partial", "invalid", "missing", "unmetered")
COUNTERS = ("input", "cached", "writes", "ordinary", "writes_30m", "writes_12h", "output", "reasoning",
            "inputs", "characters", "images_requested", "searches", "image_input", "image_output", "image_cached",
            "image_pixels_in", "image_text_in", "image_pixels_cached", "image_text_cached",
            "image_pixels_out", "image_text_out")
AGENT = compile(r"\bAgent ([0-9a-f]{32}) (origin=|mode=)")
SETTLEMENT = compile(r"Scheduled task id=\d+ invocation=([0-9a-f]{32}) state=(\w+)")
MARKER = compile(r"\bdiscord\.karn\.usage:?\s+Inference\b")


def timestamp(text):
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
    except (ValueError, AttributeError, TypeError, OverflowError):
        pass
    raise ArgumentTypeError("Use an ISO 8601 timestamp including UTC offset.")


def number(value):
    return type(value) in (int, float) and 0 <= value < 2**63 and isfinite(value)


def validate(event):
    if (not isinstance(event, dict) or type(event.get("v")) is not int or event["v"] != 1 or event.get("api") not in APIS
            or event.get("status") not in STATUS or event.get("purpose") not in PURPOSES
            or event.get("coverage") not in COVERAGE or event.get("mode") not in MODES
            or type(event.get("usage_present")) is not bool or not number(event.get("seconds"))
            or not fullmatch("[a-f0-9]{32}", event.get("event", ""))
            or (event.get("parent") is not None and not fullmatch("[a-f0-9]{32}", event["parent"]))
            or type(event.get("index")) is not int or not 1 <= event["index"] <= 1000000):
        raise ValueError
    for name in ("model", "tier", "resolved", "image_model"):
        if event.get(name) is not None and not isinstance(event[name], str):
            raise ValueError
    for name in COUNTERS:
        value = event.get(name)
        if value is not None and (type(value) is not int or not number(value)):
            raise ValueError
    if not isinstance(event.get("hosted", []), list):
        raise ValueError
    if event["api"] in GENERATION:
        total, reads, writes = (event.get(k) for k in ("input", "cached", "writes"))
        if ((not event["usage_present"] and any(event.get(k) is not None for k in
                                               ("input", "output", "cached", "writes", "reasoning")))
                or (total is not None and (reads or 0) + (writes or 0) > total)
                or (event.get("ordinary") is not None and
                    (None in (total, reads, writes) or event["ordinary"] + reads + writes != total))
                or (event.get("output") is not None and (event.get("reasoning") or 0) > event["output"])):
            raise ValueError
    return timestamp(event.get("time"))


def price(event, prices):
    amounts, unknown = {}, set()

    def charge(name, units, rate, multiplier=1, scale=1_000_000):
        if units == 0:
            return
        if units is None or rate is None or multiplier is None:
            unknown.add(name)
        else:
            amounts[name] = units * rate * multiplier / scale

    api, model, tier = event["api"], event.get("resolved"), event.get("tier")
    total = event.get("input")
    if api == "embeddings":
        charge("embedding", total, prices.get("embedding_per_million_tokens", {}).get(model))
    elif api == "tts":
        charge("speech", event.get("characters") if event["status"] == "completed" else None,
               prices.get("tts_per_million_characters", {}).get(event.get("model")))
    elif api in GENERATION:
        rates = prices.get("generation_per_million_tokens", {}).get(model, {}).get(tier, {})
        if event.get("invalid_total"):
            rates = {}
            unknown.add("invalid_total")
        threshold = rates.get("long_above")
        long = threshold is not None and total is not None and total > threshold
        scale = None if threshold is not None and total is None else 1
        mult = rates.get("long_input_multiplier") if long else scale
        charge("output", event.get("output"), rates.get("output"), rates.get("long_output_multiplier") if long else scale)
        reads, writes, ordinary = (event.get(k) for k in ("cached", "writes", "ordinary"))
        short, extended = event.get("writes_30m"), event.get("writes_12h")
        charge("cached", reads, rates.get("cached"), mult)
        charge("ordinary", ordinary, rates.get("ordinary"), mult)
        if writes is None:
            unknown.add("writes")
        elif event.get("ttl_detail") == "invalid" or (short or 0) + (extended or 0) > writes:
            unknown.add("write_split")
        elif writes:
            # Karn v1 leaves retention at the documented 30-minute default.
            if short is None and extended is None and model == "gpt-6-luna":
                short, extended = writes, 0
            if None not in (short, extended) and short + extended != writes:
                unknown.add("write_split")
            else:
                charge("writes_30m", short, rates.get("writes_30m"), mult)
                charge("writes_12h", extended, rates.get("writes_12h"), mult)

        offered = event.get("hosted", [])
        if event.get("searches") or event.get("search_action") or "web_search" in offered:
            charge("web", event.get("searches"), prices.get("web_per_thousand_searches"), scale=1000)
        if event.get("container_action") or event.get("container_observed") or (
                event.get("container_request") and event["status"] != "completed"):
            unknown.add("container")

    if api == "images" or event.get("image_action") or event.get("image_input") or event.get("image_output"):
        if api == "images":
            tier = "default"
        image = prices.get("image_per_million_tokens", {}).get(event.get("image_model"), {}).get(tier, {})
        pixels = event.get("image_pixels_out")
        if pixels is None and event.get("image_text_out") is None:
            pixels = event.get("image_output")
        if event.get("image_text_out") or (pixels is not None and pixels != event.get("image_output")):
            unknown.add("image_output")
        else:
            charge("image_output", pixels, image.get("output"))
        if (api == "images" or event.get("image_action")) and not event.get("image_output"):
            unknown.add("image_usage")
        inputs = [event.get("image_" + kind + "_in") for kind in ("text", "pixels")]
        cached = [event.get("image_" + kind + "_cached") for kind in ("text", "pixels")]
        if (None in inputs + cached or sum(inputs) != event.get("image_input")
                or sum(cached) != event.get("image_cached") or any(a < b for a, b in zip(inputs, cached))):
            unknown.add("image_input")
        else:
            for kind, value, hit in zip(("text", "pixels"), inputs, cached):
                charge("image_" + kind, value - hit, image.get(kind))
                charge("image_" + kind + "_cached", hit, image.get(kind + "_cached"))
    elif "image_generation" in event.get("hosted", []) and (event.get("image_input") is None or event.get("image_output") is None):
        unknown.add("image_usage")
    return amounts, unknown


def distribution(values):
    if not values:
        return {"n": 0}
    return {"n": len(values), "p50": median(values), "p95": sorted(values)[ceil(len(values) * .95) - 1]}


def describe(rows):
    events = [row[0] for row in rows]
    totals, known, charges, unpriced = Counter(), Counter(), Counter(), Counter()
    for event, amounts, unknown in rows:
        charges.update(amounts)
        unpriced.update(unknown)
        for key in COUNTERS:
            if event.get(key) is not None:
                totals[key] += event[key]
                known[key] += 1
    generation = [e for e in events if e["api"] in GENERATION]
    parents = Counter(e["parent"] for e in generation if e.get("parent"))
    sizes = {}
    for key in ("cached", "writes"):
        eligible = [e for e in generation if e.get("input") is not None and e.get(key) is not None]
        base = sum(e["input"] for e in eligible)
        sizes[key] = {"requests": len(eligible), "input": base,
                      "fraction": sum(e[key] for e in eligible) / base if base else None}
    return {"attempts": len(events), "generation_requests": len(generation), "generation_parents": len(parents),
            "requests_per_parent": distribution(list(parents.values())),
            "observations": {k: sum(e.get(k) is True for e in events)
                             for k in ("search_action", "image_action", "container_action", "container_observed", "continued",
                                       "hosted_present")},
            "usage_present": sum(e["usage_present"] for e in events), "coverage": dict(Counter(e["coverage"] for e in events)),
            "status": dict(Counter(e["status"] for e in events)), "known_totals": dict(totals), "reported_counts": dict(known),
            "cache": sizes, "provider_seconds": distribution([e["seconds"] for e in events]),
            "tokens": {k: distribution([e[k] for e in events if e.get(k) is not None])
                       for k in ("input", "output", "reasoning", "cached", "writes") if known[k]},
            "estimated_subtotal": round(sum(charges.values()), 12) if charges or (events and not unpriced) else None,
            "estimated_by_component": {k: round(v, 12) for k, v in charges.items()},
            "unpriced_attempts": sum(bool(row[2]) for row in rows), "unpriced_components": dict(unpriced)}


def outcome(parent, summaries, deliveries, settlements):
    status, detail, _ = summaries.get(parent, (None, None, None))
    if parent in settlements:
        return settlements[parent]
    if status is None:
        return deliveries.get(parent, "unknown")
    if status != "completed":
        return "cancelled" if status == "cancelled" else "failed"
    if detail in ("remain_silent", "disengage"):
        return detail
    return deliveries.get(parent, "unknown")


def analyze(lines, prices, start=None, end=None):
    events, summaries, deliveries, settlements = {}, {}, {}, {}
    quality, in_range = Counter(), set()
    final_records = set()
    dates = []

    def selected(when):
        return (not start or when >= start) and (not end or when < end)

    def include_summary(line):
        try:
            return (not start and not end) or selected(timestamp(line.split()[0]))
        except ArgumentTypeError:
            quality["undated_summaries"] += 1
            return False

    for line in lines:
        if match := MARKER.search(line):
            try:
                event = loads(line[match.end():])
                when = validate(event)
            except (ValueError, TypeError, ArgumentTypeError, RecursionError):
                quality["malformed_events"] += 1
                continue
            if not selected(when):
                continue
            if event["event"] in events:
                quality["duplicate_events"] += 1
                continue
            dates.append(when)
            events[event["event"]] = event
        elif match := AGENT.search(line):
            parent = match[1]
            fields = dict(compile(r"\b([a-z_]+)=([A-Za-z0-9_.-]+)").findall(line[match.start():].split(" tools=", 1)[0]))
            if match[2] == "mode=":
                if fields.get("decision") in ("remain_silent", "disengage"):
                    deliveries[parent] = fields["decision"]
                elif fields.get("error") not in (None, "None"):
                    deliveries[parent] = "delivered_with_error" if fields.get("delivered") == "True" else "delivery_error"
                elif fields.get("delivered") in ("True", "False"):
                    deliveries[parent] = "delivered" if fields["delivered"] == "True" else "other_completion"
                if parent in deliveries and include_summary(line):
                    final_records.add(parent)
            elif fields.get("requests", "").isdigit() and len(fields["requests"]) < 9:
                summaries[parent] = fields.get("status"), fields.get("detail"), int(fields["requests"])
                if include_summary(line):
                    in_range.add(parent)
            else:
                quality["malformed_summaries"] += 1
        elif match := SETTLEMENT.search(line):
            if include_summary(line):
                final_records.add(match[1])
            settlements[match[1]] = ("unknown" if "settlement=unverified" in line else
                                     {"silent": "monitor_silent", "delivered": "delivered", "failed": "failed",
                                      "inconclusive": "inconclusive", "delivery_uncertain": "delivery_uncertain",
                                      "interrupted": "interrupted", "claim_changed": "claim_changed"
                                      }.get(match[2], "unknown"))
        elif "Memory maintenance {" in line:
            run = search(r"'run_id': '([a-f0-9]{32})'", line)
            calls = search(r"'requests': (\d{1,6})\b", line)
            if run and calls:
                status = search(r"'status': '(\w+)'", line)
                summaries[run[1]] = status[1] if status else "unknown", None, int(calls[1])
                deliveries[run[1]] = "maintenance_run"
                if include_summary(line):
                    in_range.add(run[1])

    groups = defaultdict(lambda: defaultdict(list))
    actual, results = Counter(), {}
    models = {"gpt-6-luna", "tts-1", "text-embedding-3-small", "text-embedding-3-large"}
    for key in ("generation_per_million_tokens", "tts_per_million_characters", "embedding_per_million_tokens",
                "image_per_million_tokens"):
        models.update(prices.get(key, {}))
    all_rows = []
    for event in events.values():
        parent = event.get("parent")
        if parent and event["api"] in GENERATION:
            actual[parent] += 1
        if parent:
            results[parent] = outcome(parent, summaries, deliveries, settlements)
        row = (event, *price(event, prices))
        all_rows.append(row)
        model = event.get("resolved") or event.get("model")
        for name, value in (("api", event["api"]), ("mode", event["mode"]), ("purpose", event["purpose"]),
                            ("model", model if model in models else "other"),
                            ("outcome", results[parent] if parent else "standalone")):
            groups[name][value].append(row)
        if event["api"] in GENERATION:
            groups["round"][str(event["index"])].append(row)
            groups["mode_purpose"][event["mode"] + "/" + event["purpose"]].append(row)

    quality["summary_only_parents"] = len(in_range - results.keys())
    quality["summary_only_requests"] = sum(summaries[p][2] for p in in_range - results.keys())
    quality["parents_without_summary"] = len(results.keys() - summaries.keys())
    quality["parents_without_delivery_or_settlement"] = len(results.keys() - deliveries.keys() - settlements.keys())
    quality["delivery_or_settlement_without_attempts"] = len(final_records - results.keys())
    quality["request_count_mismatches"] = sum(actual[p] != summaries[p][2] for p in results.keys() & summaries.keys())
    return {"currency": prices.get("currency"), "prices_effective": prices.get("effective"),
            "interval": [dt.isoformat() if dt else None for dt in (start, end)],
            "observed": [min(dates).isoformat(), max(dates).isoformat()] if dates else [],
            "quality": dict(quality), "parent_outcomes": dict(Counter(results.values())), "all": describe(all_rows),
            "generation": describe([row for row in all_rows if row[0]["api"] in GENERATION]),
            "by": {name: {label: describe(rows) for label, rows in section.items()} for name, section in groups.items()}}


def load_prices(path):
    prices = loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(prices, dict) or not fullmatch("[A-Z]{3}", prices.get("currency", "")):
        raise ValueError
    datetime.strptime(prices["effective"], "%Y-%m-%d")
    for name, value in prices.items():
        if name in ("currency", "effective", "sources"):
            continue
        pending = [value]
        while pending:
            item = pending.pop()
            if isinstance(item, dict):
                pending.extend(item.values())
            elif not number(item):
                raise ValueError
    return prices


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("logs", nargs="*", help="Log paths or - for stdin. Defaults to logs/karn.log.")
    parser.add_argument("--start", type=timestamp, help="Inclusive ISO timestamp with offset")
    parser.add_argument("--end", type=timestamp, help="Exclusive ISO timestamp with offset")
    parser.add_argument("--prices", type=Path, help="Explicit JSON price table. Omit for counts only.")
    args = parser.parse_args()
    if args.start and args.end and args.start >= args.end:
        parser.error("Start must precede end.")
    with ExitStack() as stack:
        try:
            prices = load_prices(args.prices) if args.prices else {}
            streams = [sys.stdin if name == "-" else stack.enter_context(open(name, encoding="utf-8-sig", errors="replace"))
                       for name in args.logs or [ROOT / "logs/karn.log"]]
            print(dumps(analyze(chain.from_iterable(streams), prices, args.start, args.end), indent=2, sort_keys=True))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            parser.error("Check log paths and the JSON price table.")


if __name__ == "__main__":
    main()
