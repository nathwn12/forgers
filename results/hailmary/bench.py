#!/usr/bin/env python3
"""Hail-mary bench: warm-fixture SEQUENTIAL medians for all four wrappers.

Protocol (differs from speed-race/race.py in one named way): fixtures are
warm-read by the harness (bytes read and discarded) immediately before each
timed run. On this host a freshly written file costs ~8ms/MB extra on its
first read (OS filter scan; pure-Python read_bytes of the 1.9MB S9 corpus
measures 169ms cold vs 1.9ms warm), identical for every contender, so the
regen-per-run race protocol was measuring the filter, not the wrappers.
Everything else mirrors race.py: one wrapper at a time per category,
identical regenerated fixture bytes, medians, content verified every round.

Usage: python bench.py <label> [--only cat1,cat2]
Writes results/hailmary/<label>.json. Fixtures under
$FORGERS_HAILMARY_WORK or S:\\artifacts\\_scratch\\forgers-hailmary\\bench-work.
"""
import json
import os
import queue
import shutil
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
WORKROOT = Path(os.environ.get("FORGERS_HAILMARY_WORK",
                               r"S:\artifacts\_scratch\forgers-hailmary\bench-work"))
CONTENDERS = {
    "python": [sys.executable, str(BASE / "python" / "edit.py")],
    "go": [str(BASE / "go" / "editgo.exe")],
    "rust": [str(BASE / "rust" / "target" / "x86_64-pc-windows-gnu" / "release" / "editrs.exe")],
    "blood": [str(BASE / "blood" / "editblood.exe")],
}
NAMES = ["python", "go", "rust", "blood"]
ERRORS = []


def note_err(cat, name, msg):
    ERRORS.append(f"{cat} {name}: {msg}")
    print(f"ERROR {cat} {name}: {msg}", flush=True)


def wdir(name):
    d = WORKROOT / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def warm(paths):
    for p in paths:
        try:
            Path(p).read_bytes()
        except OSError:
            pass


def timed_run(cmd, args, inp=None, timeout=60):
    t0 = time.perf_counter()
    r = subprocess.run(list(cmd) + list(args), input=inp, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout)
    return r.returncode, r.stdout or "", r.stderr or "", (time.perf_counter() - t0) * 1000.0


def med(xs):
    vals = [x for x in xs if x is not None]
    return round(statistics.median(vals), 3) if vals else None


def winner_of(m):
    vals = {k: m[k] for k in NAMES if m.get(k) is not None}
    return min(vals, key=lambda k: vals[k]) if len(vals) == len(NAMES) else None


# ------------------------------------------------------------------ fixtures
def gen_small(d):
    f = d / "small.txt"
    f.write_bytes(b"hello world hello\n")
    return f


def gen_s2(d):
    f = d / "s2.txt"
    f.write_text("prefix unique_race_token_xyz suffix\n", encoding="utf-8", newline="\n")
    return f


def gen_batch24(d):
    f = d / "batch24.txt"
    f.write_text("".join(f"tok{i:02d}\n" for i in range(24)), encoding="utf-8", newline="\n")
    return f


def s3_ops(f):
    return [{"op": "replace", "path": str(f), "old": f"tok{i:02d}", "new": f"TOK{i:02d}", "count": "1"} for i in range(24)]


def gen_par24(d):
    sub = d / "par24"
    sub.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = sub / f"f{i:02d}.txt"
        p.write_bytes(b"hello world\n")
        files.append(p)
    return files


def gen_w24(d):
    sub = d / "w24"
    sub.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = sub / f"w{i:02d}.txt"
        p.write_bytes(b"hello world hello\n")
        files.append(p)
    return files


def gen_h24(d):
    sub = d / "h24"
    sub.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = sub / f"h{i:02d}.txt"
        p.write_text(f"race hash fixture {i}\n", encoding="utf-8", newline="\n")
        files.append(p)
    return files


def gen_corpus(d):
    sub = d / "corpus"
    sub.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(20):
        p = sub / f"g{i:02d}.txt"
        needle_line = 100 + i * 37
        lines = []
        for ln in range(1, 2001):
            lines.append("hit NEEDLE_race_xyz hit\n" if ln == needle_line
                         else f"filler f{i:02d} line {ln} lorem ipsum dolor sit amet\n")
        p.write_text("".join(lines), encoding="utf-8", newline="\n")
        files.append(p)
    return files


