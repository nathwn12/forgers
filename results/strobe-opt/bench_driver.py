#!/usr/bin/env python3
"""Strobe opt bench driver (shared harness for all four wrappers, v6.2 wave).

Copy of results/strobe-exp6/bench_driver.py with two changes: the write
count assert ignores .pre-edit.bak files, and --no-fsync is restored on
both sides of batch runs (exp6 dropped it for the Rust parser quirk;
every wrapper in this wave accepts the --no-backup --no-fsync pair).

Timed mode:
  python bench_driver.py <category> -- <wrapper argv...>
Categories: read | write | edit | regex_grep | regex_replace | glob
Wrapper argv is repo-relative (strobe cwd = repo root), e.g.:
  python python/edit.py
  python results/edit.py.before-pyopt
  python results/strobe-exp6/baseline_regex.py
  python results/strobe-exp6/baseline_glob.py

The driver resets the mutable work fixture before mutating categories,
runs the wrapper once (cold CLI spawn), then asserts semantic success
(rc 0 plus spot-checks of outputs). Any failure exits nonzero so the
alternating-pair referee refuses honestly. Driver overhead (reset,
payload build, asserts) is identical on both sides of a pair.

Fixture root: $STROBE_FIXTURE_ROOT, else <cwd>/../strobe-exp6-fixture
(repo root's sibling). Generate the fixture once (untimed) with:
  python bench_driver.py --gen-fixture

Stdlib only. No absolute paths are baked into this file; every path
is resolved at runtime from cwd/env.
"""
import json
import os
import re
import shutil
import subprocess
import sys

CATS = ("read", "write", "edit", "regex_grep", "regex_replace", "glob")
BIG_LINES = 200_000
N_WORK = 50
TREE_DIRS = 10
TREE_PER_DIR = 60  # 600 files total
EXTS = ("txt", "log", "md")
GREP_PATTERN = r"needle_[0-9]+"
REGEX_PATTERN = r"item_([0-9]+)"
REGEX_REPL = r"ITEM_\1"


def fixture_root():
    env = os.environ.get("STROBE_FIXTURE_ROOT")
    if env:
        return os.path.normpath(env)
    return os.path.normpath(os.path.join(os.getcwd(), "..", "strobe-exp6-fixture"))


def fail(msg):
    print(f"bench_driver FAIL: {msg}", file=sys.stderr)
    return 1


# ---------------------------------------------------------------- fixture gen
def big_line(i):
    return f"line_{i:06d} filler text for benchmark row {i} padding {i * 7 % 997}"


def work_file_text(idx):
    lines = [f"work file {idx:02d}", "TOKEN_OLD token TOKEN_OLD token"]
    for j in range(1, 21):
        lines.append(f"item_{j:03d} value {j * idx}")
    lines.append("TOKEN_OLD end")
    return "\n".join(lines) + "\n"


def write_file_text(idx):
    return "\n".join(
        f"written {idx:02d} payload line {k} " + "x" * 40 for k in range(200)
    ) + "\n"


def tree_file_text(d, n, ext):
    lines = [f"tree {d} {n} {ext}"]
    for k in range(38):
        lines.append(f"filler {k} text {k * 13 % 500}")
    if ext == "txt":
        lines.insert(5, f"needle_{n} alpha")
        lines.insert(20, f"needle_{n + 1000} beta")
    return "\n".join(lines) + "\n"  # exactly 2 needle hits per .txt file


