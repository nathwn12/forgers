#!/usr/bin/env python3
"""5-way SEQUENTIAL speed race S1-S10: python/go/rust/blood + blood-old baseline.

Fairness protocol (per owner): within each category, contenders run one at a
time in fixed blocks (all rounds for one wrapper, then the next) - never
interleaved or concurrent - so no contender steals process power from
another. Fixtures regenerated immediately before every timed run.
Medians: S1/S2 x7, S3/S4/S5/S9 x5, daemon S6/S7/S8 x3 sessions,
S10 ping = 200 sequential pings, p50 reported.
Winner computed over the four current contenders; blood-old is a
reference baseline (pre-phase-3.5 defects restored on current source,
plain build) and never wins.
"""
import hashlib
import json
import queue
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if not (BASE / "SPEC.md").exists():
    BASE = Path(r"S:\artifacts\forgers")
RACEDIR = BASE / "results" / "speed-race"
WORKROOT = Path(r"S:\artifacts\probe-r5\race-work")

CONTENDERS = {
    "python": [sys.executable, str(BASE / "python" / "edit.py")],
    "go": [str(BASE / "go" / "editgo.exe")],
    "rust": [str(BASE / "rust" / "target" / "x86_64-pc-windows-gnu" / "release" / "editrs.exe")],
    "blood": [str(BASE / "blood" / "editblood.exe")],
    "blood-old": [r"S:\artifacts\retained\blood-baseline\editblood-old.exe"],
}
GATE = {
    "python": BASE / "python" / "edit.py",
    "go": BASE / "go" / "editgo.exe",
    "rust": BASE / "rust" / "target" / "x86_64-pc-windows-gnu" / "release" / "editrs.exe",
    "blood": BASE / "blood" / "editblood.exe",
    "blood-old": Path(r"S:\artifacts\retained\blood-baseline\editblood-old.exe"),
}
NAMES = ["python", "go", "rust", "blood", "blood-old"]
CURRENT = NAMES[:4]
ERRORS = []


def note_err(cat, name, msg):
    ERRORS.append(f"{cat} {name}: {msg}")
    print(f"ERROR {cat} {name}: {msg}", flush=True)


def winner_of(m):
    vals = {k: m[k] for k in CURRENT if m.get(k) is not None}
    return min(vals, key=lambda k: vals[k]) if len(vals) == len(CURRENT) else None


def wdir(name):
    d = WORKROOT / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def timed_run(cmd, args, inp=None, timeout=60):
    t0 = time.perf_counter()
    r = subprocess.run(list(cmd) + list(args), input=inp, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout)
    return r.returncode, r.stdout or "", r.stderr or "", (time.perf_counter() - t0) * 1000.0


def med(xs):
    vals = [x for x in xs if x is not None]
    return round(statistics.median(vals), 3) if vals else None


def batch_payload(mode, dry_run, ops, extra=None):
    p = {"mode": mode, "dry_run": dry_run, "ops": ops}
    if extra:
        p.update(extra)
    return json.dumps(p)


# --------------------------------------------------------------- regen
def regen_s2(name):
    f = wdir(name) / "s2" / "single.txt"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("prefix unique_race_token_xyz suffix\n", encoding="utf-8", newline="\n")
    return f


def regen_s3file(name):
    f = wdir(name) / "s3" / "batch24.txt"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("".join(f"tok{i:02d}\n" for i in range(24)), encoding="utf-8", newline="\n")
    return f


def s3_ops(f):
    return [{"op": "replace", "path": str(f), "old": f"tok{i:02d}", "new": f"TOK{i:02d}", "count": "1"} for i in range(24)]


def regen_s4(name):
    d = wdir(name) / "s4"
    d.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = d / f"f{i:02d}.txt"
        p.write_bytes(b"hello world\n")
        files.append(p)
    return files


def regen_s6(name):
    d = wdir(name) / "s6"
    d.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = d / f"w{i:02d}.txt"
        p.write_bytes(b"hello world hello\n")
        files.append(p)
    return files


def regen_s7(name):
    d = wdir(name) / "s7"
    d.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = d / f"h{i:02d}.txt"
        p.write_text(f"race hash fixture {i}\n", encoding="utf-8", newline="\n")
        files.append(p)
    return files