def big_line(i):
    if i == 199999:
        return f"line_{i:06d} filler TARGET_TOKEN end"
    if i % 10000 == 0:
        return f"line_{i:06d} filler needle_{i} tail"
    return f"line_{i:06d} filler text for benchmark row {i} padding {i * 7 % 997}"


def gen_big(d):
    f = d / "bigre.txt"
    if not f.exists() or f.stat().st_size < 1_000_000:
        with open(f, "w", encoding="utf-8", newline="\n") as fh:
            for i in range(1, 200001):
                fh.write(big_line(i) + "\n")
    return f


def work_file_text(idx):
    lines = [f"work file {idx:02d}", "TOKEN_OLD token TOKEN_OLD token"]
    for j in range(1, 21):
        lines.append(f"item_{j:03d} value {j * idx}")
    lines.append("TOKEN_OLD end")
    return "\n".join(lines) + "\n"


def write_file_text(idx):
    return "\n".join(f"written {idx:02d} payload line {k} " + "x" * 40 for k in range(200)) + "\n"


def gen_work50_pristine(d):
    sub = d / "pristine50"
    sub.mkdir(parents=True, exist_ok=True)
    for i in range(50):
        (sub / f"f{i:02d}.txt").write_text(work_file_text(i), encoding="utf-8", newline="\n")
    return sub


def reset_work50(d):
    pristine = d / "pristine50"
    work = d / "work50"
    if work.exists():
        shutil.rmtree(work)
    shutil.copytree(pristine, work)
    return [work / f"f{i:02d}.txt" for i in range(50)]


def tree_file_text(dd, n, ext):
    lines = [f"tree {dd} {n} {ext}"]
    for k in range(38):
        lines.append(f"filler {k} text {k * 13 % 500}")
    if ext == "txt":
        lines.insert(5, f"needle_{n} alpha")
        lines.insert(20, f"needle_{n + 1000} beta")
    return "\n".join(lines) + "\n"


def gen_tree(d):
    sub = d / "tree"
    files = []
    for dd in range(10):
        s = sub / f"sub{dd:02d}"
        s.mkdir(parents=True, exist_ok=True)
        for n in range(60):
            ext = ("txt", "log", "md")[n % 3]
            p = s / f"f{n:03d}.{ext}"
            p.write_text(tree_file_text(dd, n, ext), encoding="utf-8", newline="\n")
            files.append(p)
    return sub, sorted(files)


def gen_items(d):
    f = d / "items.txt"
    f.write_text("".join(f"item_{j:03d} value {j}\n" for j in range(2000)), encoding="utf-8", newline="\n")
    return f


# ------------------------------------------------------------------ cold runs
def run_cold(cat, label, rounds, setup):
    """setup(d) -> dict(args, inp=None, warm=[...], check(rc,out,err)->bool)."""
    runs = {n: [] for n in NAMES}
    for name in NAMES:
        d = wdir(name)
        cmd = CONTENDERS[name]
        for rnd in range(rounds):
            st = setup(d)
            warm(st.get("warm", []))
            try:
                rc, out, err, ms = timed_run(cmd, st["args"], st.get("inp"))
                runs[name].append(round(ms, 3))
                if not st["check"](rc, out, err):
                    note_err(cat, name, f"round{rnd} rc={rc} err={err.strip()[:200]} out={out[:120]!r}")
            except Exception as e:
                note_err(cat, name, f"round{rnd} {e!r}")
    m = {n: med(runs[n]) for n in NAMES}
    return {"name": label, "runs_ms": runs, "median_ms": m, "winner": winner_of(m)}


def cat_spawn(d):
    return {"args": ["--help"], "check": lambda rc, o, e: bool(o or e)}


def cat_check(d):
    f = gen_small(d)
    return {"args": ["check", str(f)], "warm": [f],
            "check": lambda rc, o, e: rc == 0 and "sha256=" in o}


