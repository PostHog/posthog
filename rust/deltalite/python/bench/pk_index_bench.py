"""Benchmark matrix for the persisted primary-key index (stdlib only).

Runs the `upsert_io` Rust example over
{md5wide, md5narrow} x batch rows x update ratio x mode, and prints markdown tables.

Modes (each one is a separate process; "cold" means a new handle and an empty probe cache):
  today-cold      legacy table, index off, cold before every upsert
  today-warm      legacy table, index off, the second upsert reuses the handle and probe cache
  index-cold      table built with the index on, index on, cold before every upsert
  index-warm      table built with the index on, index on, the second upsert is warm
  legacy-learned  legacy table, index on, cold: the first upsert probes and learns entries,
                  the second (again cold) upsert reads them

Each mode runs `--iters` upserts in a row on a hard-linked copy of the cached history, so
iteration 0 always sees the pristine history and iteration 1 sees the table after one upsert.
Results go to a JSON-lines file, one line per measured upsert, so an interrupted run
continues where it stopped. The markdown report goes to stdout and to `--out`.

Small proof run:
  python3 rust/deltalite/python/bench/pk_index_bench.py --partitions 16 --prior-batches 4 \\
      --batches 1500 --dir /tmp/pk_index_bench_small
Full default matrix:
  python3 rust/deltalite/python/bench/pk_index_bench.py
"""

from __future__ import annotations

import os
import sys
import json
import time
import shutil
import argparse
import subprocess
from pathlib import Path

REPO_RUST = Path(__file__).resolve().parents[3]
BINARY = REPO_RUST / "target" / "release" / "examples" / "upsert_io"

# mode -> (build_pk_index, pk_index, cold)
MODES = {
    "today-cold": ("off", "off", True),
    "today-warm": ("off", "off", False),
    "index-cold": ("on", "on", True),
    "index-warm": ("on", "on", False),
    "legacy-learned": ("off", "on", True),
}

# Which iteration a summary column shows: (mode, iter, column title).
SUMMARY_COLUMNS = [
    ("today-cold", 0, "today cold"),
    ("today-warm", 1, "today warm"),
    ("index-cold", 0, "index cold"),
    ("index-warm", 1, "index warm"),
    ("legacy-learned", 0, "legacy→index 1st"),
    ("legacy-learned", 1, "legacy→index 2nd"),
]

PAYLOAD_BYTES = {"md5wide": 16 * 1024, "md5narrow": 160}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dir", type=Path, default=Path("/tmp/pk_index_bench"), help="cache root for histories")
    p.add_argument("--results", type=Path, default=None, help="JSON-lines file (default <dir>/results.jsonl)")
    p.add_argument("--out", type=Path, default=None, help="markdown report (default <dir>/report.md)")
    p.add_argument("--scenarios", default="md5wide,md5narrow")
    p.add_argument("--batches", default="150,1500,15000", help="rows per measured upsert")
    p.add_argument("--ratios", default="0.0,0.95", help="fraction of batch keys that already exist")
    p.add_argument("--modes", default=",".join(MODES))
    p.add_argument("--partitions", type=int, default=256)
    p.add_argument("--prior-batches", type=int, default=40)
    p.add_argument("--prior-rows", type=int, default=1500)
    p.add_argument("--latency-ms", type=int, default=20)
    p.add_argument("--iters", type=int, default=2)
    p.add_argument("--max-parallel-partitions", type=int, default=None)
    p.add_argument("--budget-s", type=float, default=None, help="start no new cell after this many seconds")
    p.add_argument("--no-build", action="store_true", help="skip `cargo build --release`")
    p.add_argument("--evict-bases", action="store_true", help="delete a scenario's cached history after its cells")
    p.add_argument("--report-only", action="store_true")
    args = p.parse_args()
    if args.iters < 2:
        p.error("--iters must be at least 2 (warm and learned results are the second upsert)")
    return args


def matrix(args: argparse.Namespace) -> list[tuple[str, int, float, str]]:
    return [
        (sc, int(b), float(u), m)
        for sc in args.scenarios.split(",")
        for b in args.batches.split(",")
        for u in args.ratios.split(",")
        for m in args.modes.split(",")
    ]


def cell_key(r: dict) -> tuple:
    return (
        r["scenario"],
        r["partitions"],
        r["prior_batches"],
        r["prior_rows"],
        r["batch_rows"],
        float(r["update_ratio"]),
        r["latency_ms"],
        r["label"],
    )