def regen_s9(name):
    d = wdir(name) / "s9corpus"
    d.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(20):
        p = d / f"g{i:02d}.txt"
        needle_line = 100 + i * 37
        lines = []
        for ln in range(1, 2001):
            if ln == needle_line:
                lines.append("hit NEEDLE_race_xyz hit\n")
            else:
                lines.append(f"filler f{i:02d} line {ln} lorem ipsum dolor sit amet\n")
        p.write_text("".join(lines), encoding="utf-8", newline="\n")
        files.append(p)
    return files


# --------------------------------------------------------------- cold categories (sequential blocks)
def cat_s1():
    runs = {n: [] for n in NAMES}
    rcs = {n: [] for n in NAMES}
    for name in NAMES:
        for rnd in range(7):
            try:
                rc, out, err, ms = timed_run(CONTENDERS[name], ["--help"])
                runs[name].append(round(ms, 3))
                rcs[name].append(rc)
                if rc != 0 and name not in ("blood", "blood-old"):
                    note_err("S1", name, f"round{rnd} rc={rc} err={err.strip()[:200]}")
            except Exception as e:
                note_err("S1", name, f"round{rnd} {e!r}")
    m = {n: med(runs[n]) for n in NAMES}
    return {"name": "S1 spawn-only (--help)", "runs_ms": runs, "rcs": rcs,
            "median_ms": m, "winner": winner_of(m)}


def cat_s2():
    runs = {n: [] for n in NAMES}
    rcs = {n: [] for n in NAMES}
    out_ok = {n: [] for n in NAMES}
    for name in NAMES:
        for rnd in range(7):
            f = regen_s2(name)
            try:
                rc, out, err, ms = timed_run(CONTENDERS[name],
                                             ["replace", str(f), "unique_race_token_xyz", "REPLACED_token", "--no-backup"])
                runs[name].append(round(ms, 3))
                rcs[name].append(rc)
                ok = rc == 0 and f.read_text(encoding="utf-8") == "prefix REPLACED_token suffix\n"
                out_ok[name].append(bool(ok))
                if not ok:
                    note_err("S2", name, f"round{rnd} rc={rc} content_ok={ok} err={err.strip()[:200]}")
            except Exception as e:
                note_err("S2", name, f"round{rnd} {e!r}")
    m = {n: med(runs[n]) for n in NAMES}
    return {"name": "S2 cold-single replace unique token --no-backup", "runs_ms": runs, "rcs": rcs,
            "content_ok": out_ok, "median_ms": m, "winner": winner_of(m)}


def cat_batch_s3_s5(diff_off, cat):
    runs = {n: [] for n in NAMES}
    rcs = {n: [] for n in NAMES}
    out_lens = {n: [] for n in NAMES}
    content_ok = {n: [] for n in NAMES}
    for name in NAMES:
        for rnd in range(5):
            f = regen_s3file(name)
            extra = {"diff": False} if diff_off else None
            payload = batch_payload("sequential", False, s3_ops(f), extra)
            try:
                rc, out, err, ms = timed_run(CONTENDERS[name], ["batch", "--ops", "-"], inp=payload)
                runs[name].append(round(ms, 3))
                rcs[name].append(rc)
                out_lens[name].append(len(out))
                text = f.read_text(encoding="utf-8", errors="replace")
                ok = rc == 0 and "TOK23" in text and "tok23" not in text
                content_ok[name].append(bool(ok))
                if not ok:
                    note_err(cat, name, f"round{rnd} rc={rc} content_ok={ok} err={err.strip()[:200]}")
            except Exception as e:
                note_err(cat, name, f"round{rnd} {e!r}")
    m = {n: med(runs[n]) for n in NAMES}
    label = f"{cat} batch24 sequential 1file" + (" diff:false" if diff_off else " diff-default-on")
    return {"name": label, "runs_ms": runs, "rcs": rcs, "stdout_lens": out_lens,
            "content_ok": content_ok, "median_ms": m, "winner": winner_of(m)}


def cat_s4():
    runs = {n: [] for n in NAMES}
    rcs = {n: [] for n in NAMES}
    content_ok = {n: [] for n in NAMES}
    for name in NAMES:
        for rnd in range(5):
            files = regen_s4(name)
            ops = [{"op": "replace", "path": str(p), "old": "hello", "new": "HELLO", "count": "1"} for p in files]
            payload = batch_payload("parallel", False, ops)
            try:
                rc, out, err, ms = timed_run(CONTENDERS[name], ["batch", "--ops", "-"], inp=payload)
                runs[name].append(round(ms, 3))
                rcs[name].append(rc)
                ok = rc == 0 and all(p.read_bytes() == b"HELLO world\n" for p in files)
                content_ok[name].append(bool(ok))
                if not ok:
                    note_err("S4", name, f"round{rnd} rc={rc} content_ok={ok} err={err.strip()[:200]}")
            except Exception as e:
                note_err("S4", name, f"round{rnd} {e!r}")
    m = {n: med(runs[n]) for n in NAMES}
    return {"name": "S4 batch24 parallel 24files", "runs_ms": runs, "rcs": rcs,
            "content_ok": content_ok, "median_ms": m, "winner": winner_of(m)}