def cat_read_head(d):
    f = gen_big(d)
    return {"args": ["read", str(f), "--head=100"], "warm": [f],
            "check": lambda rc, o, e: rc == 0 and len(o.splitlines()) == 100 and o.splitlines()[0].startswith("line_000001")}


def cat_read_mid(d):
    f = gen_big(d)
    return {"args": ["read", str(f), "--lines=100000-100050"], "warm": [f],
            "check": lambda rc, o, e: rc == 0 and o.splitlines() and o.splitlines()[0].startswith("line_100000")}


def cat_replace_nobackup(d):
    f = gen_s2(d)
    def chk(rc, o, e):
        return rc == 0 and f.read_text(encoding="utf-8") == "prefix REPLACED_token suffix\n"
    return {"args": ["replace", str(f), "unique_race_token_xyz", "REPLACED_token", "--no-backup"],
            "warm": [f], "check": chk}


def cat_replace_default(d):
    f = gen_small(d)
    def chk(rc, o, e):
        return rc == 0 and f.read_bytes() == b"HELLO world HELLO\n"
    return {"args": ["replace", str(f), "hello", "HELLO", "--count=2"], "warm": [f], "check": chk}


def _batch_inp(mode, ops, extra=None):
    p = {"mode": mode, "dry_run": False, "ops": ops}
    if extra:
        p.update(extra)
    return json.dumps(p)


def cat_batch24_diff(d):
    f = gen_batch24(d)
    def chk(rc, o, e):
        t = f.read_text(encoding="utf-8", errors="replace")
        return rc == 0 and "TOK23" in t and "tok23" not in t
    return {"args": ["batch", "--ops", "-"], "inp": _batch_inp("sequential", s3_ops(f)),
            "warm": [f], "check": chk}


def cat_batch24_nodiff(d):
    f = gen_batch24(d)
    def chk(rc, o, e):
        t = f.read_text(encoding="utf-8", errors="replace")
        return rc == 0 and "TOK23" in t and "tok23" not in t
    return {"args": ["batch", "--ops", "-"], "inp": _batch_inp("sequential", s3_ops(f), {"diff": False}),
            "warm": [f], "check": chk}


def cat_batch24_par(d):
    files = gen_par24(d)
    ops = [{"op": "replace", "path": str(p), "old": "hello", "new": "HELLO", "count": "1"} for p in files]
    def chk(rc, o, e):
        return rc == 0 and all(p.read_bytes() == b"HELLO world\n" for p in files)
    return {"args": ["batch", "--ops", "-"], "inp": _batch_inp("parallel", ops),
            "warm": files, "check": chk}


def _batch50_setup(d, ops_fn, check_fn):
    gen_work50_pristine(d)
    files = reset_work50(d)
    ops = ops_fn(files)
    payload = d / "_payload50.json"
    payload.write_text(json.dumps({"mode": "sequential", "dry_run": False, "ops": ops}), encoding="utf-8")
    def chk(rc, o, e):
        return rc == 0 and check_fn(files, o, e)
    return {"args": ["batch", "--ops", str(payload), "--no-backup", "--no-fsync"],
            "warm": files + [payload], "check": chk}


def cat_batch50_write(d):
    def chk(files, o, e):
        return all(files[i].read_text(encoding="utf-8") == write_file_text(i) for i in (0, 25, 49))
    return _batch50_setup(d, lambda fs: [{"op": "write", "path": str(p), "text": write_file_text(i)}
                                         for i, p in enumerate(fs)], chk)


def cat_batch50_edit(d):
    def chk(files, o, e):
        return all("TOKEN_NEW" in p.read_text(encoding="utf-8") and "TOKEN_OLD" not in p.read_text(encoding="utf-8")
                   for p in files)
    return _batch50_setup(d, lambda fs: [{"op": "replace", "path": str(p), "old": "TOKEN_OLD",
                                          "new": "TOKEN_NEW", "count": "any"} for p in fs], chk)


def cat_batch50_regex(d):
    def chk(files, o, e):
        import re as _re
        return all("ITEM_" in p.read_text(encoding="utf-8") and not _re.search(r"item_[0-9]+", p.read_text(encoding="utf-8"))
                   for p in files)
    return _batch50_setup(d, lambda fs: [{"op": "regex", "path": str(p), "pattern": r"item_([0-9]+)",
                                          "new": r"ITEM_\1", "count": "any"} for p in fs], chk)


