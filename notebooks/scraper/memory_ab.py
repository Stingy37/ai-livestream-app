"""Does the scraper's memory help? A paired on/off comparison on real scenes.

Run from the repo root with the venv active and .env filled in:

    PYTHONPATH=src python notebooks/scraper/memory_ab.py              # 4 cycles, asks before starting
    PYTHONPATH=src python notebooks/scraper/memory_ab.py --cycles 1 --scenes 1 --yes   # 2-minute smoke test
    PYTHONPATH=src python notebooks/scraper/memory_ab.py --cycles 6 --yes
    PYTHONPATH=src python notebooks/scraper/memory_ab.py --report .cache/memory_ab/<folder>   # summary again

How it works. Each cycle runs every scene twice: once with memory OFF and once ON, each
in a fresh process, the way the livestream regenerates scenes. Each side has its own page
and search cache, so neither reuses the other's downloads, and the order alternates every
cycle so neither side always searches second (search engines slow down repeat callers).
The ON side's memory starts empty. Query hints are per scene, so they can only matter from
cycle 2 on. Failing sites are remembered across all scenes, so skipping can already start late
in cycle 1. Compare cycles 2+ for the real effect.

Nothing in src/ is changed: numbers are read from the scraper's own log lines.
Results land in .cache/memory_ab/<timestamp>/ (results.csv, summary.md, one log per run).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[2]

# Edit freely. Discovery only runs for scenes with no user-supplied sources.
# (title, topic_description): the first three come from saved_configs/example.json.
SCENES = [
    ("Current Position", "The current position, intensity, movement vector, and central pressure of every active "
                         "tropical cyclone in the Western Pacific basin, as reported by official warning agencies."),
    ("Track Forecast", "The projected track and intensity forecast over the next 72 hours, including forecast "
                       "uncertainty and any disagreement between agencies."),
    ("Local Impacts", "Expected on-the-ground impacts for populated areas in the storm's path: rainfall totals, "
                      "storm surge, wind damage potential, evacuation orders, and school or transport suspensions."),
    ("Global Markets", "Today's moves in the major stock indexes and the main reasons behind them."),
    ("AI Policy", "The latest government regulation and policy news about artificial intelligence."),
    ("Space Launches", "Recent and upcoming rocket launches and space missions this week."),
]

ARMS = ("off", "on")
FIELDS = ["arm", "cycle", "scene", "usable", "fetched", "wasted", "rounds", "skipped", "llm_calls",
          "prompt_tokens", "completion_tokens", "llm_errors", "memory_errors", "crashed", "seconds",
          "hosts", "doc_fields"]

# The scraper's own log lines (src/scraper/agent.py, web_scraper.py).
FINISHED = re.compile(r"agent finished after (\d+) round\(s\): (\d+) page\(s\) fetched, (\d+) usable")
SKIPPED = re.compile(r"skipping (\d+) result\(s\) from sites that failed")
USAGE = re.compile(r"LLM usage this run: (\d+) LLM call\(s\), ~(\d+) prompt \+ ~(\d+) completion")


# ── worker: one arm, one cycle, every scene ─────────────────────────────────

class Collector(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.messages = []

    def emit(self, record):
        self.messages.append((record.levelno, record.getMessage()))


def measure(scene, messages, docs, seconds, arm, cycle):
    row = dict(arm=arm, cycle=cycle, scene=scene.title, usable=len(docs), fetched=0, rounds=0, skipped=0,
               llm_calls=0, prompt_tokens=0, completion_tokens=0, llm_errors=0, memory_errors=0, crashed=0,
               seconds=round(seconds, 1))
    for _level, text in messages:
        if m := FINISHED.search(text):
            row["rounds"], row["fetched"] = int(m[1]), int(m[2])
        elif m := SKIPPED.search(text):
            row["skipped"] += int(m[1])
        elif m := USAGE.search(text):
            row["llm_calls"], row["prompt_tokens"], row["completion_tokens"] = int(m[1]), int(m[2]), int(m[3])
        elif "LLM call failed" in text or "Continuing without the LLM" in text:
            row["llm_errors"] += 1
        elif "memory unavailable" in text or "could not save what this run learned" in text \
                or "running without memory" in text:
            row["memory_errors"] += 1
        elif "scraping failed" in text:
            row["crashed"] = 1
    row["wasted"] = max(row["fetched"] - row["usable"], 0)
    row["hosts"] = " ".join(sorted({urlsplit(d.url).netloc.lower().removeprefix("www.") for d in docs}))
    # What a downstream stage could see of the output's shape: field names, types, and metadata keys.
    shape = set()
    for d in docs:
        shape |= {f"{k}:{type(v).__name__}" for k, v in vars(d).items() if k != "metadata"}
        shape |= {f"metadata.{k}" for k in d.metadata}
    row["doc_fields"] = " ".join(sorted(shape))
    return row


def run_worker(arm, cycle, outdir, scenes=SCENES):
    from contracts import Scene
    from scraper import WebScraper

    outdir = Path(outdir)
    collector = Collector()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(collector)
    file_handler = logging.FileHandler(outdir / f"log-c{cycle}-{arm}.txt")
    file_handler.setFormatter(logging.Formatter("%(levelname)-7s %(name)s: %(message)s"))
    root.addHandler(file_handler)
    try:
        for i, (title, topic) in enumerate(scenes):
            scene = Scene(id=f"ab-{cycle}-{arm}-{i}", node_key=f"ab{i}", title=title, topic_description=topic,
                          system_instructions="", sources=[], language="en",
                          script_model="m", tts_model="t", tts_voice="v")
            collector.messages = []
            start = time.monotonic()
            docs = WebScraper().gather(scene)
            row = measure(scene, collector.messages, docs, time.monotonic() - start, arm, cycle)
            with open(outdir / "results.jsonl", "a") as f:
                f.write(json.dumps(row) + "\n")
            print(f"  cycle {cycle} memory {arm:>3}  {title:<17} {row['usable']} usable / {row['fetched']} fetched"
                  f"{'  skipped ' + str(row['skipped']) if row['skipped'] else ''}"
                  f"{'  LLM ERRORS ' + str(row['llm_errors']) if row['llm_errors'] else ''}", flush=True)
    finally:
        root.removeHandler(collector)
        root.removeHandler(file_handler)
        file_handler.close()


# ── driver ──────────────────────────────────────────────────────────────────

def arm_env(arm, outdir):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO / "src"), env.get("PYTHONPATH", "")]))
    env["SCRAPER_CACHE_DIR"] = str(outdir / f"cache-{arm}")  # each side keeps its own page/search cache
    # An empty value wins over .env (python-dotenv never overrides), so OFF really is off.
    env["SCRAPER_MEMORY_PATH"] = str(outdir / "memory.db") if arm == "on" else ""
    return env


def run_experiment(cycles, outdir, n_scenes=len(SCENES)):
    outdir.mkdir(parents=True, exist_ok=True)
    for cycle in range(1, cycles + 1):
        order = ARMS if cycle % 2 else ARMS[::-1]
        for arm in order:
            done = subprocess.run([sys.executable, __file__, "--worker", arm, str(cycle), str(outdir), str(n_scenes)],
                                  env=arm_env(arm, outdir), cwd=REPO)
            if done.returncode != 0:
                print(f"  cycle {cycle} memory {arm}: worker exited with {done.returncode}; see log-c{cycle}-{arm}.txt")


# ── report ──────────────────────────────────────────────────────────────────

def load(outdir):
    path = Path(outdir) / "results.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def bootstrap_ci(diffs, n=4000, seed=7):
    """95% interval for the mean difference, by resampling the paired differences."""
    if len(diffs) < 2:
        return float("nan"), float("nan")
    rng = random.Random(seed)
    means = sorted(mean([rng.choice(diffs) for _ in diffs]) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


def arm_table(rows):
    lines = ["| | memory off | memory on |", "|---|---|---|"]
    by = {a: [r for r in rows if r["arm"] == a] for a in ARMS}

    def cell(a, fn):
        return fn(by[a]) if by[a] else "–"

    stats = [
        ("scene runs", lambda rs: f"{len(rs)}"),
        ("usable pages per scene", lambda rs: f"{mean([r['usable'] for r in rs]):.2f}"),
        ("pages fetched per scene", lambda rs: f"{mean([r['fetched'] for r in rs]):.2f}"),
        ("wasted fetches per scene", lambda rs: f"{mean([r['wasted'] for r in rs]):.2f}"),
        ("usable / fetched", lambda rs: f"{sum(r['usable'] for r in rs) / max(sum(r['fetched'] for r in rs), 1):.0%}"),
        ("scenes with < 3 usable pages", lambda rs: f"{sum(r['usable'] < 3 for r in rs)}"),
        ("LLM calls per scene", lambda rs: f"{mean([r['llm_calls'] for r in rs]):.2f}"),
        ("tokens per scene (in + out)", lambda rs: f"{mean([r['prompt_tokens'] + r['completion_tokens'] for r in rs]):.0f}"),
        ("seconds per scene", lambda rs: f"{mean([r['seconds'] for r in rs]):.1f}"),
        ("results skipped by memory", lambda rs: f"{sum(r['skipped'] for r in rs)}"),
        ("LLM errors / memory errors / crashes",
         lambda rs: f"{sum(r['llm_errors'] for r in rs)} / {sum(r['memory_errors'] for r in rs)} / {sum(r['crashed'] for r in rs)}"),
    ]
    for label, fn in stats:
        lines.append(f"| {label} | {cell('off', fn)} | {cell('on', fn)} |")
    return lines


def paired(rows, metric):
    off = {(r["cycle"], r["scene"]): r[metric] for r in rows if r["arm"] == "off"}
    on = {(r["cycle"], r["scene"]): r[metric] for r in rows if r["arm"] == "on"}
    return [on[k] - off[k] for k in sorted(off.keys() & on.keys())]


def report(outdir):
    rows = load(outdir)
    if not rows:
        return f"No results in {outdir} yet."
    cycles = max(r["cycle"] for r in rows)
    later = [r for r in rows if r["cycle"] >= 2]
    out = [f"# Scraper memory: on vs off", "",
           f"{len(rows)} scene runs, {cycles} cycle(s), {len({r['scene'] for r in rows})} scenes. Folder: `{outdir}`", ""]

    out += ["## Cycle 1 (memory starts empty; failing sites can already be learned across scenes)", ""]
    out += arm_table([r for r in rows if r["cycle"] == 1]) + [""]
    if later:
        out += ["## Cycles 2+ (memory has history)", ""] + arm_table(later) + [""]

    out += ["## Paired differences, cycles 2+ (memory on minus off, same scene, same cycle)", "",
            "| metric | mean difference | 95% interval | on better / worse / tie |", "|---|---|---|---|"]
    verdict_inputs = {}
    for metric, label, better in [("usable", "usable pages", 1), ("wasted", "wasted fetches", -1),
                                  ("llm_calls", "LLM calls", -1), ("seconds", "seconds", -1)]:
        diffs = paired(later, metric)
        lo, hi = bootstrap_ci(diffs)
        verdict_inputs[metric] = (diffs, lo, hi)
        wins = sum(d * better > 0 for d in diffs)
        losses = sum(d * better < 0 for d in diffs)
        interval = f"{lo:+.2f} to {hi:+.2f}" if len(diffs) >= 2 else "– (need 2+ pairs)"
        out.append(f"| {label} | {mean(diffs):+.2f} | {interval} | {wins} / {losses} / {len(diffs) - wins - losses} |"
                   if diffs else f"| {label} | – | – | – |")

    shapes = {a: {f for r in rows if r["arm"] == a for f in r["doc_fields"].split()} for a in ARMS}
    same_shape = shapes["off"] == shapes["on"]
    if not (shapes["off"] or shapes["on"]):
        out += ["", "**No pages were scraped on either side**: check the logs (network, .env) before reading anything else."]
    mem_errors = sum(r["memory_errors"] for r in rows)
    out += ["", "## Verdict (rules fixed before the run)", ""]
    out.append(f"- Output shape identical on both sides (fields, types, metadata keys): **{'yes' if same_shape else 'NO'}**"
               + ("" if same_shape else f" (only off: {sorted(shapes['off'] - shapes['on'])}, only on: {sorted(shapes['on'] - shapes['off'])})"))
    out.append(f"- Memory errors: **{mem_errors}**")

    usable, wasted = verdict_inputs["usable"], verdict_inputs["wasted"]
    enough = len(usable[0]) >= 8
    if not enough:
        out.append("- **Not enough data yet**: fewer than 8 paired scene runs after cycle 1. Run more cycles.")
    elif not same_shape or mem_errors:
        out.append("- **Do not ship as is**: the output shape differed or memory raised errors. Check the logs.")
    elif usable[2] < 0:
        out.append("- **Memory hurt**: fewer usable pages with memory on, and the whole interval is below zero.")
    elif usable[1] > 0 or wasted[2] < 0:
        out.append("- **Memory helped**: more usable pages or fewer wasted fetches, with the whole interval on the good side.")
    else:
        out.append("- **No measurable difference at this sample size, and no sign of harm.** Safe to ship off by default; "
                   "do not claim an improvement.")
    out += ["", "A difference counts only if its whole 95% interval is on one side of zero. "
            "Search results change minute to minute, so expect noise; more cycles narrow the intervals."]
    return "\n".join(out)


def write_outputs(outdir):
    rows = load(outdir)
    with open(Path(outdir) / "results.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    text = report(outdir)
    (Path(outdir) / "summary.md").write_text(text + "\n")
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--cycles", type=int, default=4, help="regeneration cycles to simulate (default 4)")
    parser.add_argument("--out", type=Path, help="results folder (default .cache/memory_ab/<timestamp>)")
    parser.add_argument("--scenes", type=int, default=len(SCENES), help="use only the first N scenes (quick test)")
    parser.add_argument("--yes", action="store_true", help="start without asking")
    parser.add_argument("--report", type=Path, metavar="FOLDER", help="only print the summary of an earlier run")
    parser.add_argument("--worker", nargs=4, metavar=("ARM", "CYCLE", "FOLDER", "SCENES"), help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.worker:
        arm, cycle, folder, n = args.worker
        run_worker(arm, int(cycle), folder, SCENES[:int(n)])
        return
    if args.report:
        print(write_outputs(args.report))
        return

    outdir = args.out or REPO / ".cache" / "memory_ab" / datetime.now().strftime("%Y%m%d-%H%M%S")
    n_scenes = max(1, min(args.scenes, len(SCENES)))
    runs = args.cycles * n_scenes * 2
    print(f"{args.cycles} cycles x {n_scenes} scenes x 2 sides = {runs} scrapes, about 2-4 LLM calls "
          f"(~1-2.5k tokens) each, so roughly {runs * 3} calls. Expect {runs // 2}-{runs} minutes.")
    print(f"Results: {outdir}")
    if not args.yes and input("Start? [y/N] ").strip().lower() != "y":
        return
    run_experiment(args.cycles, outdir, n_scenes)
    print()
    print(write_outputs(outdir))


if __name__ == "__main__":
    main()
