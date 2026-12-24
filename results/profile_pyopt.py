#!/usr/bin/env python3
"""Profile edit.py components; medians of 5. Usage: python profile_pyopt.py LABEL"""
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(r".")
EDIT = str(BASE / "py" / "edit.py")
WORK = BASE / "results" / "work-profile"
PY = sys.executable
LABEL = sys.argv[1] if len(sys.argv) > 1 else "run"


def timed(cmd, inp=None):
    t0 = time.perf_counter()
    r = subprocess.run(cmd, input=inp, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=60)
    return (time.perf_counter() - t0) * 1000.0, r


def median5(name, fn):
    runs, meta = [], {}
    for _ in range(5):
        ms, r = fn()
        runs.append(round(ms, 2))
        meta = {"rc": r.returncode, "out_len": len(r.stdout or ""), "err": (r.stderr or "")[:160]}
    med = round(statistics.median(runs), 2)
    print(f"{LABEL} {name}: median={med}ms runs={runs} {meta}", flush=True)
    return med


def regen24():
    d = WORK / "b24"
    d.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = d / f"f{i:02d}.txt"
        p.write_bytes(b"hello world\n")
        files.append(p)
    return files


def payload(files, dry, extra=None, per_op=None):
    ops = []
    for p in files:
        o = {"op": "replace", "path": str(p), "old": "hello", "new": "HELLO", "count": "1"}
        if per_op:
            o.update(per_op)
        ops.append(o)
    body = {"mode": "sequential", "dry_run": dry, "ops": ops}
    if extra:
        body.update(extra)
    return json.dumps(body)


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    # interpreter floor + per-module import costs
    median5("floor_python_c_pass", lambda: timed([PY, "-c", "pass"]))
    for mod in ("argparse", "difflib", "hashlib", "json", "re", "tempfile", "os,sys"):
        median5(f"import_{mod}", (lambda m: lambda: timed([PY, "-c", f"import {m}"]))(mod))
    median5("spawn_only_help", lambda: timed([PY, EDIT, "--help"]))

    def cold_single():
        f = WORK / "cold.txt"
        f.write_bytes(b"hello world hello\n")
        return timed([PY, EDIT, "replace", str(f), "hello", "HELLO", "--count=2"])
    median5("cold_single_replace", cold_single)

    def b24(dry, extra=None, per_op=None):
        files = regen24()
        return timed([PY, EDIT, "batch", "--ops", "-"], payload(files, dry, extra, per_op))
    median5("batch24_dry", lambda: b24(True))
    median5("batch24_real_sync_backup", lambda: b24(False))
    median5("batch24_nosync_nobackup", lambda: b24(False, per_op={"backup": False, "sync": False}))
    median5("batch24_real_diff_false", lambda: b24(False, extra={"diff": False}))

    # daemon: 5 sessions; warm ping, then 20 timed pings + 24 timed replaces
    ping_totals, repl_totals = [], []
    for s in range(5):
        files = regen24()
        proc = subprocess.Popen([PY, EDIT, "serve"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", bufsize=1)
        try:
            proc.stdin.write(json.dumps({"id": 0, "op": "ping"}) + "\n"); proc.stdin.flush()
            proc.stdout.readline()
            t0 = time.perf_counter()
            for i in range(20):
                proc.stdin.write(json.dumps({"id": i + 1, "op": "ping"}) + "\n"); proc.stdin.flush()
                proc.stdout.readline()
            ping_totals.append(round((time.perf_counter() - t0) * 1000.0, 2))
            t0 = time.perf_counter()
            for i, p in enumerate(files):
                req = {"id": 100 + i, "op": "replace", "path": str(p), "old": "hello", "new": "HELLO", "count": "1"}
                proc.stdin.write(json.dumps(req) + "\n"); proc.stdin.flush()
                proc.stdout.readline()
            repl_totals.append(round((time.perf_counter() - t0) * 1000.0, 2))
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
    pt = round(statistics.median(ping_totals), 2)
    rt = round(statistics.median(repl_totals), 2)
    print(f"{LABEL} daemon_ping20_total: median={pt}ms runs={ping_totals} per_ping={round(pt/20,2)}ms", flush=True)
    print(f"{LABEL} daemon_replace24_total: median={rt}ms runs={repl_totals} per_op={round(rt/24,2)}ms", flush=True)


if __name__ == "__main__":
    main()