def cat_grep_literal_corpus(d):
    files = gen_corpus(d)
    def chk(rc, o, e):
        return rc == 0 and sum(1 for ln in o.splitlines() if "NEEDLE_race_xyz" in ln) == 20
    return {"args": ["grep", "NEEDLE_race_xyz"] + [str(p) for p in files], "warm": files, "check": chk}


def cat_grep_regex_tree(d):
    sub, files = gen_tree(d)
    def chk(rc, o, e):
        return rc == 0 and sum(1 for ln in o.splitlines() if ln.strip()) == 400
    return {"args": ["grep", "--max=100000", r"needle_[0-9]+", str(sub)],
            "warm": files, "check": chk}


def cat_grep_regex_big(d):
    f = gen_big(d)
    def chk(rc, o, e):
        return rc == 0 and sum(1 for ln in o.splitlines() if "needle_" in ln) == 20
    return {"args": ["grep", "--max=100000", r"needle_[0-9]+", str(f)], "warm": [f], "check": chk}


def cat_grep_literal_big(d):
    f = gen_big(d)
    def chk(rc, o, e):
        return rc == 0 and sum(1 for ln in o.splitlines() if "TARGET_TOKEN" in ln) == 1
    return {"args": ["grep", "--max=100000", "TARGET_TOKEN", str(f)], "warm": [f], "check": chk}


def cat_glob_tree(d):
    sub, _files = gen_tree(d)
    def chk(rc, o, e):
        return rc == 0 and sum(1 for ln in o.splitlines() if ln.strip()) == 200
    return {"args": ["glob", "--root", str(sub), "**/*.txt"], "warm": [], "check": chk}


def cat_edit_large(d):
    src = gen_big(d)
    dst = d / "editbig.txt"
    shutil.copyfile(src, dst)
    def chk(rc, o, e):
        data = dst.read_bytes()
        return rc == 0 and b"REPLACED_TOKEN" in data and b"TARGET_TOKEN" not in data
    return {"args": ["replace", str(dst), "TARGET_TOKEN", "REPLACED_TOKEN", "--count=1", "--no-backup"],
            "warm": [dst], "check": chk}


def cat_edit_large_dry(d):
    f = gen_big(d)
    def chk(rc, o, e):
        return rc == 0 and "1 replacement(s)" in o
    return {"args": ["replace", str(f), "TARGET_TOKEN", "REPLACED_TOKEN", "--count=1", "--dry-run", "--no-backup"],
            "warm": [f], "check": chk}


def cat_write_cli(d):
    payload = d / "payload200.txt"
    payload.write_text(write_file_text(3), encoding="utf-8", newline="\n")
    target = d / "written.txt"
    if target.exists():
        target.unlink()
    def chk(rc, o, e):
        return rc == 0 and target.read_text(encoding="utf-8") == write_file_text(3)
    return {"args": ["write", str(target), "--from", str(payload), "--no-backup", "--no-fsync"],
            "warm": [payload], "check": chk}


COLD_CATS = [
    ("spawn_help", "spawn --help", 9, cat_spawn),
    ("check_small", "cold check small", 9, cat_check),
    ("read_head100_big", "cold read --head=100 big(200k)", 5, cat_read_head),
    ("read_mid_big", "cold read --lines=100000-100050 big", 5, cat_read_mid),
    ("replace_cold_nobackup", "cold replace --no-backup (S2)", 9, cat_replace_nobackup),
    ("replace_cold_default", "cold replace default backup+diff --count=2", 9, cat_replace_default),
    ("batch24_seq_diff", "batch24 seq diff-on (S3)", 5, cat_batch24_diff),
    ("batch24_seq_nodiff", "batch24 seq diff-off (S5)", 5, cat_batch24_nodiff),
    ("batch24_parallel", "batch24 parallel (S4)", 5, cat_batch24_par),
    ("batch50_write", "batch50 write nobackup nofsync", 5, cat_batch50_write),
    ("batch50_edit", "batch50 edit nobackup nofsync any", 5, cat_batch50_edit),
    ("batch50_regex", "batch50 regex nobackup nofsync any", 5, cat_batch50_regex),
    ("grep_literal_corpus", "cold grep literal corpus20x2000 (S9)", 5, cat_grep_literal_corpus),
    ("grep_regex_tree600", "cold grep regex needle_[0-9]+ tree600", 5, cat_grep_regex_tree),
    ("grep_regex_bigfile", "cold grep regex bigfile 200k lines", 5, cat_grep_regex_big),
    ("grep_literal_bigfile", "cold grep literal bigfile 200k lines", 5, cat_grep_literal_big),
    ("glob_tree600", "cold glob tree600 **/*.txt", 5, cat_glob_tree),
    ("edit_large_diff", "cold replace in 12MB file diff-on", 3, cat_edit_large),
    ("edit_large_dryrun", "cold replace dry-run (no diff out) 12MB", 3, cat_edit_large_dry),
    ("write_cli", "cold write --from 200lines", 9, cat_write_cli),
]
# ------------------------------------------------------------------ serve runs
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

    def send(self, req, timeout=60):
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


