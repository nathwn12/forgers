#!/usr/bin/env python3
"""Naive stdlib glob baseline for strobe exp6 category C6.

The old Python baseline (results/edit.py.before-pyopt) has no glob op,
so this script is the documented naive-baseline equivalent: plain
sorted os.walk under --root, fnmatch on the root-relative posix path
(plus the pattern with any leading "**/" stripped). Sorted matches,
one per line, on stdout. Exit 0 when at least one path matches, else 1.

Usage:
  python baseline_glob.py --root ROOT PATTERN...
"""
import argparse
import fnmatch
import os
import sys


def main():
    ap = argparse.ArgumentParser(description="naive glob walk")
    ap.add_argument("--root", default=".")
    ap.add_argument("patterns", nargs="+")
    args = ap.parse_args()
    try:
        results = set()
        for dirpath, dirnames, filenames in os.walk(args.root):
            dirnames[:] = [d for d in sorted(dirnames) if d != ".git"]
            for fn in sorted(filenames):
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, args.root).replace(os.sep, "/")
                for pat in args.patterns:
                    if fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(rel, pat.replace("**/", "")):
                        results.add(rel)
                        break
    except OSError as e:
        print(f"baseline_glob FAIL: {e}", file=sys.stderr)
        return 1
    if not results:
        return 1
    print("\n".join(sorted(results)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