def cat_s9():
    runs = {n: [] for n in NAMES}
    rcs = {n: [] for n in NAMES}
    hits = {n: [] for n in NAMES}
    for name in NAMES:
        for rnd in range(5):
            files = regen_s9(name)
            args = ["grep", "NEEDLE_race_xyz"] + [str(p) for p in files]
            try:
                rc, out, err, ms = timed_run(CONTENDERS[name], args)
                runs[name].append(round(ms, 3))
                rcs[name].append(rc)
                c = sum(1 for line in out.splitlines() if "NEEDLE_race_xyz" in line)
                hits[name].append(c)
                if rc != 0 or c != 20:
                    note_err("S9", name, f"round{rnd} rc={rc} hit_lines={c} err={err.strip()[:200]}")
            except Exception as e:
                note_err("S9", name, f"round{rnd} {e!r}")
    m = {n: med(runs[n]) for n in NAMES}
    return {"name": "S9 cold grep corpus 20filesx2000lines needle=20", "runs_ms": runs, "rcs": rcs,
            "hit_lines": hits, "median_ms": m, "winner": winner_of(m)}


# --------------------------------------------------------------- daemon (serve)
class Serve:
    def __init__(self, cmd):
        self.proc = subprocess.Popen(list(cmd) + ["serve"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, encoding="utf-8", errors="replace", bufsize=1)
        self.q = queue.Queue()

        def reader():
            try:
                for line in self.proc.stdout:
                    self.q.put(line)
            except Exception:
                pass
            self.q.put(None)

        threading.Thread(target=reader, daemon=True).start()

    def send(self, req, timeout=30):
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        line = self.q.get(timeout=timeout)
        if line is None:
            raise RuntimeError(f"serve EOF waiting id={req.get('id')}")
        return json.loads(line)

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except Exception:
                pass


def cat_s6():
    sessions = {n: [] for n in NAMES}
    for name in NAMES:
        for s in range(3):
            files = regen_s6(name)
            srv = None
            try:
                srv = Serve(CONTENDERS[name])
                warm = srv.send({"id": 0, "op": "ping"})
                if not (warm.get("ok") is True and warm.get("out") == "pong"):
                    note_err("S6", name, f"session{s} warmup ping resp={warm!r}")
                t0 = time.perf_counter()
                ok_count = 0
                for i, p in enumerate(files):
                    resp = srv.send({"id": i + 1, "op": "replace", "path": str(p),
                                     "old": "hello", "new": "HELLO", "count": "2", "backup": False})
                    if resp.get("id") == i + 1 and resp.get("ok") is True:
                        ok_count += 1
                    else:
                        note_err("S6", name, f"session{s} replace[{i}] resp={resp!r}")
                total = (time.perf_counter() - t0) * 1000.0
                files_ok = all(p.read_bytes() == b"HELLO world HELLO\n" for p in files)
                sessions[name].append({"total_ms": round(total, 3), "ms_per_op": round(total / 24.0, 3),
                                       "ops_ok": f"{ok_count}/24", "files_ok": bool(files_ok)})
                if ok_count != 24 or not files_ok:
                    note_err("S6", name, f"session{s} ops_ok={ok_count}/24 files_ok={files_ok}")
            except Exception as e:
                note_err("S6", name, f"session{s} {e!r}")
                sessions[name].append({"total_ms": None, "ms_per_op": None, "ops_ok": "0/24", "files_ok": False})
            finally:
                if srv is not None:
                    srv.close()
    totals = {n: [s["total_ms"] for s in sessions[n]] for n in NAMES}
    m = {n: med(totals[n]) for n in NAMES}
    perop = {n: (round(m[n] / 24.0, 3) if m[n] is not None else None) for n in NAMES}
    return {"name": "S6 daemon warm 24 sync replaces backup:false sync-default",
            "sessions": sessions, "median_total_ms": m, "ms_per_op": perop,
            "winner": winner_of(m)}


def cat_s7():
    sessions = {n: [] for n in NAMES}
    for name in NAMES:
        for s in range(3):
            files = regen_s7(name)
            expected = [hashlib.sha256(p.read_bytes()).hexdigest() for p in files]
            srv = None
            entry = {"hash_total_ms": None, "hash_ms_per_op": None, "hash_ops_ok": "0/24",
                     "read_total_ms_supplementary": None, "read_ms_per_op_supplementary": None,
                     "read_ops_ok_supplementary": "0/24", "read_error_supplementary": None}
            try:
                srv = Serve(CONTENDERS[name])
                warm = srv.send({"id": 0, "op": "ping"})
                if not (warm.get("ok") is True and warm.get("out") == "pong"):
                    note_err("S7", name, f"session{s} warmup ping resp={warm!r}")
                t0 = time.perf_counter()
                ok_count = 0
                for i, p in enumerate(files):
                    resp = srv.send({"id": 101 + i, "op": "hash", "path": str(p)})
                    if resp.get("id") == 101 + i and resp.get("ok") is True and expected[i] in str(resp.get("out", "")):
                        ok_count += 1
                    else:
                        note_err("S7", name, f"session{s} hash[{i}] resp={resp!r}")
                htotal = (time.perf_counter() - t0) * 1000.0
                entry["hash_total_ms"] = round(htotal, 3)
                entry["hash_ms_per_op"] = round(htotal / 24.0, 3)
                entry["hash_ops_ok"] = f"{ok_count}/24"
                if ok_count != 24:
                    note_err("S7", name, f"session{s} hash ops_ok={ok_count}/24")
                try:
                    t0 = time.perf_counter()
                    rok = 0
                    for i, p in enumerate(files):
                        resp = srv.send({"id": 201 + i, "op": "read", "path": str(p)})
                        if resp.get("id") == 201 + i and resp.get("ok") is True and f"race hash fixture {i}" in str(resp.get("out", "")):
                            rok += 1
                    rtotal = (time.perf_counter() - t0) * 1000.0
                    entry["read_total_ms_supplementary"] = round(rtotal, 3)
                    entry["read_ms_per_op_supplementary"] = round(rtotal / 24.0, 3)
                    entry["read_ops_ok_supplementary"] = f"{rok}/24"
                except Exception as e:
                    entry["read_error_supplementary"] = repr(e)
            except Exception as e:
                note_err("S7", name, f"session{s} {e!r}")
            finally:
                if srv is not None:
                    srv.close()
            sessions[name].append(entry)
    m = {n: med([s["hash_total_ms"] for s in sessions[n]]) for n in NAMES}
    perop = {n: (round(m[n] / 24.0, 3) if m[n] is not None else None) for n in NAMES}
    mread = {n: med([s["read_total_ms_supplementary"] for s in sessions[n]]) for n in NAMES}
    perop_read = {n: (round(mread[n] / 24.0, 3) if mread[n] is not None else None) for n in NAMES}
    return {"name": "S7 daemon warm 24 hash ops via serve (+supplementary 24 reads)",
            "sessions": sessions, "median_total_ms": m, "ms_per_op": perop,
            "read_median_total_ms_supplementary": mread, "read_ms_per_op_supplementary": perop_read,
            "winner": winner_of(m)}


def cat_s8():
    sessions = {n: [] for n in NAMES}
    for name in NAMES:
        for s in range(3):
            srv = None
            try:
                srv = Serve(CONTENDERS[name])
                warm = srv.send({"id": 0, "op": "ping"})
                if not (warm.get("ok") is True and warm.get("out") == "pong"):
                    note_err("S8", name, f"session{s} warmup ping resp={warm!r}")
                t0 = time.perf_counter()
                ok_count = 0
                for i in range(7):
                    resp = srv.send({"id": i + 1, "op": "run",
                                     "argv": [sys.executable, "-c", "print('runop-ok-race')"],
                                     "timeout": 15})
                    if resp.get("id") == i + 1 and resp.get("ok") is True and "runop-ok-race" in str(resp.get("out", "")):
                        ok_count += 1
                    else:
                        note_err("S8", name, f"session{s} run[{i}] resp={resp!r}")
                total = (time.perf_counter() - t0) * 1000.0
                sessions[name].append({"total_ms": round(total, 3), "ms_per_op": round(total / 7.0, 3),
                                       "ops_ok": f"{ok_count}/7"})
                if ok_count != 7:
                    note_err("S8", name, f"session{s} ops_ok={ok_count}/7")
            except Exception as e:
                note_err("S8", name, f"session{s} {e!r}")
                sessions[name].append({"total_ms": None, "ms_per_op": None, "ops_ok": "0/7"})
            finally:
                if srv is not None:
                    srv.close()
    m = {n: med([s["total_ms"] for s in sessions[n]]) for n in NAMES}
    perop = {n: (round(m[n] / 7.0, 3) if m[n] is not None else None) for n in NAMES}
    return {"name": "S8 daemon run-op 7 sync run argv [python,-c,print]",
            "sessions": sessions, "median_total_ms": m, "ms_per_op": perop,
            "winner": winner_of(m)}


def cat_s10():
    # serve ping round-trip latency: 200 sequential pings, warmup excluded
    p50s = {n: None for n in NAMES}
    maxs = {n: None for n in NAMES}
    medians = {n: None for n in NAMES}
    all_lat = {}
    for name in NAMES:
        srv = None
        try:
            srv = Serve(CONTENDERS[name])
            for i in range(5):
                srv.send({"id": 9000 + i, "op": "ping"})
            lat = []
            for i in range(200):
                t0 = time.perf_counter()
                resp = srv.send({"id": 10000 + i, "op": "ping"})
                lat.append((time.perf_counter() - t0) * 1000.0)
                if not (resp.get("ok") is True and resp.get("out") == "pong"):
                    note_err("S10", name, f"ping[{i}] resp={resp!r}")
                    break
            all_lat[name] = [round(x, 3) for x in lat]
            if lat:
                srt = sorted(lat)
                p50s[name] = round(srt[len(srt) // 2], 3)
                maxs[name] = round(srt[-1], 3)
                medians[name] = round(statistics.median(lat), 3)
        except Exception as e:
            note_err("S10", name, f"{e!r}")
        finally:
            if srv is not None:
                srv.close()
    return {"name": "S10 serve ping round-trip 200 sequential (client wall)",
            "p50_ms": p50s, "median_ms": medians, "max_ms": maxs, "latencies_ms": all_lat,
            "winner": winner_of(p50s)}


# --------------------------------------------------------------- main
def warmup():
    for name in NAMES:
        f = wdir(name) / "warmup.txt"
        f.write_text("warm hello warm\n", encoding="utf-8", newline="\n")
        timed_run(CONTENDERS[name], ["--help"])
        f.write_text("warm hello warm\n", encoding="utf-8", newline="\n")
        timed_run(CONTENDERS[name], ["replace", str(f), "hello", "HELLO", "--count=1", "--no-backup"])


def fmt_row(cat, c):
    m = c.get("median_ms") or c.get("median_total_ms") or c.get("p50_ms") or {}
    parts = " ".join(f"{n}={m.get(n)}ms" for n in NAMES)
    return f"{cat} {c['name']} | {parts} | winner={c.get('winner')}"


def main():
    RACEDIR.mkdir(parents=True, exist_ok=True)
    WORKROOT.mkdir(parents=True, exist_ok=True)
    present = {n: GATE[n].is_file() for n in NAMES}
    print(f"present={present}", flush=True)
    if not all(present.values()):
        print("MISSING CONTENDER - aborting race", flush=True)
        return
    warmup()
    cats = {}
    for key, fn in [("S1", cat_s1), ("S2", cat_s2)]:
        cats[key] = fn()
        print(fmt_row(key, cats[key]), flush=True)
    cats["S3"] = cat_batch_s3_s5(False, "S3")
    print(fmt_row("S3", cats["S3"]) + f" stdout_lens={cats['S3']['stdout_lens']}", flush=True)
    cats["S4"] = cat_s4()
    print(fmt_row("S4", cats["S4"]), flush=True)
    cats["S5"] = cat_batch_s3_s5(True, "S5")
    print(fmt_row("S5", cats["S5"]) + f" stdout_lens={cats['S5']['stdout_lens']}", flush=True)
    for key, fn in [("S6", cat_s6), ("S7", cat_s7), ("S8", cat_s8)]:
        cats[key] = fn()
        print(fmt_row(key, cats[key]) + f" ms_per_op={cats[key]['ms_per_op']}", flush=True)
    cats["S9"] = cat_s9()
    print(fmt_row("S9", cats["S9"]) + f" hit_lines={cats['S9']['hit_lines']}", flush=True)
    cats["S10"] = cat_s10()
    print(fmt_row("S10", cats["S10"]), flush=True)

    batch_cats = ["S3", "S4", "S5"]
    per_contender_best = {}
    for n in CURRENT:
        cand = {c: cats[c]["median_ms"][n] for c in batch_cats if cats[c]["median_ms"].get(n) is not None}
        if cand:
            bc = min(cand, key=lambda k: cand[k])
            per_contender_best[n] = {"category": bc, "median_ms": cand[bc],
                                     "per_edit_ms": round(cand[bc] / 24.0, 3),
                                     "ratio_88ms_over_per_edit": round(88.0 / (cand[bc] / 24.0), 3)}
    overall_best_name = min(per_contender_best, key=lambda k: per_contender_best[k]["per_edit_ms"]) if per_contender_best else None
    derived_a = {"per_contender_best_batch24": per_contender_best,
                 "best_contender": overall_best_name,
                 "best_per_edit_ms": per_contender_best[overall_best_name]["per_edit_ms"] if overall_best_name else None,
                 "best_category": per_contender_best[overall_best_name]["category"] if overall_best_name else None,
                 "ratio_88ms_over_best_per_edit": per_contender_best[overall_best_name]["ratio_88ms_over_per_edit"] if overall_best_name else None,
                 "note": "best = min median over S3/S4/S5 per contender, divided by 24 edits; ratio = 88 / best_per_edit_ms"}
    derived_b = {}
    for n in CURRENT:
        cold = cats["S2"]["median_ms"].get(n)
        dop = cats["S6"]["ms_per_op"].get(n)
        derived_b[n] = {"cold_single_S2_median_ms": cold, "daemon_per_op_S6_ms": dop,
                        "ratio_cold_over_daemon_per_op": round(cold / dop, 3) if (cold is not None and dop) else None}
    derived_c = {}
    for k, c in cats.items():
        m = c.get("median_ms") or c.get("median_total_ms") or c.get("p50_ms") or {}
        old, new = m.get("blood-old"), m.get("blood")
        derived_c[k] = {"blood_old_ms": old, "blood_new_ms": new,
                        "speedup_old_over_new": round(old / new, 3) if (old and new) else None}
    print(f"DERIVED-A {json.dumps(derived_a)}", flush=True)
    print(f"DERIVED-B {json.dumps(derived_b)}", flush=True)
    print(f"DERIVED-C blood-old->blood {json.dumps(derived_c)}", flush=True)

    def measured(c):
        m = c.get("median_ms") or c.get("median_total_ms") or c.get("p50_ms") or {}
        return all(m.get(n) is not None for n in CURRENT)
    all_measured = all(measured(cats[k]) for k in cats)
    out = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "method": {
            "timing": "spawn-to-exit wall via subprocess direct (no shell); daemon total = perf_counter around sequential send/recv loop after untimed ping warmup",
            "fairness": "SEQUENTIAL blocks: within each category each contender completes all its rounds alone before the next contender starts; nothing else runs during timing",
            "fixtures": "identical bytes per contender under race-work/<contender>/; regenerated immediately before every timed run",
            "medians": "S1 x7, S2 x7, S3/S4/S5/S9 x5, daemon S6/S7/S8 = 3 sessions median (all session totals retained), S10 = 200 sequential pings p50",
            "warmup": "one untimed --help + one untimed replace per contender before timing; serve sessions warm with untimed ping",
            "blood_old_baseline": "pre-phase-3.5 defects restored on current Blood source (2ms recv_timeout polling serve loop + per-write backup re-read) and plain `blood build` (no --release/--opt/--lto); same feature surface as current Blood",
            "winner_scope": "winner computed over python/go/rust/blood only; blood-old is a reference baseline",
            "cmds": CONTENDERS,
        },
        "present": present,
        "categories": cats,
        "derived": {"a_best_batch24_vs_88ms": derived_a, "b_daemon_vs_cold_per_contender": derived_b,
                    "c_blood_old_vs_new": derived_c},
        "errors": ERRORS,
        "all_measured": bool(all_measured),
    }
    text = json.dumps(out, indent=2)
    (RACEDIR / "speed-race.json").write_text(text, encoding="utf-8")
    (BASE / "results" / "speed-race.json").write_text(text, encoding="utf-8")
    print(f"WROTE {RACEDIR / 'speed-race.json'} and {BASE / 'results' / 'speed-race.json'} all_measured={all_measured} errors={len(ERRORS)}", flush=True)


if __name__ == "__main__":
    main()
