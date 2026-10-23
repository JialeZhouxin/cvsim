#!/usr/bin/env python3
"""Nightly: spend the OCI anti-idle CPU budget on property tests + benchmarks.

Replaces the old "burn integers for 3.5 h" job. Oracle only looks at CPU
*utilisation* (95th percentile over 7 days), not at what the CPU is doing, so
the same quota that used to spin a pointless loop can run the fuzz/benchmark
suite instead. Same load profile, real output. See docs/agents/server.md.

Shape of a run:

    repeat until `duration` is (almost) used up:
        pytest tests/test_property_equivalence.py --hypothesis-profile=nightly
        python benchmarks/benchmark_m100.py
    burn whatever time is left          (holds the 95th-percentile bar)

Every round uses a fresh hypothesis database seed, so re-running explores new
inputs rather than replaying the first pass. A failing round does NOT abort the
run: keeping the CPU busy is the primary duty (that is what stops Oracle from
reclaiming the box); the failures are reported at the end and set the exit code.

Output: one log + one summary JSON per night under --out (default
/var/log/cvsim-nightly). Exit: 0 all rounds clean, 1 any failure, 2 usage.

Usage: nightly.py <duration_s> [--out DIR] [--max-rounds N]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# The idle-burn stays in one place: scripts/oci_keepalive.py. Imported as a
# sibling (this file runs as a script, so sys.path[0] is scripts/).
from oci_keepalive import burn

# A round shorter than this cannot finish one hypothesis pass, so stop looping
# and burn the remainder instead of starting something that will be truncated.
MIN_ROUND_S = 180.0

# The benchmark script writes benchmarks/latest.json unconditionally; archive a
# copy at the end of the run instead of teaching it about output paths for one
# caller.
BENCH_REL = "benchmarks/latest.json"


def run(cmd: list[str], cwd: Path, log) -> tuple[int, float]:
    """Run one command, tee its output into `log`, return (rc, seconds)."""
    t0 = time.monotonic()
    log.write(f"\n$ {' '.join(cmd)}\n")
    log.flush()
    # env: keep hypothesis from inheriting an interactive colour setting, and
    # make sure the venv's python is the one that resolves (we pass sys.executable
    # explicitly, so PATH only matters for git).
    env = dict(os.environ, PYTHONUNBUFFERED="1", NO_COLOR="1")
    proc = subprocess.run(
        cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True,
    )
    log.write(proc.stdout)
    log.flush()
    return proc.returncode, time.monotonic() - t0


def notify(topic: str, title: str, body: str) -> None:
    """Push to an ntfy topic. Best effort: a failed alert must never fail the run."""
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{topic}",
            data=body.encode("utf-8"),
            headers={"Title": title, "Priority": "default", "Tags": "warning"},
        )
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as exc:  # noqa: BLE001 - alerting is never fatal
        print(f"[nightly] alert failed: {type(exc).__name__}: {exc}", file=sys.stderr)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("duration", type=float, help="total wall seconds to occupy")
    ap.add_argument("--out", default="/var/log/cvsim-nightly")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    # Set via Environment= in the unit. Empty topic = alerts disabled, which is
    # what tests and manual runs want.
    ap.add_argument("--ntfy-topic", default=os.environ.get("CVSIM_NTFY_TOPIC", ""))
    args = ap.parse_args(argv[1:])

    root = Path(args.root)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_path = out / f"nightly-{stamp}.log"
    summary_path = out / f"nightly-{stamp}.json"

    py = sys.executable
    bench = root / BENCH_REL
    started = time.monotonic()
    deadline = started + args.duration
    rounds: list[dict] = []

    with log_path.open("w", encoding="utf-8") as log:
        log.write(f"# nightly run {stamp}, budget {args.duration:.0f}s, root {root}\n")

        # Rounds run until the budget is (nearly) gone - no round cap, because a
        # cap would just hand the surplus back to the idle burn. A ~20 s round at
        # 3.5 h is ~600 rounds = ~300k hypothesis examples per night.
        while deadline - time.monotonic() >= MIN_ROUND_S:
            i = len(rounds)
            left = deadline - time.monotonic()
            log.write(f"\n{'=' * 70}\n# round {i + 1} ({left / 60:.1f} min left)\n{'=' * 70}\n")
            log.flush()

            rc_fuzz, t_fuzz = run(
                [
                    py, "-m", "pytest", "tests/test_property_equivalence.py",
                    "-q", "--no-header", "--hypothesis-profile=nightly",
                    # A fresh seed per round: replaying pass 1 teaches nothing.
                    f"--hypothesis-seed={int(time.time()) % 1_000_000}",
                ],
                root, log,
            )

            rc_bench, t_bench = run(
                [py, "benchmarks/benchmark_m100.py", "--m", "100"],
                root, log,
            )

            rounds.append(
                {
                    "round": i + 1,
                    "fuzz_rc": rc_fuzz,
                    "fuzz_s": round(t_fuzz, 1),
                    "bench_rc": rc_bench,
                    "bench_s": round(t_bench, 1),
                }
            )
            log.write(f"\n# round {i + 1}: fuzz_rc={rc_fuzz} bench_rc={rc_bench}\n")
            log.flush()

        # One benchmark snapshot per night, not per round: ~600 rounds would
        # otherwise leave 600 identical JSONs in the log dir.
        if rounds and bench.exists():
            shutil.copyfile(bench, out / f"bench-{stamp}.json")

        # Fill the rest of the window. Normally only the last partial round lands
        # here; this is what guarantees the runtime the anti-idle quota needs.
        remaining = deadline - time.monotonic()
        if remaining > 0:
            log.write(f"\n# filling {remaining / 60:.1f} min with idle load\n")
            log.flush()
            burn(remaining)

    passed = bool(rounds) and all(
        r["fuzz_rc"] == 0 and r["bench_rc"] == 0 for r in rounds
    )
    summary = {
        "schema": 1,
        "stamp": stamp,
        "budget_s": args.duration,
        "elapsed_s": round(time.monotonic() - started, 1),
        "rounds": rounds,
        "passed": passed,
        "log": log_path.name,
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    # Alert only on failure: a nightly that works every night should be silent,
    # otherwise the channel becomes noise nobody reads.
    bad = [r for r in rounds if r["fuzz_rc"] != 0 or r["bench_rc"] != 0]
    if bad:
        r = bad[0]
        failure_reason: str = (
            f"{len(bad)}/{len(rounds)} round(s) failed. "
            f"First: round {r['round']} fuzz_rc={r['fuzz_rc']} bench_rc={r['bench_rc']}.\n"
            f"Log: {log_path}"
        )
    elif not rounds:
        failure_reason = (
            f"No round fits in {args.duration:.0f}s (need >{MIN_ROUND_S:.0f}s) — "
            f"nothing was verified.\nLog: {log_path}"
        )
    else:
        failure_reason = ""
    if failure_reason and args.ntfy_topic:
        notify(args.ntfy_topic, f"cvsim nightly FAILED ({stamp})", failure_reason)

    if not rounds:
        # Not a pass: the budget was too small to fit even one round, so nothing
        # was verified. Fail loudly instead of reporting an empty success.
        print(
            f"[nightly] no round fits in {args.duration:.0f}s "
            f"(need >{MIN_ROUND_S:.0f}s) → {summary_path}"
        )
        return 2
    print(
        f"[nightly] {len(rounds)} round(s), "
        f"{'PASS' if passed else 'FAIL'} → {summary_path}"
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
