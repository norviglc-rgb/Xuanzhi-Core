"""Reproducible single-host synthetic benchmark. Writes ONLY a temporary ledger."""
from __future__ import annotations
import argparse
import json
import math
from pathlib import Path
import platform
import sqlite3
import statistics
import sys
import tempfile
from time import perf_counter_ns

# Source checkout only; avoids accidentally timing a different installed version.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from xuanzhi import __version__
from xuanzhi.kernel import Store


def duration(function, *args, **kwargs):
    start = perf_counter_ns()
    value = function(*args, **kwargs)
    return (perf_counter_ns() - start) / 1e6, value


def summary(values):
    ordered = sorted(values)
    return {"samples": len(values), "p50_ms": round(statistics.median(values), 3),
            "p95_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--transitions", type=int, default=1000)
    p.add_argument("--reads", type=int, default=20)
    args = p.parse_args()
    if not 1 <= args.transitions <= 100000 or not 1 <= args.reads <= 10000:
        p.error("transitions 1..100000; reads 1..10000")
    with tempfile.TemporaryDirectory(prefix="xuanzhi-bench-") as directory:
        path = Path(directory) / "temporary.sqlite"
        with Store(path) as store:
            current = store.create("synthetic", "合成性能样本", key="start")
            for state in ("intake", "planning", "planned", "running"):
                current = store.transition("synthetic", state, expected=current["revision"], key=state)
            samples = []
            for i in range(args.transitions):
                state = "paused" if current["state"] == "running" else "running"
                ms, current = duration(store.transition, "synthetic", state, expected=current["revision"], key=f"step-{i}")
                samples.append(ms)
        # Fresh connection after writes; timing these repeated reads measures a warm local cache.
        with Store(path, readonly=True) as store:
            result = {"version": __version__, "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                      "os": platform.system(), "events": current["revision"], "database_bytes": path.stat().st_size,
                      "single_writer_transition": summary(samples)}
            for label, op in (("get", lambda: store.get("synthetic")),
                              ("last_5_events_page", lambda: store.events_page("synthetic", offset=max(0, current["revision"]-5), limit=5)),
                              ("verified_handoff_5", lambda: store.handoff("synthetic", limit=5))):
                results = [duration(op) for _ in range(args.reads)]
                result[label] = summary([r[0] for r in results])
                if label.startswith("verified"):
                    packet = results[-1][1]
                    assert packet["integrity"]["revision"] == current["revision"]
                    assert packet["integrity"]["event_count"] == current["revision"]
        with sqlite3.connect(path) as sql:
            result["journal_mode"] = sql.execute("PRAGMA journal_mode").fetchone()[0]
            result["synchronous"] = sql.execute("PRAGMA synchronous").fetchone()[0]
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
