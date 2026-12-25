#!/usr/bin/env python3
"""Parity oracle for the hail-mary wave.

Captures per-wrapper golden behavior (rc, normalized stdout hash, all
resulting file hashes) for tricky cases on the paths the wave optimizes:
grep (literal/regex/-i/glob-filter/encodings), glob shapes, windowed read
across encoding tiers, regex-replace guards, edit diffs (CRLF/no-NL/elision/
big-file), and encoding-tier write backs.

  python parity.py --record   # capture goldens from current builds
  python parity.py --check    # compare current builds vs goldens (exit 1 on drift)

Goldens are per-wrapper (engines legitimately diverge where SPEC.md allows,
e.g. regex engine limits); an optimization must not change ANY wrapper's
golden behavior. Stdout is normalized for workdir paths and error prefixes.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
WORKROOT = Path(os.environ.get("FORGERS_HAILMARY_WORK",
                               r"S:\artifacts\_scratch\forgers-hailmary\bench-work"))
PWORK = WORKROOT / "parity"
CONTENDERS = {
    "python": [sys.executable, str(BASE / "python" / "edit.py")],
    "go": [str(BASE / "go" / "editgo.exe")],
    "rust": [str(BASE / "rust" / "target" / "x86_64-pc-windows-gnu" / "release" / "editrs.exe")],
    "blood": [str(BASE / "blood" / "editblood.exe")],
}
NAMES = list(CONTENDERS)
GOLDEN = BASE / "results" / "hailmary" / "parity-golden.json"


def norm(out, workdir):
    o = out.replace(str(workdir).replace("\\", "/"), "<W>").replace(str(workdir), "<W>")
    for p in ("editrs:", "editblood:", "edit.py:", "editgo:"):
        o = o.replace(p, "ERR:")
    return o


def file_map(d):
    m = {}
    for p in sorted(d.rglob("*")):
        if p.is_file():
            data = p.read_bytes()
            m[str(p.relative_to(d)).replace("\\", "/")] = hashlib.sha256(data).hexdigest()[:16] + f":{len(data)}"
    return m


# ------------------------------------------------------------------ setups
def w(d, rel, data):
    p = d / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    p.write_bytes(data)
    return p


def corpus(d):
    w(d, "a.txt", "alpha NEEDLE one\nsecond line\nNEEDLE again tail")
    w(d, "b.txt", "no hits here\nneedle lowercase\n")
    w(d, "sub/c.txt", "deep NEEDLE deep\n")
    w(d, "crlf.txt", b"one NEEDLE\r\ntwo\r\n")
    w(d, "u16.txt", "u16 NEEDLE line\nplain\n".encode("utf-16"))  # LE BOM via encode
    w(d, "u16be.txt", b"\xfe\xff" + "be NEEDLE line\nplain\n".encode("utf-16-be"))
    w(d, "latin.txt", b"caf\xe9 NEEDLE latin\xe9\nplain \xe9\n")
    w(d, "bin.dat", b"\x00\x01NEEDLE binary\x00\n")
    w(d, "long.txt", "x" * 300 + " NEEDLE longline\nshort NEEDLE\n")
    return d


def tree(d):
    w(d, "f1.txt", "one\n")
    w(d, "f2.log", "two\n")
    w(d, "sub/f3.txt", "three\n")
    w(d, "sub/deep/f4.txt", "four\n")
    w(d, ".git/hidden.txt", "hidden\n")
    w(d, "sub/f5.md", "five\n")
    return d


def bigfile(d):
    lines = []
    for i in range(1, 50001):
        lines.append(f"line_{i:06d} filler TARGET_TOKEN end" if i == 49999
                     else f"line_{i:06d} filler text {i}")
    w(d, "big.txt", "\n".join(lines) + "\n")
    return d


def items(d):
    w(d, "items.txt", "".join(f"item_{j:03d} value {j}\n" for j in range(50)))
    w(d, "anchored.txt", "start alpha\nbeta start\nalpha end\nstart\n")
    w(d, "crlf.txt", b"item_001 x\r\nitem_002 y\r\n")
    w(d, "u16.txt", "item_001 u16\nitem_002 u16\n".encode("utf-16"))
    return d


def textfile(d):
    w(d, "crlf.txt", b"one old\r\ntwo keep\r\nthree keep\r\n")
    w(d, "nonl.txt", "one old\ntwo keep")
    w(d, "long.txt", "old " + "y" * 300 + "\nkeep\n")
    w(d, "first.txt", "old first\nkeep1\nkeep2\nkeep3\n")
    return d


# ------------------------------------------------------------------ cases
# (name, setup, argsfn) — argsfn(d) -> argv tail (paths absolute via d)
CASES = []
def case(name, setup, fn):
    CASES.append((name, setup, fn))


case("grep_literal", corpus, lambda d: ["grep", "NEEDLE", str(d / "a.txt"), str(d / "b.txt")])
case("grep_literal_nonl", corpus, lambda d: ["grep", "NEEDLE", str(d / "a.txt")])
case("grep_crlf", corpus, lambda d: ["grep", "NEEDLE", str(d / "crlf.txt")])
case("grep_u16le", corpus, lambda d: ["grep", "NEEDLE", str(d / "u16.txt")])
case("grep_u16be", corpus, lambda d: ["grep", "NEEDLE", str(d / "u16be.txt")])
case("grep_latin", corpus, lambda d: ["grep", "NEEDLE", str(d / "latin.txt")])
case("grep_binary_skip", corpus, lambda d: ["grep", "NEEDLE", str(d / "bin.dat"), str(d / "a.txt")])
case("grep_dir_recurse", corpus, lambda d: ["grep", "NEEDLE", str(d)])
case("grep_glob_filter", corpus, lambda d: ["grep", "NEEDLE", "--glob=*.txt", str(d)])
case("grep_glob_filter_log", corpus, lambda d: ["grep", "NEEDLE", "--glob=*.log", str(d)])
case("grep_i_ascii", corpus, lambda d: ["grep", "-i", "needle", str(d / "a.txt"), str(d / "b.txt")])
case("grep_max1", corpus, lambda d: ["grep", "--max=1", "NEEDLE", str(d / "a.txt"), str(d / "b.txt")])
case("grep_longline_elide", corpus, lambda d: ["grep", "NEEDLE", str(d / "long.txt")])
case("grep_longline_full", corpus, lambda d: ["grep", "NEEDLE", "--full", str(d / "long.txt")])
case("grep_regex_anchor_start", corpus, lambda d: ["grep", "^NEEDLE", str(d / "a.txt")])
case("grep_regex_anchor_end", corpus, lambda d: ["grep", "tail$", str(d / "a.txt")])
case("grep_regex_class", corpus, lambda d: ["grep", "NEEDLE [a-z]+", str(d / "a.txt")])
case("grep_regex_alt", corpus, lambda d: ["grep", "alpha|second", str(d / "a.txt")])
case("grep_missing_file", corpus, lambda d: ["grep", "NEEDLE", str(d / "nope.txt"), str(d / "a.txt")])

case("glob_starstar_txt", tree, lambda d: ["glob", "--root", str(d), "**/*.txt"])
case("glob_root_txt", tree, lambda d: ["glob", "--root", str(d), "*.txt"])
case("glob_sub_log", tree, lambda d: ["glob", "--root", str(d), "sub/*.txt"])
case("glob_deep_name", tree, lambda d: ["glob", "--root", str(d), "**/f4.txt"])
case("glob_multi_dedup", tree, lambda d: ["glob", "--root", str(d), "**/*.txt", "*.txt", "sub/*.txt"])
case("glob_no_match", tree, lambda d: ["glob", "--root", str(d), "**/*.zzz"])
case("glob_missing_root", tree, lambda d: ["glob", "--root", str(d / "missing"), "**/*.txt"])

case("read_lines_u16le", corpus, lambda d: ["read", str(d / "u16.txt"), "--lines=1-1"])
case("read_lines_latin", corpus, lambda d: ["read", str(d / "latin.txt"), "--lines=2-2"])
case("read_lines_crlf", corpus, lambda d: ["read", str(d / "crlf.txt"), "--lines=1-1"])
case("read_head_nonl", corpus, lambda d: ["read", str(d / "a.txt"), "--head=2"])
case("read_tail_nonl", corpus, lambda d: ["read", str(d / "a.txt"), "--tail=1"])
case("read_longline_elide", corpus, lambda d: ["read", str(d / "long.txt")])
case("read_longline_full", corpus, lambda d: ["read", str(d / "long.txt"), "--full"])
case("read_lines_beyond", corpus, lambda d: ["read", str(d / "a.txt"), "--lines=99-120"])
case("read_empty", lambda d: (w(d, "empty.txt", b""), d)[1], lambda d: ["read", str(d / "empty.txt")])
case("read_mid_big", bigfile, lambda d: ["read", str(d / "big.txt"), "--lines=25000-25005"])
case("read_head_big", bigfile, lambda d: ["read", str(d / "big.txt"), "--head=3"])

case("regex_replace_groups", items, lambda d: ["regex", str(d / "items.txt"), r"item_([0-9]+)", r"ITEM_\1", "--count=any", "--no-backup", "--no-fsync"])
case("regex_replace_anchor", items, lambda d: ["regex", str(d / "anchored.txt"), "^alpha", "ALPHA", "--count=any", "--no-backup", "--no-fsync"])
case("regex_replace_anchor_end", items, lambda d: ["regex", str(d / "anchored.txt"), "end$", "END", "--count=any", "--no-backup", "--no-fsync"])
case("regex_replace_crlf", items, lambda d: ["regex", str(d / "crlf.txt"), r"item_[0-9]+", "ITEM", "--count=any", "--no-backup", "--no-fsync"])
case("regex_replace_u16", items, lambda d: ["regex", str(d / "u16.txt"), r"item_[0-9]+", "ITEM", "--count=any", "--no-backup", "--no-fsync"])
case("regex_replace_lookahead", items, lambda d: ["regex", str(d / "items.txt"), r"item_(?=[0-9]+ value)", "ITEM", "--count=any", "--no-backup", "--no-fsync"])
case("regex_replace_backref_pat", items, lambda d: ["regex", str(d / "items.txt"), r"(item)_\1", "X", "--count=any", "--no-backup", "--no-fsync"])
case("regex_replace_count1", items, lambda d: ["regex", str(d / "items.txt"), r"item_[0-9]+", "ITEM", "--count=1", "--no-backup", "--no-fsync"])

case("edit_diff_crlf", textfile, lambda d: ["replace", str(d / "crlf.txt"), "old", "new", "--count=1"])
case("edit_diff_nonl_last", textfile, lambda d: ["replace", str(d / "nonl.txt"), "keep", "KEEP", "--count=1"])
case("edit_diff_nonl_first", textfile, lambda d: ["replace", str(d / "nonl.txt"), "old", "new", "--count=1"])
case("edit_diff_firstline", textfile, lambda d: ["replace", str(d / "first.txt"), "old", "new", "--count=1"])
case("edit_diff_longline", textfile, lambda d: ["replace", str(d / "long.txt"), "old", "new", "--count=1"])
case("edit_diff_longline_full", textfile, lambda d: ["replace", str(d / "long.txt"), "old", "new", "--count=1", "--full"])
case("edit_diff_bigfile", bigfile, lambda d: ["replace", str(d / "big.txt"), "TARGET_TOKEN", "REPLACED_TOKEN", "--count=1", "--no-backup"])
case("edit_u16_replace", corpus, lambda d: ["replace", str(d / "u16.txt"), "NEEDLE", "PIN", "--count=1", "--no-backup"])
case("edit_latin_replace_accent", corpus, lambda d: ["replace", str(d / "latin.txt"), "plain", "pl\u00e9in", "--count=1", "--no-backup"])
case("edit_latin_strict_fail", corpus, lambda d: ["replace", str(d / "latin.txt"), "plain", "\u2603", "--count=1", "--no-backup"])
def _run_one(case_name, setup, argsfn, wrapper):
    d = PWORK / case_name / wrapper
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    setup(d)
    before = file_map(d)
    try:
        r = subprocess.run(CONTENDERS[wrapper] + argsfn(d), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        rc, out, err = r.returncode, r.stdout or "", r.stderr or ""
    except Exception as e:
        rc, out, err = -1, "", repr(e)
    return {"rc": rc, "out": norm(out, d), "err": norm(err, d),
            "before": before, "after": file_map(d)}


def digest(rec):
    h = hashlib.sha256()
    h.update(str(rec["rc"]).encode())
    h.update(rec["out"].encode("utf-8", "surrogatepass"))
    h.update(rec["err"].encode("utf-8", "surrogatepass"))
    return h.hexdigest()[:16]


def main(argv):
    mode = argv[0] if argv else "--check"
    goldens = {}
    if mode == "--check":
        goldens = json.loads(GOLDEN.read_text(encoding="utf-8"))
    fails = 0
    new_goldens = {}
    for case_name, setup, argsfn in CASES:
        new_goldens[case_name] = {}
        for wrapper in NAMES:
            rec = _run_one(case_name, setup, argsfn, wrapper)
            dig = digest(rec)
            new_goldens[case_name][wrapper] = {
                "rc": rec["rc"], "digest": dig, "after": rec["after"],
                "out_len": len(rec["out"]), "err_len": len(rec["err"]),
            }
            if mode == "--check":
                g = goldens.get(case_name, {}).get(wrapper)
                if g is None or g["digest"] != dig or g["after"] != rec["after"] or g["rc"] != rec["rc"]:
                    fails += 1
                    print(f"DRIFT {case_name} {wrapper}: rc={rec['rc']} (golden {None if g is None else g['rc']}) "
                          f"digest={dig} (golden {None if g is None else g['digest']})")
                    if g is not None and g["after"] != rec["after"]:
                        for k in sorted(set(g["after"]) | set(rec["after"])):
                            if g["after"].get(k) != rec["after"].get(k):
                                print(f"  file {k}: golden={g['after'].get(k)} now={rec['after'].get(k)}")
                    print(f"  out={rec['out'][:300]!r}")
                    print(f"  err={rec['err'][:300]!r}")
        print(f"{case_name}: captured", flush=True)
    if mode == "--record":
        GOLDEN.write_text(json.dumps(new_goldens, indent=2), encoding="utf-8")
        print(f"WROTE {GOLDEN} cases={len(CASES)}")
        return 0
    print(f"fails={fails} cases={len(CASES)} wrappers={len(NAMES)}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