def key_of(args: argparse.Namespace, sc: str, b: int, u: float, m: str) -> tuple:
    return (sc, args.partitions, args.prior_batches, args.prior_rows, b, u, args.latency_ms, m)


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def run_cell(args: argparse.Namespace, scenario: str, batch: int, ratio: float, mode: str, out: Path) -> bool:
    build_idx, idx, cold = MODES[mode]
    cmd = [
        str(BINARY),
        "--scenario", scenario,
        "--dir", str(args.dir),
        "--partitions", str(args.partitions),
        "--prior-batches", str(args.prior_batches),
        "--prior-rows", str(args.prior_rows),
        "--build-pk-index", build_idx,
        "--pk-index", idx,
        "--batch-rows", str(batch),
        "--update-ratio", str(ratio),
        "--iters", str(args.iters),
        "--latency-ms", str(args.latency_ms),
        "--label", mode,
    ]  # fmt: skip
    if cold:
        cmd.append("--cold")
    if args.max_parallel_partitions:
        cmd += ["--max-parallel-partitions", str(args.max_parallel_partitions)]
    print("  $ " + " ".join(cmd), file=sys.stderr, flush=True)
    # stderr passes through, so the history build shows its own progress lines.
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
    lines = [line[len("RESULT ") :] for line in proc.stdout.splitlines() if line.startswith("RESULT ")]
    if proc.returncode != 0 or len(lines) != args.iters:
        print(proc.stdout[-3000:], file=sys.stderr)
        print(f"  cell failed: exit {proc.returncode}", file=sys.stderr)
        return False
    with out.open("a") as f:
        for line in lines:
            f.write(line + "\n")
    return True


def fmt_ms(v: float) -> str:
    return f"{v:,.0f}"


def history_files(results: list[dict], sc: str, build: str) -> str:
    """Live data files of the pristine history, from iteration 0 of any cell built that way."""
    counts = {r["live_files"] for r in results if r["scenario"] == sc and r["build_pk_index"] == build}
    return "/".join(str(c) for c in sorted(counts)) or "?"


def report(args: argparse.Namespace, results: list[dict]) -> str:
    scenarios = args.scenarios.split(",")
    batches = [int(b) for b in args.batches.split(",")]
    ratios = [float(r) for r in args.ratios.split(",")]
    modes = args.modes.split(",")
    by_cell: dict[tuple, dict[int, dict]] = {}
    for r in results:
        if (
            r["partitions"] != args.partitions
            or r["prior_batches"] != args.prior_batches
            or r["prior_rows"] != args.prior_rows
            or r["latency_ms"] != args.latency_ms
        ):
            continue
        by_cell.setdefault(cell_key(r), {})[r["iter"]] = r
    used = [r for cell in by_cell.values() for r in cell.values()]
    sample = used[0] if used else {}

    out: list[str] = []
    w = out.append
    w("# PK index benchmark\n")
    w("## Method\n")
    w(
        f"`upsert_io` (release build) over a local `counted://` store that adds {args.latency_ms} ms to every "
        "request, as an S3-like round trip, and counts GETs, GET bytes, LISTs and PUTs. Each table has string "
        "keys shaped like domain names and is partitioned by hash(key) mod P, so every batch touches almost "
        "every partition. The history is built once per parameter set, with no latency, through deltalite "
        "itself: with the index off (legacy v4 file names, no segments) or on (indexed files). Each mode runs "
        "in its own process on a hard-linked copy of the history; iteration 0 sees the pristine history and "
        "iteration 1 sees the table after iteration 0. Every upsert checks that it updated and inserted exactly "
        "the expected numbers of rows, so an index false negative fails the run.\n"
    )
    w("| parameter | value |")
    w("|---|---:|")
    w(f"| partitions (P) | {args.partitions} |")
    w(f"| prior upserts in the history (B) | {args.prior_batches} |")
    w(f"| new keys per prior upsert (R) | {args.prior_rows:,} |")
    w(f"| rows in the history | {args.prior_batches * args.prior_rows:,} |")
    for sc in scenarios:
        w(
            f"| {sc}: payload bytes per row | {PAYLOAD_BYTES.get(sc, '?'):,} |\n"
            f"| {sc}: live data files (legacy / indexed history) | "
            f"{history_files(used, sc, 'off')} / {history_files(used, sc, 'on')} |"
        )
    w(f"| measured batch rows | {', '.join(f'{b:,}' for b in batches)} |")
    w(f"| update ratio (fraction of batch keys that exist) | {', '.join(f'{u:g}' for u in ratios)} |")
    w(f"| upserts per mode (iterations) | {args.iters} |")
    w(f"| injected latency per request | {args.latency_ms} ms |")
    for k in ("max_parallel_partitions", "probe_concurrency", "max_parallel_files"):
        w(f"| {k} | {sample.get(k, '?')} |")
    w(f"| CPUs | {os.cpu_count()} |")
    w("")
    w(
        "Modes: *cold* = new handle and empty probe cache before the upsert (a fresh loader process); "
        "*warm* = the second upsert on the same handle and probe cache. *legacy→index* = legacy history, index "
        "on, both upserts cold: the 1st probes and learns entries, the 2nd reads them. `probed` = files whose "
        "keys were read; `index` = files the index decided; `cached` = probe cache hits; `segment KiB` = index "
        "segment bytes the upsert wrote.\n"
    )
    for sc in scenarios:
        cols = [c for c in SUMMARY_COLUMNS if c[0] in modes]
        w(f"## {sc}: wall ms (files probed / GETs)\n")
        header = ["batch", "update"] + [c[2] for c in cols]
        w("| " + " | ".join(header) + " |")
        w("|" + "|".join(["---:"] * len(header)) + "|")
        for b in batches:
            for u in ratios:
                cells = [f"{b:,}", f"{u:g}"]
                for m, i, _ in cols:
                    r = by_cell.get(key_of(args, sc, b, u, m), {}).get(i)
                    cells.append("-" if r is None else f"{fmt_ms(r['wall_ms'])} ({r['files_probed']} / {r['gets']})")
                w("| " + " | ".join(cells) + " |")
        w("")
        w(f"### {sc}: every measured upsert\n")
        w(
            "| batch | update | mode | iter | wall ms | probed | index | cached | GETs | GET MB | LISTs | PUTs "
            "| segment KiB | learned | check |"
        )
        w("|" + "|".join(["---:"] * 15) + "|")
        for b in batches:
            for u in ratios:
                for m in modes:
                    rows = by_cell.get(key_of(args, sc, b, u, m), {})
                    for i in sorted(rows):
                        r = rows[i]
                        w(
                            f"| {b:,} | {u:g} | {m} | {i} | {fmt_ms(r['wall_ms'])} | {r['files_probed']} "
                            f"| {r['files_index_hit'] + r['files_index_skipped']} | {r['files_probe_cached']} "
                            f"| {r['gets']} | {r['get_bytes'] / 1e6:.2f} | {r['lists']} | {r['puts']} "
                            f"| {r['pk_index_segment_bytes'] / 1024:.1f} | {r['pk_index_learned_entries']} "
                            f"| {'ok' if r['check_ok'] else 'FAIL'} |"
                        )
        w("")
    failed = sum(1 for r in used if not r["check_ok"])
    if failed:
        w(f"**{failed} upserts failed the row-count check.**\n")
    return "\n".join(out)


