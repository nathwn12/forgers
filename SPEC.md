# edit-gauntlet SPEC (frozen, all contenders build exactly this)

One tool, four implementations: Rust (editrs.exe), Go (editgo.exe), Blood
(editblood.exe), Python (edit.py). Same commands, same semantics, same
guards. Rust (editrs.exe) is the default read/write wrapper; Python
(edit.py) is the fallback when no compiler is handy. Go and Blood stay
available and implement the same contract. The command contract below is
unchanged by the default switch; see README Benchmarks and
results/default-summary.md for the measured evidence.

## Default engine

- Default: Rust (rust/target/x86_64-pc-windows-gnu/release/editrs.exe), built
  from rust/src/main.rs with `cargo build --release --target
  x86_64-pc-windows-gnu` in rust/. Highest overall speed in the 2026-12-26
  hunt-final bench: 9.80 ms geomean, 634.9 ms total, 16 of 29 category wins
  (Blood 10.79 / 656.1 / 10, Go 12.13 / 696.1 / 2, Python 31.48 / 1850.4 / 1).
- Fallback: Python (python/edit.py), stdlib only, no build step.
- Available: Go (editgo.exe) and Blood (editblood.exe), same commands and
  guards. scripts/build-blood.ps1 rebuilds Blood into a scratch output and
  runs the smoke suite; it refuses to overwrite blood/editblood.exe.
- Engine precedence: run rust editrs.exe by default; fall back to
  python/edit.py when the Rust binary is unavailable or cannot run on the
  host; Go and Blood remain supported alternatives.
- Notes below that describe Rust as the default engine record the state at
  those measurement dates; this section is the current default.

## Global rules (all contenders)
- Output is always UTF-8 WITHOUT BOM. Reading strips a BOM if present.
- Preserve per-file newline style (CRLF if the file uses CRLF, else LF; new files LF).
- Writes are atomic: temp file in the same directory + rename over target.
  No temp leftovers on success or failure.
- Backup: before overwriting an existing file, copy it to <file>.pre-edit.bak
  unless the op sets backup:false.
- JSON targets are parse-checked in memory before any write.
- Count guard: --count accepts N (exact), >=N, or any. Default exact 1.
- Hash guard: --hash=<prefix> refuses when the file sha256 does not start with it.
- Any guard failure: exit nonzero, target byte-identical, error names the op index.
- Binary guard: read/grep skip or refuse files containing NUL in the first 8KB
  (read refuses with an error; grep skips silently).

## Commands
1. replace FILE OLD NEW [--count=SPEC] [--hash=PREFIX] [--dry-run] [--no-backup] [--no-fsync]
2. set FILE KEY VALUE [--type=auto|str|int|bool|float] [--hash=PREFIX] [--no-backup]
   KEY is a dotted path; missing objects are created. auto: true/false->bool,
   integer->int, float->float, null->null, else string.
2b. toml-set FILE KEY VALUE [--type=...] / env-set FILE KEY VALUE [--type=...]
   Existing file required. Surgical value-span replace when the key exists
   (spacing, comments, and for env the `export ` prefix preserved); missing
   TOML keys are created in their section (new section appended at EOF),
   missing env keys append at EOF. TOML null and [[array]] targets refuse
   rc2; env values containing newlines refuse rc2 (v4, below).
2c. delete FILE [--no-backup] [--hash=PREFIX] / rename FROM TO [--hash=PREFIX]
   delete moves the original to FILE.pre-edit.bak unless --no-backup.
   rename creates parent dirs and refuses rc2 onto an existing target.
3. batch --ops FILE-or-dash
   Stdin (or file) JSON payload:
   {"mode":"sequential"|"parallel","dry_run":bool,"ops":[
     {"op":"replace","path":P,"old":S,"new":S,"count":"1","hash":null,"backup":bool,"sync":bool},
     {"op":"json-set","path":P,"key":"a.b","value":V,"type":"auto"},
     {"op":"write","path":P,"text":S},
     {"op":"append","path":P,"text":S},
     {"op":"toml-set","path":P,"key":"a.b","value":V,"type":"auto"},
     {"op":"env-set","path":P,"key":"KEY","value":S},
     {"op":"delete","path":P},
     {"op":"rename","path":P,"to":P2}]}
   Validate EVERY op in memory first (per file, ops applied in order;
   replace/json-set/write/append semantics as above). If any op fails, write
   NOTHING and exit nonzero naming the failing op index. Otherwise write each
   touched file atomically (parallel: concurrently across files).
   Stdout: a unified diff per changed file (--- path / +++ path / @@ hunks),
   also in dry_run (dry_run writes nothing).
