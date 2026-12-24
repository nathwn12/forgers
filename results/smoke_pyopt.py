#!/usr/bin/env python3
"""Smoke for optimized py contender: fast path + argparse fallback + diff:false."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

BASE = Path(r".")
EDIT = str(BASE / "py" / "edit.py")
W = BASE / "results" / "work-smoke"
W.mkdir(parents=True, exist_ok=True)
fails = []


def run(args, inp=None):
    r = subprocess.run([sys.executable, EDIT] + args, input=inp, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=30)
    return r.returncode, r.stdout or "", r.stderr or ""


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'} {name} {detail}", flush=True)
    if not cond:
        fails.append(name)


f = W / "a.txt"; f.write_bytes(b"hello world hello\n")
rc, out, err = run(["replace", str(f), "hello", "HELLO", "--count=2"])
check("replace_fast", rc == 0 and f.read_bytes() == b"HELLO world HELLO\n" and (W / "a.txt.pre-edit.bak").exists(), f"rc={rc} out={out!r} err={err!r}")
bak_before = (W / "a.txt.pre-edit.bak").read_bytes()
rc, out, err = run(["replace", str(f), "HELLO", "bye", "--count", "2", "--no-backup"])
check("replace_space_count_nobackup", rc == 0 and f.read_bytes() == b"bye world bye\n" and (W / "a.txt.pre-edit.bak").read_bytes() == bak_before, f"rc={rc} out={out!r} err={err!r}")
rc, out, err = run(["replace", str(f), "bye", "X", "--count=5"])
check("replace_count_fail_unchanged", rc != 0 and f.read_bytes() == b"bye world bye\n", f"rc={rc} err={err!r}")
sha = hashlib.sha256(f.read_bytes()).hexdigest()
rc, out, err = run(["replace", str(f), "bye", "BYE", "--count=2", f"--hash={sha[:8]}", "--dry-run"])
check("replace_hash_dryrun", rc == 0 and f.read_bytes() == b"bye world bye\n" and "dry-run" in out, f"rc={rc} out={out!r} err={err!r}")
rc, out, err = run(["replace", str(f), "bye", "BYE", "--cou=2"])
check("replace_abbrev_fallback", rc == 0 and f.read_bytes() == b"BYE world BYE\n", f"rc={rc} out={out!r} err={err!r}")

j = W / "c.json"; j.write_bytes(b'{"a": {"b": 1}}\n')
rc, out, err = run(["set", str(j), "a.c", "42"])
check("set_fast_int", rc == 0 and json.loads(j.read_text()) == {"a": {"b": 1, "c": 42}}, f"rc={rc} out={out!r} err={err!r} file={j.read_text()!r}")
rc, out, err = run(["set", str(j), "a.c", "hello", "--type=str"])
check("set_type_str", rc == 0 and json.loads(j.read_text())["a"]["c"] == "hello", f"rc={rc} err={err!r}")
rc, out, err = run(["set", str(j), "a.c", "x", "--type=bogus"])
check("set_bad_type_fallback_rc2", rc == 2, f"rc={rc} err={err[:120]!r}")

h = W / "abc.txt"; h.write_bytes(b"abc")
rc, out, err = run(["hash", str(h)])
check("hash_fast", rc == 0 and "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" in out, f"rc={rc} out={out!r}")
rc, out, err = run(["check", str(h), str(j)])
check("check_fast", rc == 0 and "bom=false" in out and "json=ok" in out, f"rc={rc} out={out!r} err={err!r}")

lf = W / "lines.txt"; lf.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8", newline="\n")
rc, out, err = run(["read", str(lf), "--lines=2-3"])
check("read_lines_fast", rc == 0 and "line2" in out and "line3" in out and "line1" not in out, f"rc={rc} out={out!r}")
rc, out, err = run(["read", str(lf), "--head", "2"])
check("read_head_space", rc == 0 and "line1" in out and "line3" not in out, f"rc={rc} out={out!r} err={err!r}")
rc, out, err = run(["read", str(lf), "--tail=1"])
check("read_tail_fast", rc == 0 and out.strip() == "line4", f"rc={rc} out={out!r}")

g = W / "grep.txt"; g.write_text("Alpha line\nbeta\nALPHA again\n", encoding="utf-8", newline="\n")
rc, out, err = run(["grep", "alpha", str(g), "-i"])
check("grep_i_after_files", rc == 0 and "Alpha line" in out and "ALPHA again" in out and "beta" not in out, f"rc={rc} out={out!r} err={err!r}")
rc, out, err = run(["grep", "alpha", str(g), "--max=1"])
check("grep_max_fast_nomatch_rc1", rc == 1 and out == "", f"rc={rc} out={out!r} err={err!r}")
rc, out, err = run(["grep", "Alpha", str(g), "--max=1"])
check("grep_max1", rc == 0 and "Alpha line" in out and "ALPHA again" not in out, f"rc={rc} out={out!r}")

fa = W / "ba.txt"; fb = W / "bb.txt"
fa.write_bytes(b"alpha one\n"); fb.write_bytes(b"beta two\n")
payload = json.dumps({"mode": "sequential", "dry_run": False, "ops": [
    {"op": "replace", "path": str(fa), "old": "alpha", "new": "ALPHA", "count": "1"},
    {"op": "replace", "path": str(fb), "old": "beta", "new": "BETA", "count": "1"}]})
rc, out, err = run(["batch", "--ops", "-"], payload)
check("batch_diff_shown", rc == 0 and "-alpha" in out and "+ALPHA" in out and fa.read_bytes() == b"ALPHA one\n" and fb.read_bytes() == b"BETA two\n", f"rc={rc} out={out[:200]!r} err={err!r}")
fa.write_bytes(b"alpha one\n")
payload_bad = json.dumps({"mode": "sequential", "dry_run": False, "ops": [
    {"op": "replace", "path": str(fa), "old": "alpha", "new": "ALPHA", "count": "1"},
    {"op": "replace", "path": str(fb), "old": "BETA", "new": "x", "count": "5"}]})
rc, out, err = run(["batch", "--ops", "-"], payload_bad)
check("batch_bad_count_nothing_written", rc != 0 and fa.read_bytes() == b"alpha one\n" and fb.read_bytes() == b"BETA two\n" and "op 1" in (out + err), f"rc={rc} out={out!r} err={err!r}")
payload_nd = json.dumps({"mode": "sequential", "dry_run": False, "diff": False, "ops": [
    {"op": "replace", "path": str(fa), "old": "alpha", "new": "ALPHA", "count": "1"}]})
rc, out, err = run(["batch", "--ops", "-"], payload_nd)
check("batch_payload_diff_false", rc == 0 and out == "" and fa.read_bytes() == b"ALPHA one\n", f"rc={rc} out={out!r} err={err!r}")
fa.write_bytes(b"alpha one\n"); fb.write_bytes(b"beta two\n")
rc, out, err = run(["batch", "--ops", "-", "--no-diff"], payload)
check("batch_cli_no_diff", rc == 0 and out == "" and fa.read_bytes() == b"ALPHA one\n" and fb.read_bytes() == b"BETA two\n", f"rc={rc} out={out!r} err={err!r}")
fa.write_bytes(b"alpha one\n")
payload_dt = json.dumps({"mode": "sequential", "dry_run": True, "diff": True, "ops": [
    {"op": "replace", "path": str(fa), "old": "alpha", "new": "ALPHA", "count": "1"}]})
rc, out, err = run(["batch", "--ops", "-"], payload_dt)
check("batch_diff_true_still_shown", rc == 0 and "-alpha" in out and fa.read_bytes() == b"alpha one\n", f"rc={rc} out={out[:120]!r} err={err!r}")
payload_dd = json.dumps({"mode": "sequential", "dry_run": True, "diff": False, "ops": [
    {"op": "replace", "path": str(fa), "old": "alpha", "new": "ALPHA", "count": "1"}]})
rc, out, err = run(["batch", "--ops", "-"], payload_dd)
check("batch_dry_diff_false", rc == 0 and out == "" and fa.read_bytes() == b"alpha one\n", f"rc={rc} out={out!r} err={err!r}")

rc, out, err = run(["--help"])
check("help_fallback", rc == 0 and "usage:" in out, f"rc={rc} out={out[:120]!r} err={err[:120]!r}")
rc, out, err = run([])
check("noargs_rc2", rc == 2, f"rc={rc} err={err[:120]!r}")
rc, out, err = run(["boguscmd"])
check("unknown_cmd_rc2", rc == 2, f"rc={rc} err={err[:120]!r}")
wf = W / "w.txt"
rc, out, err = run(["write", str(wf), "--text", "written-by-fallback"])
check("write_argparse_fallback", rc == 0 and wf.read_bytes() == b"written-by-fallback", f"rc={rc} out={out!r} err={err!r}")
rc, out, err = run(["append", str(wf), "--text", "+appended"])
check("append_argparse_fallback", rc == 0 and wf.read_bytes() == b"written-by-fallback+appended", f"rc={rc} out={out!r} err={err!r}")
bf = W / "bom.txt"; bf.write_bytes(b"\xef\xbb\xbfhello\n")
rc, out, err = run(["strip-bom", str(bf)])
check("strip_bom_fallback", rc == 0 and bf.read_bytes() == b"hello\n", f"rc={rc} out={out!r} err={err!r}")

reqs = "".join(json.dumps(r) + "\n" for r in [
    {"id": 1, "op": "ping"},
    {"id": 2, "op": "replace", "path": str(fa), "old": "alpha", "new": "ALPHA", "count": "1"},
    {"id": 3, "op": "hash", "path": str(fa)}])
rc, out, err = run(["serve"], reqs)
lines = [json.loads(x) for x in out.splitlines() if x.strip()]
check("serve_fast", rc == 0 and len(lines) == 3 and lines[0]["out"] == "pong" and lines[1]["ok"] is True and hashlib.sha256(b"ALPHA one\n").hexdigest() in lines[2]["out"], f"rc={rc} out={out!r} err={err!r}")

leftovers = list(W.glob(".edit-*.tmp"))
check("no_temp_leftovers", leftovers == [], f"leftovers={leftovers}")

print(f"SMOKE_RESULT fails={fails}")
sys.exit(1 if fails else 0)