def summary_line(rows: list[dict]) -> str:
    rows = sorted(rows, key=lambda r: r["iter"])
    walls = ", ".join(f"{r['wall_ms']:,.0f}" for r in rows)
    probed = ", ".join(str(r["files_probed"]) for r in rows)
    return f"wall ms [{walls}], files probed [{probed}]"


def main() -> int:
    args = parse_args()
    args.dir.mkdir(parents=True, exist_ok=True)
    out = args.results or args.dir / "results.jsonl"
    md = args.out or args.dir / "report.md"
    status = 0
    if not args.report_only:
        if not args.no_build:
            subprocess.run(
                ["cargo", "build", "--release", "-p", "deltalite-core", "--example", "upsert_io"],
                cwd=REPO_RUST,
                check=True,
            )
        cells = matrix(args)
        done = {cell_key(r) for r in load(out)}
        todo = [c for c in cells if key_of(args, *c) not in done]
        print(f"{len(cells)} cells, {len(cells) - len(todo)} already in {out}", file=sys.stderr, flush=True)
        started = time.monotonic()
        failed = 0
        for k, (sc, b, u, m) in enumerate(todo, 1):
            if args.budget_s is not None and time.monotonic() - started > args.budget_s:
                print("budget spent; run again to continue", file=sys.stderr)
                status = 2
                break
            elapsed = time.monotonic() - started
            print(
                f"[{k}/{len(todo)} {elapsed / 60:.1f} min] {sc} batch={b} update={u:g} mode={m}",
                file=sys.stderr,
                flush=True,
            )
            t = time.monotonic()
            if run_cell(args, sc, b, u, m, out):
                rows = [r for r in load(out) if cell_key(r) == key_of(args, sc, b, u, m)]
                print(f"  {summary_line(rows)}; cell {time.monotonic() - t:.1f}s", file=sys.stderr, flush=True)
            else:
                failed += 1
            last_of_scenario = k == len(todo) or todo[k][0] != sc
            if args.evict_bases and last_of_scenario:
                for p in args.dir.glob(f"{sc}-p{args.partitions}-b{args.prior_batches}-r{args.prior_rows}-*"):
                    shutil.rmtree(p, ignore_errors=True)
        print(f"matrix took {(time.monotonic() - started) / 60:.1f} min", file=sys.stderr)
        if failed:
            print(f"{failed} cells failed", file=sys.stderr)
            status = 1
    text = report(args, load(out))
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(text + "\n")
    print(text)
    print(f"report written to {md}", file=sys.stderr)
    return status


if __name__ == "__main__":
    sys.exit(main())