4. read FILE [--head=N | --tail=N | --lines=A-B]   (1-based inclusive)
5. grep PATTERN FILE... [-i] [--max=N]             (path:line:text; exit 1 if no matches)
6. hash FILE...                                     (<sha256>  <path> per line)
7. check FILE...  (per file: bytes, bom=<bool>, nl=CRLF|LF, json=ok|INVALID|-, sha256=<12>)
   Exit 1 if any file has a BOM or invalid JSON.
8. serve: JSONL on stdin/stdout. One request JSON per line:
   {"id":N,"op":"ping|echo|replace|json-set|write|append|read|grep|hash|check|run", ...fields,
    "async":true|false}
   Fields mirror the CLI ops (file/path, old, new, count, text, key, value, type,
   pattern, files, head/tail/lines, argv[] or cmd, timeout, input).
   run: argv array preferred; cmd string via PowerShell on Windows. stdin is
   DEVNULL unless "input" is given (never inherit serve stdin).
   Response per request: {"id":N,"ok":true,"out":"...","ms":X} or
   {"id":N,"ok":false,"error":"...","ms":X}. async:true runs in a pool and may
   answer out of order (id correlates). ping -> out "pong".

## Concurrency (v7, all engines)
- Every mutating operation (CLI replace/regex/set/toml-set/env-set/json-set/
  delete/rename, batch, serve mutating ops) takes an OS-released per-target
  lock keyed by the sha256 of the absolute target path (sidecar file under
  %TEMP%\forgers-locks; Windows LockFileEx byte lock; Blood falls back to
  exclusive-create with PID liveness when no OS lock is available).
- Two processes editing the same file serialize: disjoint edits both apply,
  and a count/hash guard that no longer matches fails rc 2 instead of
  silently overwriting. Batch locks touched paths in sorted order (no
  deadlock). A killed process releases its lock; the next run proceeds
  immediately.
- Read-only ops (read/grep/hash/check) do not lock.

## Notes per language
- Python: single file edit.py, stdlib only, run as `python edit.py ...`.
- Go: single main package, stdlib only, `go build -o editgo.exe .`
  Go binary: go.exe from a Go 1.27+ install (prepend its bin directory to PATH).
- Rust: cargo, deps serde + serde_json only,
  `cargo build --release --target x86_64-pc-windows-gnu` (MSVC linker absent;
  GNU target + mingw gcc/ld present). Binary name editrs.

## Smoke each builder must run before reporting
- replace on a scratch file (count guard pass + fail leaves file unchanged)
- batch via stdin: 2 ops across 2 files, diff output shown, then a bad-count
  payload proving nothing was written
- serve: ping -> pong
Report: build command + output, smoke outputs verbatim, exact binary/script path.

## Encoding and token extension (v2, all contenders)

- Sniff order: UTF-16LE/BE BOM, then UTF-8 BOM, then strict UTF-8, then Latin-1 (only when UTF-8 decode fails and no NUL in the first 8KB; NUL means binary). UTF-16 round-trips with its BOM preserved; UTF-8 is written without BOM; Latin-1 is byte-preserving with a strict encode error for characters above U+00FF.
- Binary guard: NUL in the first 8KB (non-UTF-16) or U+0000 in decoded UTF-16 text. read and mutating ops refuse; grep skips.
- check: bom=true for any BOM; json=- for Latin-1 and binary tiers; never decode-errors.
- Line elision (read/grep output only): lines over 200 chars emit the first 200 plus a ...[+N chars] marker; opt out with --full (CLI) or full:true (serve). Disk bytes never change.
- Grep cap: default 200 matches (CLI note on stderr, serve suffix in out); --max=0 unlimited.
- Serve read stub: identical re-read in one session returns UNCHANGED sha256:<12> bytes:<n> lines:<m>; full:true bypasses.
- strip-bom: any BOM becomes UTF-8 without BOM.

