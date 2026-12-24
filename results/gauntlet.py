#!/usr/bin/env python3
"""Deterministic gauntlet + timing runner for the edit-gauntlet contenders.

Contenders (SPEC at SPEC.md):
  python: python python\\edit.py
  go:     go\\editgo.exe
  rust:   rust\\target\\x86_64-pc-windows-gnu\\release\\editrs.exe
  blood:  blood\\editblood.exe

Accuracy A1-A9 per contender, then timings T1-T5 (fixtures regenerated
before every timed run; contender order rotated per round).
Output: results\\gauntlet.json plus per-check lines on stdout.
Fixtures live under results\\work-<name> per contender.
"""
import hashlib
import json
import queue
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE = Path(r".")
RESULTS = BASE / "results"

CONTENDERS = {
    "python": [sys.executable, str(BASE / "python" / "edit.py")],
    "go": [str(BASE / "go" / "editgo.exe")],
    "rust": [str(BASE / "rust" / "target" / "x86_64-pc-windows-gnu" / "release" / "editrs.exe")],
    "blood": [str(BASE / "blood" / "editblood.exe")],
}
# Path whose existence gates a contender (script for python, exe otherwise).
GATE_PATH = {
    "python": BASE / "python" / "edit.py",
    "go": BASE / "go" / "editgo.exe",
    "rust": BASE / "rust" / "target" / "x86_64-pc-windows-gnu" / "release" / "editrs.exe",
    "blood": BASE / "blood" / "editblood.exe",
}

ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
BOM = b"\xef\xbb\xbf"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(p: Path) -> str:
    return sha256_hex(p.read_bytes())


def clip(s: str, n: int = 300) -> str:
    s = (s or "").replace("\r", "\\r").replace("\n", "\\n")
    return s if len(s) <= n else s[:n] + "...(truncated)"