def serve_sessions(cat, label, sessions, fn):
    """fn(name, d, srv, s_idx) -> (total_ms, ok). Median of session totals."""
    totals = {n: [] for n in NAMES}
    for name in NAMES:
        d = wdir(name)
        for s in range(sessions):
            srv = None
            try:
                srv = Serve(CONTENDERS[name])
                w = srv.send({"id": 0, "op": "ping"})
                if not (w.get("ok") is True and w.get("out") == "pong"):
                    note_err(cat, name, f"session{s} warmup {w!r}")
                total, ok = fn(name, d, srv, s)
                totals[name].append(round(total, 3))
                if not ok:
                    note_err(cat, name, f"session{s} not ok")
            except Exception as e:
                note_err(cat, name, f"session{s} {e!r}")
                totals[name].append(None)
            finally:
                if srv is not None:
                    srv.close()
    m = {n: med(totals[n]) for n in NAMES}
    return {"name": label, "sessions_ms": totals, "median_ms": m, "winner": winner_of(m)}


def cat_serve_hash_read(spec_name):
    # custom: hash24 primary + read24 supplementary, 3 sessions (race S7 shape)
    def fn(name, d, srv, s):
        import hashlib
        files = gen_h24(d)
        warm(files)
        expected = [hashlib.sha256(p.read_bytes()).hexdigest() for p in files]
        t0 = time.perf_counter()
        okc = 0
        for i, p in enumerate(files):
            r = srv.send({"id": 100 + i, "op": "hash", "path": str(p)})
            if r.get("ok") is True and expected[i] in str(r.get("out", "")):
                okc += 1
        ht = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        rok = 0
        for i, p in enumerate(files):
            r = srv.send({"id": 200 + i, "op": "read", "path": str(p)})
            if r.get("ok") is True and f"race hash fixture {i}" in str(r.get("out", "")):
                rok += 1
        rt = (time.perf_counter() - t0) * 1000.0
        fn.last = (round(ht, 3), round(rt, 3))
        return ht, (okc == 24 and rok == 24)
    # wrap to also collect read totals per session
    allres = {n: [] for n in NAMES}
    orig_fn = fn
    def wrapped(name, d, srv, s):
        total, ok = orig_fn(name, d, srv, s)
        allres[name].append({"hash_ms": fn.last[0], "read_ms": fn.last[1]})
        return total, ok
    res = serve_sessions("serve_hash24", "serve hash24 (+read24 supp)", 3, wrapped)
    res["read_median_ms"] = {n: med([x["read_ms"] for x in allres[n]]) for n in NAMES}
    res["sessions"] = allres
    return res


def _serve_replace24(sync_field):
    def fn(name, d, srv, s):
        files = gen_w24(d)
        warm(files)
        t0 = time.perf_counter()
        okc = 0
        for i, p in enumerate(files):
            req = {"id": i + 1, "op": "replace", "path": str(p), "old": "hello",
                   "new": "HELLO", "count": "2", "backup": False}
            if sync_field is not None:
                req["sync"] = sync_field
            r = srv.send(req)
            if r.get("ok") is True:
                okc += 1
        total = (time.perf_counter() - t0) * 1000.0
        files_ok = all(p.read_bytes() == b"HELLO world HELLO\n" for p in files)
        return total, (okc == 24 and files_ok)
    return fn