## Git compatibility (v3, shipped)

- Batch diffs are `git apply`-clean for LF files (verified with `git apply --check` in temp repos); diff content lines over 200 chars elide to the first 200 plus a ...[+N chars] marker - opt out with payload full:true or CLI batch --full for a fully applyable diff. CRLF/no-newline diff shape shipped in v4 below.
- json-set is surgical when the key path exists: only the value span is replaced, preserving formatting, spacing, key order, and trailing-newline absence (lockfile-friendly). Missing paths keep the structured-rewrite fallback.
- Writes through symlinks land on the resolved target (temp + rename in the target directory, backup beside the target); dangling symlinks error cleanly and stay untouched.
- Known limits at v3 (all shipped in v4 below): CRLF-file diffs and no-trailing-newline diffs not yet `git apply`-clean in all builds, JSONC/TOML/.env had no structured set op yet (text ops worked), and there were no delete/rename ops yet.

## Round-4 parity (v4, shipped)

Verified lead-side per wrapper: headline probe (CRLF/no-NL apply byte-exact, JSONC/TOML/env set, delete/rename, hardlink, regex) + 4-wrapper diff matrix + gauntlet A1-A9 36/36.

- CRLF diffs: terminators follow the file newline (Python/Rust/Go all-CRLF; Blood keeps LF headers with CR retained on CRLF content lines, git's own shape). `git apply --check` rc0 in `core.autocrlf=false` repos and applied bytes stay CRLF-exact. LF diffs unchanged (no CR bytes).
- No-trailing-newline diffs: `\ No newline at end of file` after the `-`/`+` lines for a last-line change, after the final context line for an earlier-line change, and for trailing-NL-only changes; all apply rc0 with exact result bytes. A final unterminated content line in a CRLF patch takes an LF separator before the marker (git-native; all-CRLF there fails apply).
- Modify diff headers are bare `--- path` / `+++ path` (apply cleanly by default and with `-p0`). Delete/rename diffs use `--- a/<path>` / `+++ b/<path>` (with `/dev/null` on the absent side) so plain `git apply` works; `-p0` is intentionally not supported for those two kinds.
- JSONC: json-set on an existing key is surgical via a comment-masked span replace (`//` and `/* */` comments, trailing commas, and spacing byte-identical outside the value span). Creation in a JSONC file errors rc2 (comments would be lost), file untouched. Strict JSON behavior unchanged (surgical existing key, structured creation fallback).
- toml-set / env-set (CLI, batch, serve): value-span replace preserves alignment spacing, trailing comments, and the `export ` prefix; create-in-section / append-at-EOF for missing keys; TOML null rc2 (no TOML representation), `[[array]]` target rc2, env newline value rc2 - all with the file untouched. Hash guards apply.
- delete / rename (CLI, batch, serve): delete backs up to `<path>.pre-edit.bak` unless `--no-backup`; rename creates parents, refuses rc2 onto an existing destination (source and destination untouched); wrong-hash delete/rename refuses rc2. Symlink delete removes only the link; symlink rename moves the link. A parallel batch containing delete/rename executes sequentially in op order. `diff:false` suppresses delete/rename diff output like other ops.
- Hardlink-aware writes: when the resolved target has nlink > 1, writes happen in place (same inode; every linked name sees the new bytes; nlink preserved) instead of temp+rename. Backup still lands beside the target. Applies after symlink resolution.
- Regex parity: Python is the full-regex oracle (backreferences `\1`-`\9` match; `\k<name>` translated to `(?P=name)` outside character classes). Rust hand engine: backreferences (`\1`, `\k<n>`) refuse clean rc2 `unsupported regex construct: backreference`; lookahead/lookbehind supported with true semantics. Go (RE2) and Blood (RE2 subset): backreferences and lookahead refuse clean rc2 naming the construct. grep on invalid-UTF-16 files skips them (rc1 alone, rc0 when another file matches) in all builds.
- Blood phase-3.5 perf (shipped build: `blood build editblood.main -o editblood.exe --release --opt 3 --lto thin`): serve round-trip fixed by replacing the 2ms `recv_timeout` polling leader with inline sync handling + blocking channel recv - in-process ping p50 2.54ms -> 0.022ms; lead-measured client ping ~0.05ms (Rust parity), sequential serve replaces ~1.9x faster than pre-fix Blood (gauntlet T5 199.42ms -> 57.30ms), backup no longer re-reads the file from disk. Spawn/cold unchanged (~8.6-9.5ms, runtime-startup bound). Blood write sync path is the durable staged write (temp + fsync + rename); on Windows dir-sync is a no-op and Ordered==Stable, so no double-sync cost.
- Known limits at v4: Blood spawn remains runtime-bound behind Rust/Go; Blood `run` exit codes wrap at u8 and `--help` exits 2; Blood float rendering may differ in extremes; YAML has no structured set op in any build (text ops work); TOML `[[array]]` key targets unsupported in all builds.

## Phase-5 Blood perf + lead re-race (v5, measured 2026-12-25)

- Phase-5 Blood changes: grep literal fast path, detached `spawn_io` for run-op, single-lstat write path, mkdirs fast-check, single-pass replace, serve ping fast path. Rejected after measurement: lazy PoolTasks, PGO, `--opt z`, `--lto full`, sequential S4.
- Lead verification (fresh gauntlet A1-A9 9/9 for all four + quiet sequential race, `results/speed-race.json`, errors=0): Rust wins 7/10 — S1 spawn 7.265 vs Blood 8.935, S2 cold-single 6.105 vs 8.436, S3 batch-seq-diff 6.111 vs 8.492, S4 batch-parallel 24.581 vs 33.036, S5 batch-seq-nodiff 6.364 vs 9.107, S7 daemon-hash 4.172 vs 4.573, S10 ping p50 0.059 vs 0.065. Blood wins S9 cold grep outright (10.921 ms; blood-old baseline 148.863, a 13.6x gain; Rust 98.421) and beats Rust on S6 daemon replaces (22.703 vs 23.272; Go wins the category at 21.212) and S8 daemon run-op (165.808 vs 168.534; Python wins at 160.262). Blood vs its own pre-fix baseline: S6 4.58x, S7 16.3x, S8 1.52x, S10 39.3x.
- The phase-5 builder's sweep claim did not reproduce: its Blood medians mostly matched the lead re-race (S3 8.544 claimed vs 8.492 measured; S9 10.882 vs 10.921; S6 22.901 vs 22.703), but its Rust comparators (spawn 6.614, cold-single 8.401) did not hold under a quiet sequential re-race (7.265 / 6.105). Verdict: no sweep. Rust remained the default engine and Python the fallback at that time (the default is Rust again after the 2026-12-26 hunt-final sweep; see Default engine at the top); the installed default binary was unchanged by that wave.
- Phase-6 flag probe (lead re-measured 2026-12-25, quiet sequential spawn medians x15, same window): current `--opt 3 --lto thin` 6.843–6.924 ms (1,264,128 B); `--opt z --lto thin` 7.382 ms (971,776 B); `--opt s --lto thin` 7.314 ms (986,112 B); `--opt 3 --lto full` 6.937 ms (1,238,528 B); Rust comparator 4.879 ms. Smaller binaries spawn slower; LTO-full is a tie within noise. No flag variant is adopted — the spawn/cold gap is runtime-startup bound, not codegen bound. Cold-single Blood work itself (cold minus spawn ~1.3 ms) is already at or below Rust's (~1.6 ms); the entire cold gap is startup.

## Expansion v6 (glob, directory grep, regex)

- `glob PATTERN... [--root=DIR]` (root default `.`) prints matching files, one per line, sorted ascending and deduplicated. A relative pattern matches files under the root and prints root-relative paths with forward slashes; an absolute pattern matches the tree at its non-glob prefix and prints absolute paths. Matching runs per path segment against the root-relative path: `**` spans any number of segments including zero, while `*`, `?`, and `[...]` (with `[!...]` negation) apply within a single segment. Matching is case-insensitive, files only, and `.git` directories are always skipped. No match exits 1 with empty stdout.
- `grep PATTERN PATH... [-i] [--max=N] [--glob=PATTERN]` recurses into any PATH that is a directory, visiting its files in sorted order (`.git` skipped, binary files skipped per the v2 guard, unreadable files skipped). `--glob` keeps only walked files whose name or walked-root-relative path matches the pattern under case-insensitive fnmatch. Explicit file arguments, the output shape, exit codes, and the default 200-match cap are unchanged from v2.
- `regex FILE PATTERN REPL [--count=SPEC] [--hash=PREFIX] [--dry-run] [--no-backup] [--no-fsync]` replaces regex matches instead of a literal string. `--count` counts replacements (default exact 1; `>=N` and `any` as in v1). The replacement supports `\1`..`\9` group references, `\g<name>` named references, and `\\` for a literal backslash; in the pattern, `\k<name>` backreferences are translated where the engine allows (Python oracle precedent from v4). Guards, atomic write, backup, and the newline, BOM, UTF-16, and Latin-1 rules are exactly those of `replace`, and `--dry-run` prints the standard unified diff and writes nothing. A construct the engine cannot handle refuses with exit 2, stderr naming it as `unsupported regex construct: NAME`, and the file untouched; there is never a silent literal fallback.
- Batch gains a mutating `regex` op, `{"op":"regex","path":P,"pattern":S,"new":S,"count":"1","hash":null,"backup":bool,"sync":bool}`, validated like every other op: every regex compiles during the validation phase, so any failure writes nothing and names the failing op index. `glob` and `grep` are not batch ops, and the batch op set stays mutating-only as before.
- Serve gains `glob` (fields `patterns[]`, also accepting `pattern`, plus `root`; `out` is the matching paths joined by newline, empty when none) and `regex` (fields mirroring the CLI: `path` or `file`, `pattern`, `new`, `count`, `hash`, `backup`, `sync`, `dry_run`). Serve `grep` gains an optional `glob` field, and its `files[]` may include directories, which walk as in the CLI.
- `read`, `write`, `replace`, `set`, `toml-set`, `env-set`, `delete`, `rename`, `hash`, `check`, and `strip-bom` are unchanged in v6.

Engine limits (python): full regex incl backreferences and lookahead; REPL group refs supported.
Engine limits (go): RE2 — PATTERN backreferences (\1-\9, \k<name>, (?P=name)), lookahead/lookbehind ((?= (?! (?<= (?<!) and atomic groups (?> refuse rc2 "unsupported regex construct: NAME"; REPL group refs \1-\9, \g<name>, \g<N>, \\ supported via manual expansion (no RE2 dollar syntax).
Engine limits (rust): hand engine — PATTERN backreferences (\1-\9, \k<name>, (?P=name)), atomic groups (?> and possessive quantifiers refuse rc2 "unsupported regex construct: NAME"; lookahead/lookbehind supported; REPL group refs \1-\9, \g<name>, \g<N>, \\ supported via capture-tracking expansion.
Engine limits (blood): RE2 subset (capture-tracking VM) — PATTERN backreferences (\1-\9, \k<name>, (?P=name)), lookahead/lookbehind ((?= (?! (?<= (?<!), atomic groups (?> and possessive quantifiers refuse rc2 "unsupported regex construct: NAME"; REPL group refs \1-\9, \g<name>, \g<N>, \\ supported via capture-tracking expansion; lazy quantifiers honored.

## Flag-collision fix (v6.1)

- Separator: the first standalone `--` token ends flag parsing for every subcommand; every later token is a positional value taken verbatim, even when it starts with a dash.
- Fixed-arity commands (`write`, `append`, `replace`, `regex`, `set`/`json-set`, `toml-set`, `env-set`, `delete`, `rename`, `read`, `strip-bom`, `batch`): arguments are parsed left to right, and while any required positional slot is still unfilled, a token starting with `-` that is not a known flag for that subcommand (the exact known set, including `--name=value` forms and known short flags) is consumed as the next positional literal. Known flags still parse as flags anywhere they parsed before this fix, so existing invocations are unchanged.
- Strict tail: once the required positionals are filled, an unknown dash token fails with exit 2 naming the unknown flag and leaves every file untouched. A missing required positional also fails with exit 2, and extra positionals beyond the fixed arity fail with exit 2.
- Variadic commands (`grep`, `glob`, `hash`, `check`): dash-leading values require the `--` separator; before `--`, an unknown dash token fails with exit 2 as before, while known flags (`grep -i`, `--glob`, `--max`, `--root`, and the rest) still parse anywhere before `--`. For `grep`, PATTERN is a fixed first slot, so the arity-literal rule above applies to PATTERN only and the FILE tail follows this variadic rule.
- A single `-` token keeps its existing meaning for each command (for example `batch` with `-` as the ops source still reads the payload from stdin).
- `--help` behavior is unchanged in this wave.

## Batch --no-backup/--no-fsync fix (v6.2 opt wave)

The Rust batch command previously rejected the `--no-backup --no-fsync` flag pair (the first unknown flag filled the batch positional slot and the second failed with unknown flag, exit 2) and ignored backup suppression at the CLI level entirely, so batch runs always wrote `.pre-edit.bak` files unless every op carried `backup:false`; `--no-fsync` had therefore been dropped from the shared strobe driver for the Rust measurements in the v6 evidence above. Batch now accepts both flags alongside `--dry-run`, `--no-diff`, and `--full`, and honors them exactly like the other wrappers: effective backup is the per-op `backup` setting ANDed with not-`--no-backup` (including delete actions, which keep their backup by default), and effective sync is the per-op `sync` setting ANDed with not-`--no-fsync`, applied uniformly in sequential and parallel execution, so a batch invoked with `--no-backup --no-fsync` writes no backup files and performs no fsyncs while the no-flag form keeps the exact original backup bytes.

## Strobe benchmarks (v6 ops)

On 2026-12-25 each wrapper was measured against a baseline with strobe's paired A/B runner (`cpu.work` as the primary metric, `--pairs auto`, one retry at `--pairs 20` where strobe first refused). Pairs alternate fresh cold spawns of base and head through the same driver, so reset, payload, and assert overhead is identical on both sides and only the wrapper's own work differs. Read, write, edit, and regex-grep were baselined against the pre-optimization Python build (`results/edit.py.before-pyopt`), which has no regex or glob operation; regex-replace and glob were baselined against the naive stdlib shims shipped beside the evidence (`results/strobe-exp6/baseline_regex.py`, `results/strobe-exp6/baseline_glob.py`). Identical flags were passed on both sides within each wrapper run. One deviation is recorded in the evidence: Rust's batch parser rejects the `--no-backup --no-fsync` pair, so `--no-fsync` was dropped on both sides for the Rust run (and Blood inherited the dropped flag), making cross-wrapper batch margins not strictly comparable. Where strobe refused a category — Background interference, or RunIncomplete for Rust write, whose batch always writes backup files — the JSON records the category as refused with no verdict, margin, or confidence interval, and no winner is claimed. The per-wrapper evidence is `results/strobe-exp6/python.json`, `go.json`, `rust.json`, and `blood.json`; the summary table is in README's Expansion (v6) section.

## Optimization wave note

In the 2026-12-25 optimization wave each wrapper was tuned in place with streaming windowed reads, a stat-keyed serve cache, a literal grep scan, and write-path trims, then re-measured against the old cold Python baseline in the same session, with strobe paired A/B runs recorded per wrapper in `results/strobe-opt/`. The multiples that remain measurable are bounded by named physical floors rather than wrapper code: process creation and runtime or interpreter startup on cold paths, the guard and window bytes on windowed reads, first-touch open/read plus temp-write, close, and rename on batch and serve writes, and the serve pipe round-trip, while serve cache-miss reads still hash the whole file because the UNCHANGED stub must name its sha256. The Rust batch `--no-backup`/`--no-fsync` flag fix from this wave is already recorded in the v6.2 section above and is not repeated here.

## Blood challenge note

In the 2026-12-25 Blood challenge wave only `blood/main.blood` changed (the package file gained no dependencies, so Blood stays stdlib-only and single-file), and the evidence is `results/blood-challenge/blood.json`. The levers applied were a windowed serve-read miss path that hashes the whole file, counts lines by a merged byte scan, and decodes only the requested window — with every other encoding tier or doubt falling back to the unchanged whole-file read — together with in-place serve-cache updates guarded against rebuilding when the path is absent, a stable merge sort for glob results over precomputed relative paths, a literal-prefix prefilter that restricts regex candidate starts in both the search and capture paths, a candidate-capture buffer allocated once and reset per start, replacement literals precomputed once instead of per match, and a single-pass line count plus a library byte search for the NUL sniff. A byte-segmented regex-grep variant was measured slower cold and reverted, and a library regex matcher swap was not taken because it would break the stdlib-only constraint. The remaining costs are named floors rather than wrapper overhead: bare process spawn dominates the cold categories (Blood 7.354 ms this session against Rust's 5.796 ms, with the actual check or windowed-read work under a millisecond over bare), batch and serve writes still pay one spawn amortized over the batch plus per-file first-touch open and read and the temp-write, close, and rename of the atomic write, serve replace on freshly regenerated large files is dominated by that same first-touch cost every wrapper pays, serve read misses still pay the whole-file hash the UNCHANGED stub requires plus the byte-scan passes over the file, and regex grep still decodes and splits per line before the per-line VM search where Go's RE2 scans raw bytes.

## Hail-mary sweep note

In the 2026-12-25 hail-mary wave every wrapper was tuned in place against a new 29-category warm-fixture bench (`results/hailmary/bench.py`; `baseline.json` before, `after.json` after, identical sequential protocol, errors 0), with correctness held by the gauntlet and a 55-case per-wrapper parity oracle (`results/hailmary/parity.py`, goldens in `parity-golden.json` — an optimization must not drift any wrapper from its golden behavior, including where engines legitimately diverge). Protocol correction: the speed-race regen-per-run fixtures measure first-touch OS filter scan on this host (~170 ms per 1.9MB freshly written corpus in a pure-Python read, identical for every contender), so hail-mary fixtures are warm-read by the harness before timing; `results/speed-race.json` is retained as the historical pre-hail-mary run. Rust gained a regex-grep literal-prefix prefilter over the decoded text (bigfile regex-grep 701.257 ms → 15.888 ms), regex-replace match-start prefix candidates plus Rc-shared capture state, BCrypt SHA-256 via dynamic load with the hand implementation as fallback (output verified byte-identical against hashlib), serve read-miss pass elimination (51.214 ms → 12.000 ms) including a corrected UNCHANGED-stub total line count, precompiled glob segment matchers (serve glob 31.301 ms → 2.947 ms), a waiter-thread serve run-op replacing the 5 ms poll loop, and removal of a discarded full encode on cold replace/regex. Go gained whole-content bytes.Index literal grep and a LiteralPrefix regex prefilter gated to the plain UTF-8 tier with an exotic-break fallback (literal bigfile 51.860 ms → 19.598 ms), a chunked mid-window stream reader, a serve read-miss derived from the raw bytes already read (57.135 ms → 15.119 ms), and batch encode/Abs trims; a GOGC A/B measured flat and was not coded. Blood gained a bounded \r search in the stream reader and literal grep (cold read-mid 35.561 ms → 11.679 ms), cap early-exits, a whole-content literal-prefix regex-grep scan (77.763 ms → 14.482 ms, category best), single-sniff decode, and serve-regex prefix/name hoists. Python gained single-decode sniffing, bytes literal/regex grep behind ASCII/tier/anchor gates with per-line oracle fallbacks (the exotic-break gate is one bytes.translate pass, deliberately not a regex import on cold paths), chunked windowed reads retaining only window chunks, glob segment precompilation with prefix-carrying walks, and single-pass regex subn; its fused serve-meta window was measured no-net-win once gate counts were priced in and reverted. Python interpreter startup was excluded from this wave by owner direction. Category wins after the wave: Rust 17, Go 6, Blood 6, Python 0 of 29 (Python steady-state work improved 1.3×–2.9×). Remaining named floors: process spawn on cold categories, per-file temp-write/close/rename in batch50 (~1.3 ms per write), spec-default sync on serve replaces, and whole-file SHA-256 on serve read misses. Known unoptimized surfaces left as-is: Blood batch dry-run diff emission on huge files, Python unified_diff without prefix/suffix trim on huge batch diffs, and Rust serve-regex on dense-match files. Strobe paired A/B was not rerun (the retained strobe build expects a TypeScript bench harness not in the repo); before/after medians use the identical protocol.
