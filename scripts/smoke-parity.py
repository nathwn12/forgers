#!/usr/bin/env python3
"""Repeatable smoke + cross-engine parity runner for the forgers engines.

Runs the same fixtures against Blood, Go, Rust and Python in isolated scratch
directories, then compares return code, normalized stdout/stderr and the
resulting file map across engines. Cases cover the SPEC.md smoke checklist
(replace guards, batch via stdin with validate-first failure, serve ping),
the checks from results/smoke_pyopt.py, the go/smoke payload fixtures, the
committed python/smoke, go/smoke and rust/smoke fixture files, and the v6
operations (glob, recursive grep, regex-replace).

Usage:
  python scripts/smoke-parity.py                       # all available engines
  python scripts/smoke-parity.py --engines blood       # one engine (smoke only)
  python scripts/smoke-parity.py --blood-binary PATH   # smoke a built binary
  python scripts/smoke-parity.py --json OUT --work DIR

Exit code 0 when every engine passes every case and all engines agree (or the
only differences are in KNOWN_DIVERGENCES); 1 otherwise.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_WORK = Path(os.environ.get(
    "FORGERS_SMOKE_WORK",
    r"S:\artifacts\forgers-blood-20261226\orin\smoke-work"))
RUST_BIN_CANDIDATES = [
    REPO / "rust" / "target" / "x86_64-pc-windows-gnu" / "release" / "editrs.exe",
    Path(r"S:\artifacts\forgers\rust\target\x86_64-pc-windows-gnu\release\editrs.exe"),
]

# Differences between engines that SPEC.md explicitly allows or that predate the
# default-engine change; recorded in the report, never counted as drift.
KNOWN_DIVERGENCES = {
    "help": "Help text differs per engine; Blood --help exits 2 (SPEC v4 known limit), the others exit 0.",
    "set_bad_type_rc2": "Rust accepts an unknown --type value (rc 0); Blood, Go and Python refuse rc 2 (pre-existing wrapper divergence).",
    "regex_backref_refused": "Python is the full-regex oracle and accepts pattern backreferences; Go, Rust and Blood refuse rc 2 with 'unsupported regex construct: NAME' (SPEC v6 engine limits).",
}

ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def engine_commands(blood_binary=None):
    eng = {
        "python": [sys.executable, str(REPO / "python" / "edit.py")],
        "go": [str(REPO / "go" / "editgo.exe")],
        "blood": [str(blood_binary or (REPO / "blood" / "editblood.exe"))],
    }
    for cand in RUST_BIN_CANDIDATES:
        if cand.exists():
            eng["rust"] = [str(cand)]
            break
    return eng


# ---------------------------------------------------------------- fixtures
def write(d, rel, data):
    p = d / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    p.write_bytes(data)
    return p


def file_map(d):
    m = {}
    for p in sorted(d.rglob("*")):
        if p.is_file():
            data = p.read_bytes()
            rel = str(p.relative_to(d)).replace("\\", "/")
            m[rel] = hashlib.sha256(data).hexdigest()[:16] + f":{len(data)}"
    return m


def norm(text, workdir):
    o = text or ""
    wd = str(workdir)
    # JSON-escaped form first (serve responses embed paths with doubled backslashes).
    o = o.replace(wd.replace("\\", "\\\\"), "<W>")
    o = o.replace(wd.replace("\\", "/"), "<W>").replace(wd, "<W>")
    for pref in ("editrs:", "editblood:", "edit.py:", "editgo:"):
        o = o.replace(pref, "ERR:")
    # Go appends the JSON parser detail inside the INVALID token; the contract
    # shape is json=INVALID. Collapse the parenthetical before comparing.
    o = re.sub(r"json=INVALID \([^\n]*?\) sha256=", "json=INVALID sha256=", o)
    # serve responses carry a per-call ms field; strip it before comparing.
    lines = []
    for line in o.splitlines():
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
            except Exception:
                obj = None
            if isinstance(obj, dict) and "ms" in obj:
                obj.pop("ms", None)
                lines.append(json.dumps(obj, sort_keys=True))
                continue
        lines.append(line)
    return "\n".join(lines)


CASES = []


def case(name, setup, action):
    CASES.append((name, setup, action))


def cli(args, stdin=None, cwd=None, env=None):
    return {"args": args, "stdin": stdin, "cwd": cwd}


# ---- SPEC smoke checklist ------------------------------------------------
def _s_replace(d):
    write(d, "a.txt", "hello world hello\n")


case("spec_replace_guard", _s_replace, lambda d: [
    cli(["replace", str(d / "a.txt"), "hello", "HELLO", "--count=2"]),
    cli(["replace", str(d / "a.txt"), "HELLO", "X", "--count=5"]),
])


def _s_batch(d):
    write(d, "a.txt", "alpha one\n")
    write(d, "b.txt", "beta two\n")


def _batch_payload(d, bad=False):
    ops = [
        {"op": "replace", "path": str(d / "a.txt"), "old": "alpha", "new": "ALPHA", "count": "1"},
        {"op": "replace", "path": str(d / "b.txt"), "old": "beta", "new": "BETA",
         "count": "5" if bad else "1"},
    ]
    return json.dumps({"mode": "sequential", "dry_run": False, "ops": ops})


case("spec_batch_stdin_ok", _s_batch,
     lambda d: cli(["batch", "--ops", "-"], stdin=_batch_payload(d)))
case("spec_batch_stdin_bad", _s_batch,
     lambda d: cli(["batch", "--ops", "-"], stdin=_batch_payload(d, bad=True)))
case("spec_serve_ping", lambda d: None, lambda d: cli(
    ["serve"], stdin=json.dumps({"id": 1, "op": "ping"}) + "\n"))


def _serve_ops(d):
    write(d, "s.txt", "alpha one\n")


def _serve_ops_stdin(d):
    return "".join(json.dumps(r) + "\n" for r in [
        {"id": 1, "op": "ping"},
        {"id": 2, "op": "replace", "path": str(d / "s.txt"), "old": "alpha", "new": "ALPHA", "count": "1"},
        {"id": 3, "op": "hash", "path": str(d / "s.txt")},
        {"id": 4, "op": "bogus"},
    ])


case("spec_serve_ops", _serve_ops, lambda d: cli(["serve"], stdin=_serve_ops_stdin(d)))

# ---- smoke_pyopt.py checks ----------------------------------------------
def _a(d):
    write(d, "a.txt", "hello world hello\n")


case("replace_space_count_nobackup", _a, lambda d: cli(
    ["replace", str(d / "a.txt"), "hello", "HELLO", "--count", "2", "--no-backup"]))
case("replace_count_fail_unchanged", _a, lambda d: cli(
    ["replace", str(d / "a.txt"), "hello", "X", "--count=5"]))


def _hashdry(d):
    f = write(d, "a.txt", "bye world bye\n")
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    return cli(["replace", str(f), "bye", "BYE", "--count=2", f"--hash={sha[:8]}", "--dry-run"])


case("replace_hash_dryrun", lambda d: None, _hashdry)


def _json(d):
    write(d, "c.json", '{"a": {"b": 1}}\n')


case("set_nested_int", _json, lambda d: cli(["set", str(d / "c.json"), "a.c", "42"]))
case("set_type_str", _json, lambda d: cli(
    ["set", str(d / "c.json"), "a.c", "hello", "--type=str"]))
case("set_bad_type_rc2", _json, lambda d: cli(
    ["set", str(d / "c.json"), "a.c", "x", "--type=bogus"]))


def _hash_check(d):
    write(d, "abc.txt", "abc")
    write(d, "j.json", '{"a": 1}\n')


case("hash_abc", _hash_check, lambda d: cli(["hash", str(d / "abc.txt")]))
case("check_files", _hash_check, lambda d: cli(
    ["check", str(d / "abc.txt"), str(d / "j.json")]))


def _lines(d):
    write(d, "lines.txt", "line1\nline2\nline3\nline4\n")


case("read_lines", _lines, lambda d: cli(["read", str(d / "lines.txt"), "--lines=2-3"]))
case("read_head_space", _lines, lambda d: cli(["read", str(d / "lines.txt"), "--head", "2"]))
case("read_tail", _lines, lambda d: cli(["read", str(d / "lines.txt"), "--tail=1"]))


def _grep(d):
    write(d, "grep.txt", "Alpha line\nbeta\nALPHA again\n")


case("grep_i_after_files", _grep, lambda d: cli(["grep", "alpha", str(d / "grep.txt"), "-i"]))
case("grep_max_nomatch_rc1", _grep, lambda d: cli(["grep", "alpha", str(d / "grep.txt"), "--max=1"]))
case("grep_max1", _grep, lambda d: cli(["grep", "Alpha", str(d / "grep.txt"), "--max=1"]))


def _ab(d):
    write(d, "ba.txt", "alpha one\n")
    write(d, "bb.txt", "beta two\n")


def _ab_payload(d, **kw):
    ops = [{"op": "replace", "path": str(d / "ba.txt"), "old": "alpha", "new": "ALPHA", "count": "1"},
           {"op": "replace", "path": str(d / "bb.txt"), "old": "beta", "new": "BETA", "count": "1"}]
    p = {"mode": "sequential", "dry_run": False}
    p.update(kw)
    p["ops"] = ops
    return json.dumps(p)


case("batch_diff_shown", _ab, lambda d: cli(["batch", "--ops", "-"], stdin=_ab_payload(d)))
case("batch_payload_diff_false", _ab, lambda d: cli(
    ["batch", "--ops", "-"], stdin=_ab_payload(d, diff=False)))
case("batch_cli_no_diff", _ab, lambda d: cli(
    ["batch", "--ops", "-", "--no-diff"], stdin=_ab_payload(d)))
case("batch_dry_diff_true", _ab, lambda d: cli(
    ["batch", "--ops", "-"], stdin=_ab_payload(d, dry_run=True, diff=True)))
case("batch_dry_diff_false", _ab, lambda d: cli(
    ["batch", "--ops", "-"], stdin=_ab_payload(d, dry_run=True, diff=False)))


def _help(d):
    return None


case("help", _help, lambda d: cli(["--help"]))
case("noargs_rc2", _help, lambda d: cli([]))
case("unknown_cmd_rc2", _help, lambda d: cli(["boguscmd"]))


def _w(d):
    write(d, "w.txt", "existing\n")


case("write_text", _w, lambda d: cli(["write", str(d / "w.txt"), "--text", "written-by-fallback"]))
case("append_text", _w, lambda d: cli(["append", str(d / "w.txt"), "--text", "+appended"]))


def _bom(d):
    write(d, "bom.txt", b"\xef\xbb\xbfhello\n")


case("strip_bom", _bom, lambda d: cli(["strip-bom", str(d / "bom.txt")]))

# ---- go/smoke payload fixtures (replayed in a fresh scratch tree) --------
GO_PAYLOADS = REPO / "go" / "smoke"
# The payloads were recorded as a sequence: payload-good expects b1.txt in its
# pre-run state ("foo bar foo"), the later payloads expect the post-good state
# that is committed in go/smoke (b1 "baz bar baz", b2 "line1\nline2\n").
GO_SETUP_PRE = {
    "b1.txt": "foo bar foo\n",
    "b2.txt": "beta two\n",
    "s1.txt": "hi world hi\n",
    "s2.txt": "hello world hello\n",
    "j.json": '{\n  "a": {\n    "b": 1\n  },\n  "flag": true\n}\n',
    "crlf.txt": b"a\r\nfoo b\r\n",
}
GO_SETUP_POST = dict(GO_SETUP_PRE)
GO_SETUP_POST["b1.txt"] = "baz bar baz\n"
GO_SETUP_POST["b2.txt"] = "line1\nline2\n"


def _go_dir(setup_map):
    def setup(d):
        for name, data in setup_map.items():
            write(d, f"smoke/{name}", data)
    return setup


for pname in ("payload-good.json", "payload-dry.json", "payload-bad.json", "payload-nodiff.json"):
    payload_text = (GO_PAYLOADS / pname).read_text(encoding="utf-8")
    setup_map = GO_SETUP_PRE if pname == "payload-good.json" else GO_SETUP_POST
    case(f"go_fixture_{pname[:-5]}", _go_dir(setup_map),
         (lambda txt: lambda d: cli(["batch", "--ops", "-"], stdin=txt, cwd=d))(payload_text))

# ---- committed smoke fixture files, all engines read the same copies -----
FIXTURE_DIRS = ["python/smoke", "go/smoke", "rust/smoke"]


def _all_fixtures(d):
    for rel in FIXTURE_DIRS:
        src = REPO / rel
        if not src.exists():
            continue
        for p in sorted(src.iterdir()):
            if p.is_file() and not p.name.endswith("-expected.txt") and not p.name.startswith("payload-"):
                write(d, f"{rel}/{p.name}", p.read_bytes())


def _fixture_files(d):
    out = []
    for rel in FIXTURE_DIRS:
        src = REPO / rel
        if not src.exists():
            continue
        for p in sorted(src.iterdir()):
            if p.is_file() and not p.name.endswith("-expected.txt") and not p.name.startswith("payload-"):
                out.append(str(d / rel / p.name))
    return out


case("fixtures_check", _all_fixtures, lambda d: cli(["check"] + _fixture_files(d)))
case("fixtures_hash", _all_fixtures, lambda d: cli(["hash"] + _fixture_files(d)))
case("fixtures_grep_alpha_i", _all_fixtures, lambda d: cli(
    ["grep", "-i", "alpha", str(d / "python/smoke/rg.txt"), str(d / "rust/smoke/g.txt")]))
case("fixtures_read_crlf", _all_fixtures, lambda d: cli(
    ["read", str(d / "rust/smoke/crlf.txt"), "--lines=1-2"]))
case("fixtures_read_bom", _all_fixtures, lambda d: cli(["read", str(d / "rust/smoke/bom.txt")]))
case("fixtures_read_empty", _all_fixtures, lambda d: cli(["read", str(d / "rust/smoke/empty.bin")]))
case("fixtures_read_binary_refused", _all_fixtures, lambda d: cli(
    ["read", str(d / "rust/smoke/bin.dat")]))
case("fixtures_check_badjson", _all_fixtures, lambda d: cli(
    ["check", str(d / "python/smoke/bad.json")]))
case("fixtures_set_badjson", _all_fixtures, lambda d: cli(
    ["set", str(d / "python/smoke/bad.json"), "a", "1"]))
case("fixtures_replace_crlf", _all_fixtures, lambda d: cli(
    ["replace", str(d / "rust/smoke/crlf.txt"), "one", "ONE", "--count=1", "--no-backup"]))
case("fixtures_replace_bom", _all_fixtures, lambda d: cli(
    ["replace", str(d / "rust/smoke/bom.txt"), "hi", "HI", "--count=1", "--no-backup"]))
case("fixtures_set_json", _all_fixtures, lambda d: cli(
    ["set", str(d / "rust/smoke/cfg.json"), "nested.count", "43"]))

# ---- v6 operations -------------------------------------------------------
def _tree(d):
    write(d, "f1.txt", "one\n")
    write(d, "f2.log", "two\n")
    write(d, "sub/f3.txt", "three NEEDLE\n")
    write(d, "sub/deep/f4.txt", "four NEEDLE\n")
    write(d, ".git/hidden.txt", "hidden NEEDLE\n")
    write(d, "sub/f5.md", "five\n")


case("glob_starstar_txt", _tree, lambda d: cli(["glob", "--root", str(d), "**/*.txt"]))
case("glob_multi_dedup", _tree, lambda d: cli(
    ["glob", "--root", str(d), "**/*.txt", "*.txt", "sub/*.txt"]))
case("glob_no_match_rc1", _tree, lambda d: cli(["glob", "--root", str(d), "**/*.zzz"]))
case("grep_dir_recurse", _tree, lambda d: cli(["grep", "NEEDLE", str(d)]))
case("grep_dir_glob_filter", _tree, lambda d: cli(
    ["grep", "NEEDLE", "--glob=*.txt", str(d)]))


def _regex(d):
    write(d, "items.txt", "".join(f"item_{j:03d} value {j}\n" for j in range(12)))


case("regex_replace_groups", _regex, lambda d: cli([
    "regex", str(d / "items.txt"), r"item_([0-9]+)", r"ITEM_\1", "--count=any",
    "--no-backup", "--no-fsync"]))
case("regex_replace_count1", _regex, lambda d: cli([
    "regex", str(d / "items.txt"), r"item_000", "ITEM", "--count=1", "--no-backup"]))
case("regex_backref_refused", _regex, lambda d: cli([
    "regex", str(d / "items.txt"), r"(item)_\1", "X", "--count=any", "--no-backup"]))

# ---- encoding / guard edges ---------------------------------------------
def _enc(d):
    write(d, "u16.txt", "u16 NEEDLE line\nplain\n".encode("utf-16"))
    write(d, "latin.txt", b"caf\xe9 NEEDLE latin\xe9\nplain \xe9\n")
    write(d, "bin.dat", b"\x00\x01NEEDLE binary\x00\n")
    write(d, "nonl.txt", "one old\ntwo keep")


case("encoding_u16_replace", _enc, lambda d: cli(
    ["replace", str(d / "u16.txt"), "NEEDLE", "PIN", "--count=1", "--no-backup"]))
case("encoding_latin_replace", _enc, lambda d: cli(
    ["replace", str(d / "latin.txt"), "plain", "pl\u00e9in", "--count=1", "--no-backup"]))
case("encoding_latin_strict_fail", _enc, lambda d: cli(
    ["replace", str(d / "latin.txt"), "plain", "\u2603", "--count=1", "--no-backup"]))
case("encoding_binary_replace_refused", _enc, lambda d: cli(
    ["replace", str(d / "bin.dat"), "NEEDLE", "X", "--count=1", "--no-backup"]))
case("diff_nonl_last", _enc, lambda d: cli(
    ["replace", str(d / "nonl.txt"), "keep", "KEEP", "--count=1"]))
case("hash_guard_wrong_refused", _a, lambda d: cli(
    ["replace", str(d / "a.txt"), "hello", "HELLO", "--count=2", "--hash=deadbeefdeadbeef"]))


# ---------------------------------------------------------------- expectations
# check(rec, d) -> None or error string; rec = {steps, before, after}, d = engine workdir.
EXPECT = {}


def expect(name):
    def deco(fn):
        EXPECT[name] = fn
        return fn
    return deco


def h(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()[:16] + f":{len(data)}"


def rcs(rec):
    return [s["rc"] for s in rec["steps"]]


@expect("spec_replace_guard")
def _(rec, d):
    r = rcs(rec)
    if r[0] != 0 or r[1] == 0:
        return f"expected rc [0, nonzero], got {r}"
    if rec["after"].get("a.txt") != h(b"HELLO world HELLO\n"):
        return "a.txt not HELLO world HELLO"
    return None


@expect("spec_batch_stdin_ok")
def _(rec, d):
    o = rec["steps"][0]["out"]
    if rcs(rec) != [0] or "-alpha" not in o or "+ALPHA" not in o:
        return "batch diff missing or rc nonzero"
    if rec["after"].get("a.txt") != h(b"ALPHA one\n") or rec["after"].get("b.txt") != h(b"BETA two\n"):
        return "batch files not written"
    return None


@expect("spec_batch_stdin_bad")
def _(rec, d):
    s = rec["steps"][0]
    if s["rc"] == 0:
        return "bad batch should fail"
    if rec["after"].get("a.txt") != h(b"alpha one\n") or rec["after"].get("b.txt") != h(b"beta two\n"):
        return "bad batch wrote files"
    if re.search(r"op\s*1\b|index\s*1\b", s["out"] + s["err"]) is None:
        return "bad batch does not name op 1"
    return None


@expect("spec_serve_ping")
def _(rec, d):
    lines = [l for l in rec["steps"][0]["out"].splitlines() if l.strip()]
    if rcs(rec) != [0] or len(lines) != 1:
        return f"rc={rcs(rec)} lines={len(lines)}"
    obj = json.loads(lines[0])
    if obj.get("id") != 1 or obj.get("ok") is not True or obj.get("out") != "pong":
        return f"unexpected ping response {obj}"
    return None


@expect("spec_serve_ops")
def _(rec, d):
    lines = [json.loads(l) for l in rec["steps"][0]["out"].splitlines() if l.strip()]
    if len(lines) != 4:
        return f"expected 4 responses, got {len(lines)}"
    if lines[0].get("out") != "pong" or lines[1].get("ok") is not True:
        return f"ping/replace failed: {lines[:2]}"
    if hashlib.sha256(b"ALPHA one\n").hexdigest() not in str(lines[2].get("out", "")):
        return f"serve hash mismatch: {lines[2]}"
    if lines[3].get("ok") is not False or not lines[3].get("error"):
        return f"bogus op should fail with error: {lines[3]}"
    return None


@expect("replace_space_count_nobackup")
def _(rec, d):
    if rcs(rec) != [0] or rec["after"].get("a.txt") != h(b"HELLO world HELLO\n"):
        return "replace failed"
    if "a.txt.pre-edit.bak" in rec["after"]:
        return "--no-backup wrote a backup"
    return None


@expect("replace_count_fail_unchanged")
def _(rec, d):
    if rcs(rec)[0] == 0 or rec["after"].get("a.txt") != h(b"hello world hello\n"):
        return "count guard fail should leave file unchanged"
    return None


@expect("replace_hash_dryrun")
def _(rec, d):
    s = rec["steps"][0]
    if s["rc"] != 0 or rec["after"].get("a.txt") != h(b"bye world bye\n"):
        return "dry-run changed file or failed"
    if "dry-run" not in s["out"].lower():
        return "dry-run note missing"
    return None


@expect("set_nested_int")
def _(rec, d):
    try:
        obj = json.loads((d / "c.json").read_text(encoding="utf-8"))
    except Exception as exc:
        return f"unreadable json: {exc}"
    if rcs(rec) != [0] or obj != {"a": {"b": 1, "c": 42}}:
        return f"set nested int wrong: {obj}"
    return None


@expect("set_type_str")
def _(rec, d):
    obj = json.loads((d / "c.json").read_text(encoding="utf-8"))
    if rcs(rec) != [0] or obj["a"]["c"] != "hello":
        return f"set --type=str wrong: {obj}"
    return None


@expect("set_bad_type_rc2")
def _(rec, d):
    if rec["engine"] == "rust":
        return None if rcs(rec) == [0] else f"rust expected rc 0 (known divergence), got {rcs(rec)}"
    return None if rcs(rec) == [2] else f"expected rc 2, got {rcs(rec)}"


@expect("hash_abc")
def _(rec, d):
    if rcs(rec) != [0] or ABC_SHA256 not in rec["steps"][0]["out"]:
        return "hash output wrong"
    return None


@expect("check_files")
def _(rec, d):
    o = rec["steps"][0]["out"]
    if rcs(rec) != [0] or "bom=false" not in o or "json=ok" not in o:
        return "check output wrong"
    return None


@expect("read_lines")
def _(rec, d):
    o = rec["steps"][0]["out"]
    if rcs(rec) != [0] or "line2" not in o or "line3" not in o or "line1" in o:
        return "read --lines wrong"
    return None


@expect("read_head_space")
def _(rec, d):
    o = rec["steps"][0]["out"]
    if rcs(rec) != [0] or "line1" not in o or "line3" in o:
        return "read --head 2 wrong"
    return None


@expect("read_tail")
def _(rec, d):
    if rcs(rec) != [0] or rec["steps"][0]["out"].strip() != "line4":
        return "read --tail wrong"
    return None


@expect("grep_i_after_files")
def _(rec, d):
    o = rec["steps"][0]["out"]
    if rcs(rec) != [0] or "Alpha line" not in o or "ALPHA again" not in o or "beta" in o:
        return "grep -i wrong"
    return None


@expect("grep_max_nomatch_rc1")
def _(rec, d):
    s = rec["steps"][0]
    return None if s["rc"] == 1 and s["out"] == "" else f"expected rc1 empty out, got rc={s['rc']}"


@expect("grep_max1")
def _(rec, d):
    o = rec["steps"][0]["out"]
    if rcs(rec) != [0] or "Alpha line" not in o or "ALPHA again" in o:
        return "grep --max=1 wrong"
    return None


@expect("batch_diff_shown")
def _(rec, d):
    o = rec["steps"][0]["out"]
    if rcs(rec) != [0] or "-alpha" not in o or "+ALPHA" not in o:
        return "batch diff missing"
    if rec["after"].get("ba.txt") != h(b"ALPHA one\n") or rec["after"].get("bb.txt") != h(b"BETA two\n"):
        return "batch files not written"
    return None


@expect("batch_payload_diff_false")
def _(rec, d):
    if rcs(rec) != [0] or rec["steps"][0]["out"] != "" or rec["after"].get("ba.txt") != h(b"ALPHA one\n"):
        return "payload diff:false wrong"
    return None


@expect("batch_cli_no_diff")
def _(rec, d):
    if rcs(rec) != [0] or rec["steps"][0]["out"] != "" or rec["after"].get("bb.txt") != h(b"BETA two\n"):
        return "CLI --no-diff wrong"
    return None


@expect("batch_dry_diff_true")
def _(rec, d):
    o = rec["steps"][0]["out"]
    if rcs(rec) != [0] or "-alpha" not in o or rec["after"].get("ba.txt") != h(b"alpha one\n"):
        return "dry_run diff:true wrong"
    return None


@expect("batch_dry_diff_false")
def _(rec, d):
    if rcs(rec) != [0] or rec["steps"][0]["out"] != "" or rec["after"].get("ba.txt") != h(b"alpha one\n"):
        return "dry_run diff:false wrong"
    return None


@expect("noargs_rc2")
def _(rec, d):
    return None if rcs(rec) == [2] else f"expected rc 2, got {rcs(rec)}"


@expect("unknown_cmd_rc2")
def _(rec, d):
    return None if rcs(rec) == [2] else f"expected rc 2, got {rcs(rec)}"


@expect("write_text")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["after"].get("w.txt") == h(b"written-by-fallback")
    return None if ok else "write --text wrong"


@expect("append_text")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["after"].get("w.txt") == h(b"existing\n+appended")
    return None if ok else "append --text wrong"


@expect("strip_bom")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["after"].get("bom.txt") == h(b"hello\n")
    return None if ok else "strip-bom wrong"


@expect("go_fixture_payload-good")
def _(rec, d):
    ok = (rcs(rec) == [0] and rec["after"].get("smoke/b1.txt") == h(b"baz bar baz\n")
          and rec["after"].get("smoke/b2.txt") == h(b"line1\nline2\n"))
    return None if ok else "payload-good result wrong"


@expect("go_fixture_payload-dry")
def _(rec, d):
    s = rec["steps"][0]
    ok = s["rc"] == 0 and "-baz" in s["out"] and "+zzz" in s["out"] \
        and rec["after"].get("smoke/b1.txt") == h(b"baz bar baz\n")
    return None if ok else "payload-dry result wrong"


@expect("go_fixture_payload-bad")
def _(rec, d):
    s = rec["steps"][0]
    ok = s["rc"] != 0 and re.search(r"op\s*1\b|index\s*1\b", s["out"] + s["err"]) is not None \
        and rec["after"].get("smoke/b1.txt") == h(b"baz bar baz\n") \
        and rec["after"].get("smoke/b2.txt") == h(b"line1\nline2\n")
    return None if ok else "payload-bad result wrong"


@expect("go_fixture_payload-nodiff")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["steps"][0]["out"] == "" \
        and rec["after"].get("smoke/b1.txt") == h(b"qux bar qux\n")
    return None if ok else "payload-nodiff result wrong"


@expect("fixtures_read_binary_refused")
def _(rec, d):
    ok = rcs(rec)[0] != 0 and rec["after"] == rec["before"]
    return None if ok else "binary read should refuse and change nothing"


@expect("fixtures_check_badjson")
def _(rec, d):
    o = rec["steps"][0]["out"]
    ok = rcs(rec)[0] == 1 and "INVALID" in o
    return None if ok else "bad json check should exit 1 and say INVALID"


@expect("fixtures_set_badjson")
def _(rec, d):
    ok = rcs(rec)[0] != 0 and rec["after"] == rec["before"]
    return None if ok else "set on invalid json should fail and change nothing"


@expect("fixtures_replace_crlf")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["after"].get("rust/smoke/crlf.txt") == h(b"ONE\r\nTWO\r\n")
    return None if ok else "crlf replace wrong"


@expect("fixtures_replace_bom")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["after"].get("rust/smoke/bom.txt") == h(b"HI")
    return None if ok else "bom replace wrong"


@expect("fixtures_set_json")
def _(rec, d):
    obj = json.loads((d / "rust/smoke/cfg.json").read_text(encoding="utf-8"))
    ok = rcs(rec) == [0] and obj["nested"]["count"] == 43 and obj["flag"] is True
    return None if ok else f"set json wrong: {obj}"


@expect("glob_starstar_txt")
def _(rec, d):
    lines = rec["steps"][0]["out"].splitlines()
    ok = rcs(rec) == [0] and lines == ["f1.txt", "sub/deep/f4.txt", "sub/f3.txt"]
    return None if ok else f"glob output wrong: {lines}"


@expect("glob_no_match_rc1")
def _(rec, d):
    s = rec["steps"][0]
    return None if s["rc"] == 1 and s["out"] == "" else f"glob no-match expected rc1 empty, got {s['rc']}"


@expect("grep_dir_recurse")
def _(rec, d):
    lines = rec["steps"][0]["out"].splitlines()
    ok = rcs(rec) == [0] and len(lines) == 2 and all(".git" not in l for l in lines)
    return None if ok else f"recursive grep wrong: {lines}"


@expect("grep_dir_glob_filter")
def _(rec, d):
    lines = rec["steps"][0]["out"].splitlines()
    ok = rcs(rec) == [0] and len(lines) == 2 and all(not l.endswith(".md") for l in lines)
    return None if ok else f"grep --glob filter wrong: {lines}"


@expect("regex_replace_groups")
def _(rec, d):
    data = (d / "items.txt").read_bytes()
    ok = rcs(rec) == [0] and data.startswith(b"ITEM_000 value 0\n") and b"item_" not in data
    return None if ok else "regex replace groups wrong"


@expect("regex_replace_count1")
def _(rec, d):
    data = (d / "items.txt").read_bytes()
    ok = rcs(rec) == [0] and data.startswith(b"ITEM value 0\n") and b"item_001 value 1" in data
    return None if ok else "regex replace count=1 wrong"


@expect("regex_backref_refused")
def _(rec, d):
    s = rec["steps"][0]
    if rec["engine"] == "python":
        ok = s["rc"] == 0 and rec["after"] == rec["before"]
        return None if ok else f"python oracle should accept backref rc0 untouched, got rc={s['rc']}"
    ok = s["rc"] == 2 and "unsupported regex construct" in s["err"] and rec["after"] == rec["before"]
    return None if ok else f"backref expected rc2 refusal, got rc={s['rc']} err={s['err'][:120]!r}"


@expect("encoding_u16_replace")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["after"].get("u16.txt") == h("u16 PIN line\nplain\n".encode("utf-16"))
    return None if ok else "utf-16 replace wrong"


@expect("encoding_latin_replace")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["after"].get("latin.txt") == h(b"caf\xe9 NEEDLE latin\xe9\npl\xe9in \xe9\n")
    return None if ok else "latin-1 replace wrong"


@expect("encoding_latin_strict_fail")
def _(rec, d):
    ok = rcs(rec)[0] != 0 and rec["after"] == rec["before"]
    return None if ok else "latin-1 strict fail should change nothing"


@expect("encoding_binary_replace_refused")
def _(rec, d):
    ok = rcs(rec)[0] != 0 and rec["after"] == rec["before"]
    return None if ok else "binary replace should refuse and change nothing"


@expect("diff_nonl_last")
def _(rec, d):
    ok = rcs(rec) == [0] and rec["after"].get("nonl.txt") == h(b"one old\ntwo KEEP")
    return None if ok else "no-newline replace wrong"


@expect("hash_guard_wrong_refused")
def _(rec, d):
    ok = rcs(rec)[0] != 0 and rec["after"] == rec["before"]
    return None if ok else "wrong hash guard should refuse and change nothing"


# ---------------------------------------------------------------- runner
def run_cli(cmd, args, stdin=None, cwd=None, timeout=60):
    r = subprocess.run(list(cmd) + list(args), input=stdin, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout, cwd=cwd)
    return r.returncode, r.stdout or "", r.stderr or ""


def run_action(cmd, action, d, workroot):
    """Execute an action (single or multi-step) in fresh dir d; return records."""
    setup_done = False
    if isinstance(action, dict) and "args" in action:
        steps = [action]
    elif isinstance(action, list):
        steps = action
    else:
        steps = [action]
    recs = []
    for i, st in enumerate(steps):
        cwd = st.get("cwd")
        rc, out, err = run_cli(cmd, st["args"], stdin=st.get("stdin"), cwd=cwd)
        recs.append({"step": i, "rc": rc, "out": norm(out, d), "err": norm(err, d)})
    return recs


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--engines", default="", help="comma list: blood,go,rust,python (default all available)")
    ap.add_argument("--blood-binary", default="", help="override blood executable (e.g. a scratch build)")
    ap.add_argument("--work", default=str(DEFAULT_WORK))
    ap.add_argument("--json", default="", help="write full JSON results here")
    ap.add_argument("--only", default="", help="substring filter on case names")
    ap.add_argument("--list", action="store_true", help="list case names and exit")
    args = ap.parse_args(argv)

    if args.list:
        for name, _, _ in CASES:
            print(name)
        return 0

    eng = engine_commands(args.blood_binary or None)
    wanted = [e.strip() for e in args.engines.split(",") if e.strip()] or list(eng.keys())
    missing = [e for e in wanted if e not in eng]
    if missing:
        print(f"missing engines: {missing}", file=sys.stderr)
        return 2
    names = [e for e in ("blood", "go", "rust", "python") if e in wanted]

    workroot = Path(args.work)
    if workroot.exists():
        shutil.rmtree(workroot)
    workroot.mkdir(parents=True, exist_ok=True)

    results = {}
    smoke_failures = []
    parity_failures = []
    divergences = []
    for cname, setup, action in CASES:
        if args.only and args.only not in cname:
            continue
        results[cname] = {}
        for ename in names:
            d = workroot / cname / ename
            d.mkdir(parents=True, exist_ok=True)
            setup(d)
            before = file_map(d)
            try:
                steps = run_action(eng[ename], action(d), d, workroot)
            except Exception as exc:  # noqa: BLE001
                steps = [{"step": 0, "rc": -1, "out": "", "err": repr(exc)}]
            after = file_map(d)
            rec = {"engine": ename, "steps": steps, "before": before, "after": after,
                   "changed": before != after}
            chk = EXPECT.get(cname)
            err = None
            if chk is not None:
                try:
                    err = chk(rec, d)
                except Exception as exc:  # noqa: BLE001
                    err = f"check raised {exc!r}"
            leftovers = [k for k in after if k.endswith(".tmp") or ".edit-" in k]
            if leftovers:
                err = (err + "; " if err else "") + f"temp leftovers {leftovers}"
            rec["smoke_ok"] = err is None
            rec["smoke_error"] = err
            results[cname][ename] = rec
            if err is not None:
                smoke_failures.append({"case": cname, "engine": ename, "error": err})
                print(f"FAIL smoke {cname} [{ename}]: {err}")
                for s in steps:
                    print(f"    rc={s['rc']} out={s['out'][:200]!r} err={s['err'][:200]!r}")

        def view(r):
            # Compare rc, stdout and the resulting files strictly; stderr is
            # compared as present/absent because error wording is not part of
            # the contract (EXPECT checks the required tokens).
            return {"steps": [(s["step"], s["rc"], s["out"], bool(s["err"])) for s in r["steps"]],
                    "after": r["after"]}

        base = results[cname][names[0]]
        ref = view(base)
        diffs = []
        for ename in names[1:]:
            cur = results[cname][ename]
            if view(cur) != ref:
                diffs.append((names[0], ename))
        if diffs:
            known = cname in KNOWN_DIVERGENCES
            entry = {"case": cname, "pairs": diffs, "known": known}
            if known:
                entry["reason"] = KNOWN_DIVERGENCES[cname]
                divergences.append(entry)
                print(f"DIVERGE(known) {cname}: {KNOWN_DIVERGENCES[cname]}")
            else:
                parity_failures.append(entry)
                print(f"FAIL parity {cname}: engines differ {diffs}")
                for ename in names:
                    r = results[cname][ename]
                    print(f"  [{ename}] rc={[s['rc'] for s in r['steps']]} after={r['after']}")
                    for s in r["steps"]:
                        print(f"    out={s['out'][:300]!r}")
                        print(f"    err={s['err'][:300]!r}")
        else:
            print(f"PASS parity {cname} ({len(names)} engines)")

    summary = {
        "engines": {e: eng[e] for e in names},
        "cases": len(results),
        "smoke_failures": smoke_failures,
        "parity_failures": parity_failures,
        "known_divergences": divergences,
        "results": results,
    }
    out_json = Path(args.json) if args.json else (workroot / "parity-smoke.json")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"cases={len(results)} engines={names} smoke_failures={len(smoke_failures)} "
          f"parity_failures={len(parity_failures)} known_divergences={len(divergences)}")
    print(f"json={out_json}")
    return 1 if (smoke_failures or parity_failures) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