def _serve_rep_cat(cat, label, reps, rep_fn):
    """One session per wrapper; rep_fn(srv, d, rep_idx) -> (ms, ok). Median of reps."""
    runs = {n: [] for n in NAMES}
    for name in NAMES:
        d = wdir(name)
        srv = Serve(CONTENDERS[name])
        try:
            srv.send({"id": 0, "op": "ping"})
            for i in range(reps):
                ms, ok = rep_fn(srv, d, i)
                runs[name].append(round(ms, 3))
                if not ok:
                    note_err(cat, name, f"rep{i} not ok")
        except Exception as e:
            note_err(cat, name, f"{e!r}")
        finally:
            srv.close()
    m = {n: med(runs[n]) for n in NAMES}
    return {"name": label, "runs_ms": runs, "median_ms": m, "winner": winner_of(m)}


def rep_serve_read_mid(srv, d, i):
    f = gen_big(d)
    warm([f])
    start = 20000 + i * 40000
    t0 = time.perf_counter()
    r = srv.send({"id": 500 + i, "op": "read", "path": str(f), "lines": f"{start}-{start + 49}"})
    ms = (time.perf_counter() - t0) * 1000.0
    out = str(r.get("out", ""))
    ok = r.get("ok") is True and out.startswith(f"line_{start:06d}")
    return ms, ok


def rep_serve_grep(srv, d, i):
    files = gen_corpus(d)
    warm(files)
    t0 = time.perf_counter()
    r = srv.send({"id": 600 + i, "op": "grep", "pattern": "NEEDLE_race_xyz",
                  "files": [str(files[0].parent)], "max": 100000})
    ms = (time.perf_counter() - t0) * 1000.0
    ok = r.get("ok") is True and str(r.get("out", "")).count("NEEDLE_race_xyz") == 20
    return ms, ok


def rep_serve_glob(srv, d, i):
    sub, _f = gen_tree(d)
    t0 = time.perf_counter()
    r = srv.send({"id": 700 + i, "op": "glob", "patterns": ["**/*.txt"], "root": str(sub)})
    ms = (time.perf_counter() - t0) * 1000.0
    ok = r.get("ok") is True and sum(1 for ln in str(r.get("out", "")).splitlines() if ln.strip()) == 200
    return ms, ok


def rep_serve_regex(srv, d, i):
    src = gen_items(d)
    dst = d / "items_work.txt"
    shutil.copyfile(src, dst)
    warm([dst])
    t0 = time.perf_counter()
    r = srv.send({"id": 800 + i, "op": "regex", "path": str(dst), "pattern": r"item_([0-9]+)",
                  "new": r"ITEM_\1", "count": "any", "backup": False, "sync": False})
    ms = (time.perf_counter() - t0) * 1000.0
    ok = r.get("ok") is True and b"ITEM_" in dst.read_bytes()
    return ms, ok