def gen_fixture(root):
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "big.txt"), "w", encoding="utf-8", newline="\n") as fh:
        for i in range(1, BIG_LINES + 1):
            fh.write(big_line(i) + "\n")
    pristine = os.path.join(root, "pristine50")
    os.makedirs(pristine, exist_ok=True)
    for i in range(N_WORK):
        with open(os.path.join(pristine, f"f{i:02d}.txt"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(work_file_text(i))
    tree = os.path.join(root, "tree")
    for d in range(TREE_DIRS):
        sub = os.path.join(tree, f"sub{d:02d}")
        os.makedirs(sub, exist_ok=True)
        for n in range(TREE_PER_DIR):
            ext = EXTS[n % len(EXTS)]
            with open(os.path.join(sub, f"f{n:03d}.{ext}"), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(tree_file_text(d, n, ext))
    print(f"fixture generated under {root}")
    return 0


# ---------------------------------------------------------------- helpers
def reset_work(root):
    pristine = os.path.join(root, "pristine50")
    work = os.path.join(root, "work50")
    if os.path.isdir(work):
        shutil.rmtree(work)
    shutil.copytree(pristine, work)
    return work


def run(argv):
    # CREATE_NO_WINDOW (win32): keep the wrapper's whole tree console-free.
    # Strobe's A/B runner refuses runs whose tree still holds a conhost.exe
    # at exit (RunIncomplete); a windowless spawn never creates one.
    # stash flag via getattr: module may not exist in stub type checkers.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.run(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        creationflags=flags,
    )


def write_payload(root, cat, payload):
    path = os.path.join(root, f"_payload_{cat}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return os.path.relpath(path)


def work_path(work, i):
    return os.path.join(work, f"f{i:02d}.txt")


def read_text(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------- categories
def cat_read(root, wrap):
    big = os.path.relpath(os.path.join(root, "big.txt"))
    p = run(wrap + ["read", big, "--head=100"])
    if p.returncode != 0:
        return fail(f"read rc={p.returncode}: {p.stderr.strip()[:300]}")
    lines = p.stdout.splitlines()
    if len(lines) != 100:
        return fail(f"read lines={len(lines)} want 100")
    if not lines[0].startswith("line_000001") or not lines[-1].startswith("line_000100"):
        return fail(f"read boundary lines wrong: {lines[0][:40]!r} .. {lines[-1][:40]!r}")
    return 0


def cat_write(root, wrap):
    work = reset_work(root)
    ops = [
        {"op": "write", "path": os.path.abspath(work_path(work, i)), "text": write_file_text(i)}
        for i in range(N_WORK)
    ]
    payload = write_payload(root, "write", {"mode": "sequential", "ops": ops})
    p = run(wrap + ["batch", "--ops", payload, "--no-backup", "--no-fsync"])
    if p.returncode != 0:
        return fail(f"write rc={p.returncode}: {p.stderr.strip()[:300]}")
    for i in (0, 25, 49):
        if read_text(work_path(work, i)) != write_file_text(i):
            return fail(f"write content mismatch f{i:02d}.txt")
    n_files = len([f for f in os.listdir(work) if not f.endswith(".pre-edit.bak")])
    if n_files != N_WORK:
        return fail(f"write file count {n_files} want {N_WORK}")
    return 0


def cat_edit(root, wrap):
    work = reset_work(root)
    ops = [
        {"op": "replace", "path": os.path.abspath(work_path(work, i)),
         "old": "TOKEN_OLD", "new": "TOKEN_NEW", "count": "any"}
        for i in range(N_WORK)
    ]
    payload = write_payload(root, "edit", {"mode": "sequential", "ops": ops})
    p = run(wrap + ["batch", "--ops", payload, "--no-backup", "--no-fsync"])
    if p.returncode != 0:
        return fail(f"edit rc={p.returncode}: {p.stderr.strip()[:300]}")
    for i in range(N_WORK):
        text = read_text(work_path(work, i))
        if "TOKEN_NEW" not in text or "TOKEN_OLD" in text:
            return fail(f"edit token state wrong f{i:02d}.txt")
    return 0


def cat_regex_grep(root, wrap):
    tree = os.path.join(root, "tree")
    files = []
    txt_count = 0
    for dirpath, dirnames, filenames in os.walk(tree):
        dirnames.sort()
        for fn in sorted(filenames):
            if fn.endswith(".txt"):
                txt_count += 1
            files.append(os.path.relpath(os.path.join(dirpath, fn)))
    files.sort()
    # --max=100000 on both sides: the old baseline treats --max=0 as a
    # zero cap (no hits), the optimized build treats 0 as unlimited.
    # A large finite cap is identical and effectively uncapped here.
    p = run(wrap + ["grep", "--max=100000", GREP_PATTERN] + files)
    if p.returncode != 0:
        return fail(f"regex_grep rc={p.returncode}: {p.stderr.strip()[:300]}")
    got = len([ln for ln in p.stdout.splitlines() if ln.strip()])
    want = 2 * txt_count
    if got != want:
        return fail(f"regex_grep matches={got} want {want}")
    return 0


def cat_regex_replace(root, wrap):
    work = reset_work(root)
    if any("baseline_regex" in a for a in wrap):
        p = run(wrap + ["--dir", work, "--pattern", REGEX_PATTERN, "--repl", REGEX_REPL])
    else:
        ops = [
            {"op": "regex", "path": os.path.abspath(work_path(work, i)),
             "pattern": REGEX_PATTERN, "new": REGEX_REPL, "count": "any"}
            for i in range(N_WORK)
        ]
        payload = write_payload(root, "regex_replace", {"mode": "sequential", "ops": ops})
        p = run(wrap + ["batch", "--ops", payload, "--no-backup", "--no-fsync"])
    if p.returncode != 0:
        return fail(f"regex_replace rc={p.returncode}: {p.stderr.strip()[:300]}")
    for i in range(N_WORK):
        text = read_text(work_path(work, i))
        if "ITEM_" not in text or re.search(r"item_[0-9]+", text):
            return fail(f"regex_replace state wrong f{i:02d}.txt")
    return 0


def cat_glob(root, wrap):
    tree = os.path.join(root, "tree")
    want = 0
    for _dirpath, _dirnames, filenames in os.walk(tree):
        want += sum(1 for fn in filenames if fn.endswith(".txt"))
    if any("baseline_glob" in a for a in wrap):
        p = run(wrap + ["--root", tree, "**/*.txt"])
    else:
        p = run(wrap + ["glob", "--root", tree, "**/*.txt"])
    if p.returncode != 0:
        return fail(f"glob rc={p.returncode}: {p.stderr.strip()[:300]}")
    got = len([ln for ln in p.stdout.splitlines() if ln.strip()])
    if got != want:
        return fail(f"glob count={got} want {want}")
    return 0


DISPATCH = {
    "read": cat_read,
    "write": cat_write,
    "edit": cat_edit,
    "regex_grep": cat_regex_grep,
    "regex_replace": cat_regex_replace,
    "glob": cat_glob,
}


def main(argv):
    if argv[:1] == ["--gen-fixture"]:
        return gen_fixture(fixture_root())
    if len(argv) < 3 or argv[1] != "--" or argv[0] not in DISPATCH:
        print("usage: bench_driver.py <category> -- <wrapper argv...>", file=sys.stderr)
        print(f"categories: {' | '.join(CATS)}", file=sys.stderr)
        return 2
    cat, wrap = argv[0], argv[2:]
    if not wrap:
        return fail("empty wrapper argv")
    rc = DISPATCH[cat](fixture_root(), wrap)
    if rc == 0:
        print(f"bench_driver OK {cat}")
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