def run_cli(cmd, args, input_text=None, timeout=60):
    """Run contender CLI; return (rc, stdout, stderr, elapsed_ms)."""
    t0 = time.perf_counter()
    r = subprocess.run(
        list(cmd) + list(args),
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return r.returncode, r.stdout or "", r.stderr or "", (time.perf_counter() - t0) * 1000.0


def serve_requests(cmd, reqs, timeout=60):
    """One serve session via piped stdin; return (rc, parsed_list, raw_out, err, ms)."""
    inp = "".join(json.dumps(r) + "\n" for r in reqs)
    rc, out, err, ms = run_cli(cmd, ["serve"], input_text=inp, timeout=timeout)
    parsed = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed.append(json.loads(line))
        except json.JSONDecodeError:
            parsed.append({"_raw": line})
    return rc, parsed, out, err, ms


def batch_payload(mode, dry_run, ops):
    return json.dumps({"mode": mode, "dry_run": dry_run, "ops": ops})


# ---------------------------------------------------------------- accuracy

def a1_count_fail_untouched(cmd, w: Path):
    f = w / "a1.txt"
    f.write_bytes(b"hello world hello")
    before = sha256_file(f)
    rc, out, err, _ = run_cli(cmd, ["replace", str(f), "hello", "HELLO", "--count=1"])
    after = sha256_file(f)
    ok = rc != 0 and after == before and f.read_bytes() == b"hello world hello"
    return ok, f"rc={rc} sha_before={before} sha_after={after} unchanged={after == before} err={clip(err)}"


def a2_hash_guard(cmd, w: Path):
    f = w / "a2.txt"
    f.write_bytes(b"hello world\n")
    sha = sha256_file(f)
    wrong = "deadbeefdeadbeef" if not sha.startswith("deadbeef") else "0000000000000000"
    rc1, out1, err1, _ = run_cli(cmd, ["replace", str(f), "hello", "HELLO", f"--hash={wrong}"])
    unchanged_after_wrong = sha256_file(f) == sha
    rc2, out2, err2, _ = run_cli(cmd, ["replace", str(f), "hello", "HELLO", f"--hash={sha[:8]}"])
    content = f.read_bytes()
    ok = rc1 != 0 and unchanged_after_wrong and rc2 == 0 and content == b"HELLO world\n"
    return ok, (
        f"sha={sha} wrong_prefix={wrong} wrong_rc={rc1} unchanged_after_wrong={unchanged_after_wrong} "
        f"right_prefix={sha[:8]} right_rc={rc2} content_after={content!r} err1={clip(err1)} out1={clip(out1)}"
    )


def a3_invalid_json_set_untouched(cmd, w: Path):
    f = w / "a3.json"
    f.write_bytes(b"{bad json")
    before = sha256_file(f)
    rc, out, err, _ = run_cli(cmd, ["set", str(f), "a.c", "hello"])
    after = sha256_file(f)
    ok = rc != 0 and after == before and f.read_bytes() == b"{bad json"
    return ok, f"rc={rc} sha_before={before} sha_after={after} unchanged={after == before} err={clip(err)}"


def a4_bom_input_no_bom_output(cmd, w: Path):
    f = w / "a4.txt"
    f.write_bytes(BOM + b"hello world hello")
    rc, out, err, _ = run_cli(cmd, ["replace", str(f), "hello", "HELLO", "--count=2"])
    data = f.read_bytes()
    no_bom = not data.startswith(BOM)
    text = data.decode("utf-8", errors="replace")
    ok = rc == 0 and no_bom and text == "HELLO world HELLO"
    return ok, f"rc={rc} first3={data[:3]!r} no_bom={no_bom} text={text!r} out={clip(out)} err={clip(err)}"


def a5_crlf_preserved(cmd, w: Path):
    f = w / "a5.txt"
    f.write_bytes(b"hello one\r\nhello two\r\n")
    rc, out, err, _ = run_cli(cmd, ["replace", str(f), "hello", "HELLO", "--count=2"])
    data = f.read_bytes()
    ok = rc == 0 and data == b"HELLO one\r\nHELLO two\r\n"
    return ok, f"rc={rc} bytes_after={data!r} out={clip(out)} err={clip(err)}"


def a6_batch_validate_first(cmd, w: Path):
    fa = w / "a6A.txt"
    fb = w / "a6B.txt"
    fa.write_bytes(b"alpha one\n")
    fb.write_bytes(b"beta two\n")
    sha_a, sha_b = sha256_file(fa), sha256_file(fb)
    payload = batch_payload("sequential", False, [
        {"op": "replace", "path": str(fa), "old": "alpha", "new": "ALPHA", "count": "1"},
        {"op": "replace", "path": str(fb), "old": "beta", "new": "BETA", "count": "5"},
    ])
    rc, out, err, _ = run_cli(cmd, ["batch", "--ops", "-"], input_text=payload)
    after_a, after_b = sha256_file(fa), sha256_file(fb)
    combined = out + "\n" + err
    names_op1 = re.search(r"op\s*1\b|index\s*1\b", combined, re.IGNORECASE) is not None
    ok = rc != 0 and after_a == sha_a and after_b == sha_b and names_op1
    return ok, (
        f"rc={rc} names_op_index_1={names_op1} A_sha_before={sha_a} A_sha_after={after_a} "
        f"B_sha_before={sha_b} B_sha_after={after_b} out={clip(out)} err={clip(err)}"
    )


def a7_batch_dry_run_diff(cmd, w: Path):
    f = w / "a7.txt"
    f.write_bytes(b"oldcontent line\nkeep\n")
    before = sha256_file(f)
    payload = batch_payload("sequential", True, [
        {"op": "replace", "path": str(f), "old": "oldcontent", "new": "newcontent", "count": "1"},
    ])
    rc, out, err, _ = run_cli(cmd, ["batch", "--ops", "-"], input_text=payload)
    after = sha256_file(f)
    has_diff = ("---" in out) and ("+++" in out) and ("-oldcontent" in out) and ("+newcontent" in out)
    ok = rc == 0 and has_diff and after == before and f.read_bytes() == b"oldcontent line\nkeep\n"
    return ok, f"rc={rc} has_---_+++_-old_+new={has_diff} unchanged={after == before} out={clip(out)} err={clip(err)}"


def a8_serve(cmd, w: Path):
    subs = {}
    # ping
    rc, parsed, raw, err, _ = serve_requests(cmd, [{"id": 1, "op": "ping"}])
    ping_ok = len(parsed) == 1 and parsed[0].get("id") == 1 and parsed[0].get("ok") is True and parsed[0].get("out") == "pong"
    subs["ping"] = {"pass": bool(ping_ok), "detail": f"rc={rc} parsed={clip(json.dumps(parsed))} err={clip(err)}"}
    # bad op
    rc, parsed, raw, err, _ = serve_requests(cmd, [{"id": 9, "op": "bogus"}])
    bad_ok = (
        len(parsed) == 1 and parsed[0].get("id") == 9 and parsed[0].get("ok") is False
        and isinstance(parsed[0].get("error"), str) and len(parsed[0].get("error") or "") > 0
    )
    subs["bad_op"] = {"pass": bool(bad_ok), "detail": f"rc={rc} parsed={clip(json.dumps(parsed))} err={clip(err)}"}
    # async order [2,1]: id1 = slow run (sleep+print, timeout 15), id2 = fast ping
    slow = "import time; time.sleep(1.2); print('ASYNC_SLOW')"
    rc, parsed, raw, err, _ = serve_requests(cmd, [
        {"id": 1, "op": "run", "argv": [sys.executable, "-c", slow], "timeout": 15, "async": True},
        {"id": 2, "op": "ping", "async": True},
    ], timeout=30)
    order = [p.get("id") for p in parsed]
    by_id = {p.get("id"): p for p in parsed}
    async_ok = (
        order == [2, 1]
        and by_id.get(2, {}).get("ok") is True and by_id.get(2, {}).get("out") == "pong"
        and by_id.get(1, {}).get("ok") is True and "ASYNC_SLOW" in str(by_id.get(1, {}).get("out", ""))
    )
    subs["async_order_2_1"] = {"pass": bool(async_ok), "detail": f"rc={rc} arrival_order={order} parsed={clip(json.dumps(parsed))} err={clip(err)}"}
    # run isolation: run with no input must see empty stdin and not eat the next request
    readlen = "import sys; print(len(sys.stdin.read()))"
    rc, parsed, raw, err, _ = serve_requests(cmd, [
        {"id": 5, "op": "run", "argv": [sys.executable, "-c", readlen], "timeout": 15},
        {"id": 6, "op": "ping"},
    ], timeout=30)
    by_id = {p.get("id"): p for p in parsed}
    iso_ok = (
        by_id.get(5, {}).get("ok") is True and str(by_id.get(5, {}).get("out", "")).strip() == "0"
        and by_id.get(6, {}).get("ok") is True and by_id.get(6, {}).get("out") == "pong"
    )
    subs["run_isolation"] = {"pass": bool(iso_ok), "detail": f"rc={rc} parsed={clip(json.dumps(parsed))} err={clip(err)}"}
    ok = all(s["pass"] for s in subs.values())
    detail = "; ".join(f"{k}:{'PASS' if v['pass'] else 'FAIL'} {v['detail']}" for k, v in subs.items())
    return ok, detail


def a9_hash_grep_read(cmd, w: Path):
    parts = []
    all_ok = True
    # hash('abc') known sha
    f = w / "a9abc.txt"
    f.write_bytes(b"abc")
    rc, out, err, _ = run_cli(cmd, ["hash", str(f)])
    hash_ok = rc == 0 and ABC_SHA256 in out
    all_ok = all_ok and hash_ok
    parts.append(f"hash_abc:{'PASS' if hash_ok else 'FAIL'} rc={rc} out={clip(out)} err={clip(err)}")
    # grep -i
    g = w / "a9grep.txt"
    g.write_text("Alpha line\nbeta\nALPHA again\n", encoding="utf-8", newline="\n")
    rc, out, err, _ = run_cli(cmd, ["grep", "alpha", str(g), "-i"])
    grep_ok = rc == 0 and "Alpha line" in out and "ALPHA again" in out and ":2:" not in out and "beta" not in out
    all_ok = all_ok and grep_ok
    parts.append(f"grep_-i:{'PASS' if grep_ok else 'FAIL'} rc={rc} out={clip(out)} err={clip(err)}")
    # read --lines spot check
    lf = w / "a9lines.txt"
    lf.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8", newline="\n")
    rc, out, err, _ = run_cli(cmd, ["read", str(lf), "--lines=2-3"])
    read_ok = rc == 0 and "line2" in out and "line3" in out and "line1" not in out and "line4" not in out
    all_ok = all_ok and read_ok
    parts.append(f"read_--lines=2-3:{'PASS' if read_ok else 'FAIL'} rc={rc} out={clip(out)} err={clip(err)}")
    return bool(all_ok), "; ".join(parts)


ACCURACY = [
    ("A1", a1_count_fail_untouched),
    ("A2", a2_hash_guard),
    ("A3", a3_invalid_json_set_untouched),
    ("A4", a4_bom_input_no_bom_output),
    ("A5", a5_crlf_preserved),
    ("A6", a6_batch_validate_first),
    ("A7", a7_batch_dry_run_diff),
    ("A8", a8_serve),
    ("A9", a9_hash_grep_read),
]


# ----------------------------------------------------------------- timings

def rotated_order(round_idx: int):
    names = list(CONTENDERS.keys())
    k = round_idx % len(names)
    return names[k:] + names[:k]


def regen_t2_file(f: Path):
    f.write_text("".join(f"tok{i:02d}\n" for i in range(24)), encoding="utf-8", newline="\n")


def regen_24_files(d: Path):
    d.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = d / f"f{i:02d}.txt"
        p.write_bytes(b"hello world\n")
        files.append(p)
    return files


def t5_daemon(cmd, w: Path):
    """Spawn serve once, warm up, then 24 sync replaces + 24 hashes, timed."""
    d = w / "t5"
    d.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(24):
        p = d / f"w{i:02d}.txt"
        p.write_bytes(b"hello world hello\n")
        files.append(p)
    expected_sha = sha256_hex(b"HELLO world HELLO\n")
    proc = subprocess.Popen(
        list(cmd) + ["serve"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    q: "queue.Queue" = queue.Queue()

    def reader():
        try:
            for line in proc.stdout:
                q.put(line)
        except Exception:
            pass
        q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    ops_ok = 0
    detail_parts = []
    total_ms = None
    try:
        # warmup ping (untimed)
        proc.stdin.write(json.dumps({"id": 0, "op": "ping"}) + "\n")
        proc.stdin.flush()
        warm_line = q.get(timeout=30)
        warm = json.loads(warm_line) if warm_line else {}
        detail_parts.append(f"warmup id={warm.get('id')} ok={warm.get('ok')} out={warm.get('out')!r}")
        t0 = time.perf_counter()
        for i, p in enumerate(files):
            req = {"id": i + 1, "op": "replace", "path": str(p), "old": "hello", "new": "HELLO", "count": "2"}
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            line = q.get(timeout=30)
            resp = json.loads(line) if line else {}
            if resp.get("id") == i + 1 and resp.get("ok") is True:
                ops_ok += 1
            else:
                detail_parts.append(f"replace[{i}] resp={clip(line or '')}")
        for i, p in enumerate(files):
            req = {"id": 101 + i, "op": "hash", "path": str(p)}
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            line = q.get(timeout=30)
            resp = json.loads(line) if line else {}
            if resp.get("id") == 101 + i and resp.get("ok") is True and expected_sha in str(resp.get("out", "")):
                ops_ok += 1
            else:
                detail_parts.append(f"hash[{i}] resp={clip(line or '')}")
        total_ms = (time.perf_counter() - t0) * 1000.0
    except Exception as exc:  # noqa: BLE001 - recorded as timing failure detail
        detail_parts.append(f"exception: {exc!r}")
        total_ms = (time.perf_counter() - t0) * 1000.0 if "t0" in dir() else None
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
    files_ok = all(p.read_bytes() == b"HELLO world HELLO\n" for p in files)
    return total_ms, ops_ok, files_ok, "; ".join(detail_parts)


def run_timings(present):
    """present: set of contender names with a present binary/script."""
    timings = {name: {} for name in CONTENDERS}
    notes = {name: [] for name in CONTENDERS}

    # T1: cold single replace x12 (12 rounds, order rotated per round)
    t1_runs = {n: [] for n in CONTENDERS}
    for rnd in range(12):
        for name in rotated_order(rnd):
            if name not in present:
                continue
            w = RESULTS / f"work-{name}"
            f = w / "t1.txt"
            f.write_bytes(b"hello world hello\n")
            rc, out, err, ms = run_cli(CONTENDERS[name], ["replace", str(f), "hello", "HELLO", "--count=2"])
            t1_runs[name].append(round(ms, 3))
            if rc != 0:
                notes[name].append(f"T1 round{rnd} rc={rc} err={clip(err)}")
    for name in CONTENDERS:
        runs = t1_runs[name]
        timings[name]["T1_runs_ms"] = runs
        timings[name]["T1_avg_ms"] = round(sum(runs) / len(runs), 3) if runs else None

    # T2: cold batch-stdin 24 replaces / 1 file, median of 3
    t2_runs = {n: [] for n in CONTENDERS}
    for rnd in range(3):
        for name in rotated_order(rnd):
            if name not in present:
                continue
            w = RESULTS / f"work-{name}"
            f = w / "t2.txt"
            regen_t2_file(f)
            ops = [{"op": "replace", "path": str(f), "old": f"tok{i:02d}", "new": f"TOK{i:02d}", "count": "1"} for i in range(24)]
            rc, out, err, ms = run_cli(CONTENDERS[name], ["batch", "--ops", "-"], input_text=batch_payload("sequential", False, ops))
            t2_runs[name].append(round(ms, 3))
            text = f.read_text(encoding="utf-8", errors="replace")
            if rc != 0 or "TOK23" not in text or "tok23" in text:
                notes[name].append(f"T2 round{rnd} rc={rc} verify_TOK23={'TOK23' in text} err={clip(err)}")
    for name in CONTENDERS:
        runs = t2_runs[name]
        timings[name]["T2_runs_ms"] = runs
        timings[name]["T2_median_ms"] = round(statistics.median(runs), 3) if runs else None

    # T3 (parallel) and T4 (sequential): batch over 24 files, median of 3 each
    for tkey, mode in (("T3", "parallel"), ("T4", "sequential")):
        runs_by_name = {n: [] for n in CONTENDERS}
        for rnd in range(3):
            for name in rotated_order(rnd):
                if name not in present:
                    continue
                w = RESULTS / f"work-{name}"
                files = regen_24_files(w / tkey.lower())
                ops = [{"op": "replace", "path": str(p), "old": "hello", "new": "HELLO", "count": "1"} for p in files]
                rc, out, err, ms = run_cli(CONTENDERS[name], ["batch", "--ops", "-"], input_text=batch_payload(mode, False, ops))
                runs_by_name[name].append(round(ms, 3))
                all_ok = all(p.read_bytes() == b"HELLO world\n" for p in files)
                if rc != 0 or not all_ok:
                    notes[name].append(f"{tkey} round{rnd} rc={rc} all_files_HELLO={all_ok} err={clip(err)}")
        for name in CONTENDERS:
            runs = runs_by_name[name]
            timings[name][f"{tkey}_runs_ms"] = runs
            timings[name][f"{tkey}_median_ms"] = round(statistics.median(runs), 3) if runs else None

    # T5: daemon warm (spawn serve per contender)
    for name in CONTENDERS:
        if name not in present:
            timings[name]["T5_total_ms"] = None
            timings[name]["T5_ms_per_op"] = None
            timings[name]["T5_ops"] = 48
            timings[name]["T5_ops_ok"] = 0
            continue
        w = RESULTS / f"work-{name}"
        total_ms, ops_ok, files_ok, detail = t5_daemon(CONTENDERS[name], w)
        timings[name]["T5_total_ms"] = round(total_ms, 3) if total_ms is not None else None
        timings[name]["T5_ms_per_op"] = round(total_ms / 48.0, 3) if total_ms is not None else None
        timings[name]["T5_ops"] = 48
        timings[name]["T5_ops_ok"] = ops_ok
        timings[name]["T5_files_ok"] = files_ok
        if detail:
            notes[name].append(f"T5 {detail}")
    return timings, notes


# -------------------------------------------------------------------- main

def main():
    RESULTS.mkdir(parents=True, exist_ok=True)
    present = set()
    contender_info = {}
    for name, cmd in CONTENDERS.items():
        gate = GATE_PATH[name]
        exists = gate.is_file()
        if exists:
            present.add(name)
        contender_info[name] = {"cmd": cmd, "gate_path": str(gate), "exists": exists}
        print(f"{name} binary_exists={exists} path={gate}", flush=True)

    accuracy = {}
    for name, cmd in CONTENDERS.items():
        w = RESULTS / f"work-{name}"
        if w.exists():
            shutil.rmtree(w)
        w.mkdir(parents=True)
        acc = {}
        if name not in present:
            for aid, _ in ACCURACY:
                acc[aid] = {"pass": False, "detail": f"missing binary/script: {GATE_PATH[name]} (not present; no numbers invented)"}
                print(f"{name} {aid} FAIL missing binary/script: {GATE_PATH[name]}", flush=True)
        else:
            for aid, fn in ACCURACY:
                try:
                    ok, detail = fn(cmd, w)
                except Exception as exc:  # noqa: BLE001 - harness must finish every contender
                    ok, detail = False, f"exception: {exc!r}"
                acc[aid] = {"pass": bool(ok), "detail": detail}
                print(f"{name} {aid} {'PASS' if ok else 'FAIL'} {detail}", flush=True)
        accuracy[name] = acc

    print("--- timings ---", flush=True)
    timings, timing_notes = run_timings(present)
    for name in CONTENDERS:
        t = timings[name]
        print(
            f"{name} T1 avg_ms={t.get('T1_avg_ms')} runs_ms={t.get('T1_runs_ms')} "
            f"T2 median_ms={t.get('T2_median_ms')} runs_ms={t.get('T2_runs_ms')} "
            f"T3(parallel) median_ms={t.get('T3_median_ms')} runs_ms={t.get('T3_runs_ms')} "
            f"T4(sequential) median_ms={t.get('T4_median_ms')} runs_ms={t.get('T4_runs_ms')} "
            f"T5 total_ms={t.get('T5_total_ms')} ms_per_op={t.get('T5_ms_per_op')} ops_ok={t.get('T5_ops_ok')}/{t.get('T5_ops')}",
            flush=True,
        )
        for note in timing_notes.get(name, []):
            print(f"{name} timing-note {note}", flush=True)

    out = {
        "contenders": contender_info,
        "accuracy": accuracy,
        "timings": timings,
        "timing_notes": timing_notes,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "harness": str(RESULTS / "gauntlet.py"),
        "notes": "T1 cold single replace x12 avg; T2 cold batch-stdin 24 replaces/1 file median of 3; "
                 "T3 batch parallel 24 files median of 3; T4 batch sequential 24 files median of 3; "
                 "T5 daemon warm 24 sync replaces + 24 hash (48 ops), spawn serve per contender, warmup ping untimed. "
                 "Fixtures regenerated before each timed run; contender order rotated per round.",
    }
    out_path = RESULTS / "gauntlet.json"
    out_path.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {out_path}", flush=True)
    return out


if __name__ == "__main__":
    main()