def cat_serve_ping():
    p50s, meds, all_lat = {}, {}, {}
    for name in NAMES:
        srv = Serve(CONTENDERS[name])
        try:
            for i in range(5):
                srv.send({"id": 9000 + i, "op": "ping"})
            lat = []
            for i in range(200):
                t0 = time.perf_counter()
                r = srv.send({"id": 10000 + i, "op": "ping"})
                lat.append((time.perf_counter() - t0) * 1000.0)
                if not (r.get("ok") is True and r.get("out") == "pong"):
                    note_err("serve_ping_p50", name, f"ping[{i}] {r!r}")
                    break
            all_lat[name] = [round(x, 3) for x in lat]
            if lat:
                srt = sorted(lat)
                p50s[name] = round(srt[len(srt) // 2], 3)
                meds[name] = round(statistics.median(lat), 3)
        except Exception as e:
            note_err("serve_ping_p50", name, f"{e!r}")
        finally:
            srv.close()
    return {"name": "serve ping p50 (200)", "p50_ms": p50s, "median_ms": meds,
            "latencies_ms": all_lat, "winner": winner_of(p50s)}


def cat_serve_run7():
    def fn(name, d, srv, s):
        t0 = time.perf_counter()
        okc = 0
        for i in range(7):
            r = srv.send({"id": i + 1, "op": "run", "argv": [sys.executable, "-c", "print('runop-ok-race')"], "timeout": 15})
            if r.get("ok") is True and "runop-ok-race" in str(r.get("out", "")):
                okc += 1
        return (time.perf_counter() - t0) * 1000.0, okc == 7
    return serve_sessions("serve_run7", "serve run-op x7 total", 3, fn)


def serve_cats(only):
    out = {}
    def want(k):
        return only is None or k in only
    if want("serve_hash24_read24"):
        out["serve_hash24_read24"] = cat_serve_hash_read("x")
    if want("serve_replace24_syncdefault"):
        out["serve_replace24_syncdefault"] = serve_sessions(
            "serve_replace24_syncdefault", "serve replace24 sync-default backup:false", 3, _serve_replace24(None))
    if want("serve_replace24_nosync"):
        out["serve_replace24_nosync"] = serve_sessions(
            "serve_replace24_nosync", "serve replace24 sync:false backup:false", 3, _serve_replace24(False))
    if want("serve_read_mid_big"):
        out["serve_read_mid_big"] = _serve_rep_cat("serve_read_mid_big", "serve read mid-window big (miss)", 5, rep_serve_read_mid)
    if want("serve_grep_corpus"):
        out["serve_grep_corpus"] = _serve_rep_cat("serve_grep_corpus", "serve grep corpus dir", 5, rep_serve_grep)
    if want("serve_glob_tree"):
        out["serve_glob_tree"] = _serve_rep_cat("serve_glob_tree", "serve glob tree600", 5, rep_serve_glob)
    if want("serve_regex_items"):
        out["serve_regex_items"] = _serve_rep_cat("serve_regex_items", "serve regex items2000 nosync", 5, rep_serve_regex)
    if want("serve_run7"):
        out["serve_run7"] = cat_serve_run7()
    if want("serve_ping_p50"):
        out["serve_ping_p50"] = cat_serve_ping()
    return out


SERVE_ORDER = ["serve_hash24_read24", "serve_replace24_syncdefault", "serve_replace24_nosync",
               "serve_read_mid_big", "serve_grep_corpus", "serve_glob_tree",
               "serve_regex_items", "serve_run7", "serve_ping_p50"]


def fmt_row(key, c):
    m = c.get("median_ms") or c.get("p50_ms") or {}
    if isinstance(m, dict) and "python" in m:
        parts = " ".join(f"{n}={m.get(n)}" for n in NAMES)
    else:
        parts = str(m)
    return f"{key} {c['name']} | {parts} | winner={c.get('winner')}"


def main(argv):
    label = argv[0] if argv else "run"
    only = None
    if len(argv) > 1 and argv[1].startswith("--only="):
        only = set(argv[1][len("--only="):].split(","))
    WORKROOT.mkdir(parents=True, exist_ok=True)
    cats = {}
    for key, label_fn, rounds, setup in COLD_CATS:
        if only is not None and key not in only:
            continue
        cats[key] = run_cold(key, label_fn, rounds, setup)
        print(fmt_row(key, cats[key]), flush=True)
    sc = serve_cats(only)
    for key in SERVE_ORDER:
        if key in sc:
            cats[key] = sc[key]
            print(fmt_row(key, cats[key]), flush=True)
    out = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "label": label,
        "method": {
            "timing": "subprocess spawn-to-exit wall (cold) / client send-recv wall (serve); sequential blocks per category",
            "fixtures": "identical bytes per contender; harness warm-reads fixture bytes before every timed run to exclude first-touch OS filter scan cost (identical for all contenders)",
            "medians": "per-category rounds as coded; serve sessions x3 median or per-rep median in one session",
            "cmds": {k: " ".join(v) for k, v in CONTENDERS.items()},
        },
        "categories": cats,
        "errors": ERRORS,
    }
    dest = BASE / "results" / "hailmary" / f"{label}.json"
    dest.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"WROTE {dest} errors={len(ERRORS)}", flush=True)
    return 1 if ERRORS else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))


