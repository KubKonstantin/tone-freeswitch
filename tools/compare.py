#!/usr/bin/env python3
"""Compare the latest completed runs per call/channel/model in gateway logs."""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path


def tokens(text):
    return re.findall(r"[^\W_]+", text.lower().replace("ё", "е"), flags=re.UNICODE)


def distance(a, b):
    row = list(range(len(b)+1))
    for i, x in enumerate(a, 1):
        next_row = [i]
        for j, y in enumerate(b, 1):
            next_row.append(min(row[j]+1, next_row[-1]+1, row[j-1]+(x != y)))
        row = next_row
    return row[-1]


def records(paths):
    for path in paths:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue  # non-JSON diagnostic logs
            if isinstance(obj, dict):
                yield obj


def compare(paths, reference=None, allow_tone_timeout=False, models=None):
    chunks = defaultdict(list)
    ends, calls = {}, {}
    for r in records(paths):
        event = r.get("event")
        if event == "call_end":
            calls[(r["call_id"], r["run_id"])] = r
        elif event in ("transcript", "stream_end"):
            key = (r["call_id"], r["channel"], r["model"], r["run_id"])
            if event == "transcript":
                chunks[key].append(r)
            else:
                ends[key] = r
    latest = {}
    for key, end in ends.items():
        group = key[:3]
        if group not in latest or end["received_at"] >= ends[latest[group]]["received_at"]:
            latest[group] = key
    refs = {(r["call_id"], r["channel"]):r["text"] for r in records([reference])} if reference else {}
    totals = defaultdict(lambda: [0, 0, 0])
    models = models or [m for m in ("tone", "gigaam", "tinyasr") if any(k[2] == m for k in latest)]
    pairs = sorted({key[:2] for key in latest})
    print(f"Call/channel pairs: {len(pairs)}")
    if not pairs:
        print("No completed stream_end records. Export logs after hangup/replay.")
    for call, channel in pairs:
        print(f"\n{call} / {channel}")
        comparable = {}
        for model in models:
            key = latest.get((call, channel, model))
            if key is None:
                print(f"  {model}: missing")
                continue
            end = ends[key]
            parts = chunks[key]
            # GigaAM emits text deltas with whitespace; T-one emits phrases.
            if model == "gigaam":
                text = "".join(p["text"] for p in parts)
                raw = "".join(p["raw"] if p.get("raw") is not None else p["text"] for p in parts)
            else:
                text = " ".join(p["text"] for p in parts)
                raw = text
            call_end = calls.get((call, key[3]), {})
            status = end["status"]
            complete = (call_end.get("status") == "ok" and
                        abs(end["audio_sent_s"] - call_end.get("audio_s", -1)) < .01 and
                        (status == "ok" or (model == "tone" and status == "eof_timeout" and allow_tone_timeout)))
            print(f"  {model}: {status}; sent={end['audio_sent_s']:.2f}s; first_text_ms={end['first_text_ms']}; first_final_text_ms={end.get('first_final_text_ms')}; complete={complete}")
            print(f"    {text or '[no text]'}")
            if complete:
                comparable[model] = (raw, end["audio_sent_s"])
        ref = refs.get((call, channel))
        if ref is not None and len(models) >= 2 and len(comparable) == len(models):
            durations = [item[1] for item in comparable.values()]
            if max(durations) - min(durations) >= .01:
                print("  WER skipped: audio durations differ")
                continue
            words = tokens(ref)
            if not words:
                print("  WER skipped: empty reference")
                continue
            for model, (raw, duration) in comparable.items():
                errors = distance(words, tokens(raw))
                aggregate = totals[model]
                aggregate[0] += errors
                aggregate[1] += len(words)
                aggregate[2] += 1
                print(f"  WER {model}: {100*errors/len(words):.2f}%")
        elif reference:
            print("  WER skipped: missing reference or incomplete paired run")
    if reference:
        print("\nMatched pairs only (micro-average WER):")
        if not totals:
            print("  No eligible pairs")
        for model, (errors, words, n) in totals.items():
            print(f"  {model}: {100*errors/words:.2f}% ({errors} errors / {words} words, {n} pairs)")
        print("Reference should spell numbers as words for GigaAM raw; numeric normalization may differ across models. Punctuation/case and ё/е are normalized.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("logs", nargs="+")
    p.add_argument("--reference", help="JSONL records: call_id, channel, text")
    p.add_argument("--allow-tone-eof-timeout", action="store_true",
                   help="Include T-one timeout after EOF only if full audio sent; final result may be incomplete")
    p.add_argument("--models", help="Comma-separated model names; defaults to models in logs")
    args = p.parse_args()
    models = list(dict.fromkeys(args.models.split(","))) if args.models else None
    if models and any(m not in ("tone", "gigaam", "tinyasr") for m in models):
        p.error("Unknown model in --models")
    compare(args.logs, args.reference, args.allow_tone_eof_timeout, models)
