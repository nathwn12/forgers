#!/usr/bin/env python3
"""Component profiler for editgo.exe (before/after optimization comparison).

Components (medians of 9 subprocess runs unless noted):
  spawn-only, cold-single, batch24 dry/real x3, batch24 diff:false payload/CLI,
  daemon ping (in-session median of 200), daemon replace (median of 5, in-session).
Optional env EDITGO_HELLO=<exe>: also measures that exe's --help spawn median.
"""
import json, os, statistics, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXE = str(HERE / "editgo.exe")
W = HERE / "profile-work"
W.mkdir(exist_ok=True)
SINGLE = W / "single.txt"
B24 = W / "bench24.txt"
N = 9

def tokens():
    return " ".join(f"t{i:02d}" for i in range(24)) + "\n"

def payload(sync=None, backup=None, dry=False, diff=None):
    ops = []
    for i in range(24):
        op = {"op": "replace", "path": str(B24), "old": f"t{i:02d}", "new": f"T{i:02d}", "count": "1"}
        if sync is not None:
            op["sync"] = sync
        if backup is not None:
            op["backup"] = backup
        ops.append(op)
    body = {"mode": "sequential", "dry_run": dry, "ops": ops}
    if diff is not None:
        body["diff"] = diff
    return json.dumps(body)

def bench(label, cmd, stdin_data=None, regen=None):
    times, last = [], None
    for _ in range(N):
        if regen:
            regen()
        t0 = time.perf_counter()
        r = subprocess.run(cmd, input=stdin_data, capture_output=True, text=True)
        times.append((time.perf_counter() - t0) * 1000)
        last = r
    med = statistics.median(times)
    print(f"{label}: median={med:.3f}ms min={min(times):.3f}ms runs={[round(t,2) for t in times]} rc={last.returncode} outlen={len(last.stdout or '')}", flush=True)
    return med

def regen_single():
    SINGLE.write_text("hello world hello\n", encoding="utf-8", newline="")

def regen24():
    B24.write_text(tokens(), encoding="utf-8", newline="")

print(f"exe={EXE} size={os.path.getsize(EXE)}")
bench("spawn-only(--help)", [EXE, "--help"])
hello = os.environ.get("EDITGO_HELLO")
if hello:
    bench("hello-go-floor(--help)", [hello, "--help"])
bench("cold-single", [EXE, "replace", str(SINGLE), "hello", "HELLO", "--count=2", "--no-backup"], regen=regen_single)
bench("batch24-dry(diff-on)", [EXE, "batch", "--ops", "-"], stdin_data=payload(dry=True), regen=regen24)
bench("batch24-real(sync+backup)", [EXE, "batch", "--ops", "-"], stdin_data=payload(), regen=regen24)
bench("batch24-real(nosync+nobackup)", [EXE, "batch", "--ops", "-"], stdin_data=payload(sync=False, backup=False), regen=regen24)
bench("batch24-dry(diff:false-payload)", [EXE, "batch", "--ops", "-"], stdin_data=payload(dry=True, diff=False), regen=regen24)
bench("batch24-real(diff:false-payload)", [EXE, "batch", "--ops", "-"], stdin_data=payload(diff=False), regen=regen24)
bench("batch24-real(--no-diff-cli)", [EXE, "batch", "--ops", "-", "--no-diff"], stdin_data=payload(), regen=regen24)

# --- daemon (serve) in-session timings ---
def daemon():
    p = subprocess.Popen([EXE, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         text=True, encoding="utf-8", bufsize=1)
    rid = [0]
    def req(obj):
        rid[0] += 1
        obj = {"id": rid[0], **obj}
        t0 = time.perf_counter()
        p.stdin.write(json.dumps(obj) + "\n")
        p.stdin.flush()
        line = p.stdout.readline()
        ms = (time.perf_counter() - t0) * 1000
        return ms, json.loads(line) if line.strip() else {}
    try:
        first_ms, r0 = req({"op": "ping"})
        assert r0.get("out") == "pong", r0
        pings = []
        for _ in range(200):
            ms, r = req({"op": "ping"})
            assert r.get("out") == "pong", r
            pings.append(ms)
        print(f"daemon-ping-first: {first_ms:.3f}ms", flush=True)
        print(f"daemon-ping(in-session, n=200): median={statistics.median(pings):.3f}ms min={min(pings):.3f}ms p90={sorted(pings)[180]:.3f}ms", flush=True)
        reps = []
        for _ in range(5):
            regen_single()
            ms, r = req({"op": "replace", "path": str(SINGLE), "old": "hello", "new": "HELLO", "count": 2})
            assert r.get("ok") is True, r
            reps.append(ms)
        print(f"daemon-replace(sync+backup, n=5): median={statistics.median(reps):.3f}ms runs={[round(t,2) for t in reps]}", flush=True)
    finally:
        try:
            p.stdin.close()
        except BrokenPipeError:
            pass
        p.wait(timeout=10)

daemon()
print("profile done")
