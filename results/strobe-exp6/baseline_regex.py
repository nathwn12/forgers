#!/usr/bin/env python3
"""Naive stdlib regex-replace baseline for strobe exp6 category C5.

The old Python baseline (results/edit.py.before-pyopt) has no regex op,
so this script is the documented naive-baseline equivalent: plain
sorted os.walk, read each .txt file, re.subn, write back in place.
No atomic writes, no backups, no guards -- intentionally naive.

Usage:
  python baseline_regex.py --dir DIR --pattern PATTERN --repl REPL
Prints the total replacement count. Exit 0 on success, 1 on error.
"""
import argparse
import os
import re
import sys


def main():
    ap = argparse.ArgumentParser(description="naive batch regex-replace")
    ap.add_argument("--dir", required=True)
    ap.add_argument("--pattern", required=True)
    ap.add_argument("--repl", required=True)
    args = ap.parse_args()
    try:
        rx = re.compile(args.pattern)
        total = 0
        for dirpath, dirnames, filenames in os.walk(args.dir):
            dirnames.sort()
            for fn in sorted(filenames):
                if not fn.endswith(".txt"):
                    continue
                path = os.path.join(dirpath, fn)
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
                new, n = rx.subn(args.repl, text)
                if n:
                    with open(path, "w", encoding="utf-8", newline="") as fh:
                        fh.write(new)
                    total += n
    except (OSError, re.error) as e:
        print(f"baseline_regex FAIL: {e}", file=sys.stderr)
        return 1
    print(f"baseline_regex replacements={total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
