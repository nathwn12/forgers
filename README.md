# forgers

Four implementations of one spec for guarded file edits — Rust, Go, Blood, and Python — benchmarked against each other on identical fixtures. Same commands, flags, batch payloads, and diffs in every engine; they differ only in speed. Rust is the default engine: it has the highest overall speed in the 2026-12-26 hunt-final sweep (9.80 ms geomean vs Blood 10.79, Go 12.13, Python 31.48; 16 of 29 category wins). Python is the fallback when no compiler is handy. Go and Blood stay available and documented below. The full contract is [SPEC.md](SPEC.md).

## Quickstart

Rust is the default. Build it once and run it from `rust\`:

```powershell
cd rust
cargo build --release --target x86_64-pc-windows-gnu
Set-Content hello.txt "hello world" -NoNewline
.\target\x86_64-pc-windows-gnu\release\editrs.exe replace hello.txt hello HELLO --count 1
# hello.txt: 1 replacement(s) applied
.\target\x86_64-pc-windows-gnu\release\editrs.exe check hello.txt
# hello.txt: bytes=11 bom=false nl=LF json=- sha256=a6ff7376c7df
```

The other engines take the same commands:

```powershell
cd ..\go
go build -trimpath -ldflags="-s -w" -o editgo.exe .
cd ..\python
python edit.py check ..\rust\hello.txt
cd ..\blood
.\editblood.exe check ..\rust\hello.txt
```

To rebuild Blood from `blood\main.blood`, use the build+smoke script. It writes to a scratch path and refuses to overwrite the checked-in `blood\editblood.exe`:

```powershell
cd ..
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-blood.ps1 -OutFile C:\scratch\editblood.exe
```

The equivalent manual build command, run in `blood\`, is:

```powershell
blood build editblood.main -o editblood.exe --release --opt 3 --lto thin
```

## Defaults

- **Default engine: Rust** — `rust\target\x86_64-pc-windows-gnu\release\editrs.exe`, built from `rust\src\main.rs` with `cargo build --release --target x86_64-pc-windows-gnu` in `rust\`. Fastest overall in the 2026-12-26 `hunt-final` bench: 9.80 ms geomean, 634.9 ms total, 16 of 29 category wins (Blood 10.79 / 656.1 / 10, Go 12.13 / 696.1 / 2, Python 31.48 / 1850.4 / 1).
- **Fallback: Python** — `python\edit.py`, stdlib only, no build step.
- **Also available: Go and Blood** — `go\` (`editgo.exe`) and `blood\` (`editblood.exe`) implement the same contract and stay built and benchmarked.
- **Build + smoke script** — `scripts\build-blood.ps1 [-OutFile <path>] [-SkipSmoke] [-SmokeOnly]` builds `blood\main.blood` into a scratch output (default `S:\artifacts\forgers-blood-20261226\orin\build\editblood.exe`), stages the source outside `blood\` so the compiler cache never lands in the repo, then runs `scripts\smoke-parity.py` against the built binary. It refuses to write over `blood\editblood.exe`.
- **Cross-engine smoke and parity** — `python scripts\smoke-parity.py` runs the SPEC smoke checklist, the `go\smoke`, `python\smoke` and `rust\smoke` fixture files and the v6 operations against all four engines in scratch directories and compares rc, stdout and resulting files. Current results are summarized in [results/default-summary.md](results/default-summary.md).

Concurrent edits are serialized per target file across processes: every mutating op takes an OS-released lock (sidecar under `%TEMP%\forgers-locks`, keyed by the sha256 of the absolute path), so two processes editing the same file never silently lose an update — disjoint edits both land, conflicting guards fail rc 2. A killed process releases its lock immediately.

Batch edits are all-or-nothing: every guard validates in memory first, and any failure writes nothing.

```powershell
cd ..
.\rust\target\x86_64-pc-windows-gnu\release\editrs.exe batch --ops payload.json
```

Save this as `payload.json`:

```json
{
  "dry_run": false,
  "ops": [
    { "op": "replace", "path": "a.txt", "old": "foo", "new": "bar", "count": 1 },
    { "op": "json-set", "path": "cfg.json", "key": "retries", "value": 3 }
  ]
}
```

## Benchmarks

Medians in ms from the hail-mary bench (2026-12-26 `hunt-final`, `results/hailmary/bench.py`: sequential blocks, identical fixtures per contender, content verified every round, errors = 0). Each cell: median · speedup vs Python (Python = 1.00× baseline). Bold wins the category. Fixtures are warm-read by the harness before each timed run - on this host a freshly written file costs ~170 ms extra on its first read (OS filter scan, identical for every contender), which the older regen-per-run race protocol measured instead of the wrappers. Source data: [hunt-final.json](results/hailmary/hunt-final.json); the earlier 2026-12-25 sweep is [baseline.json](results/hailmary/baseline.json) → [after.json](results/hailmary/after.json).

| Category | <img src="https://cdn.jsdelivr.net/gh/devicons/devicon/icons/python/python-original.svg" height="18" alt="Python"> Python | <img src="https://cdn.jsdelivr.net/gh/devicons/devicon/icons/go/go-original.svg" height="18" alt="Go"> Go | <img src="https://cdn.simpleicons.org/rust/F74C00" height="18" alt="Rust"> Rust | ?? Blood |
| --- | ---: | ---: | ---: | ---: |
| Spawn-only (`--help`) | 94.054 · 1.00× | 8.407 · 11.19× | **5.956 · 15.79×** | 7.407 · 12.70× |
| Cold-single replace | 56.955 · 1.00× | 10.852 · 5.25× | **7.576 · 7.52×** | 10.703 · 5.32× |
| Batch24 sequential, diff on | 72.954 · 1.00× | 10.397 · 7.02× | **7.615 · 9.58×** | 10.176 · 7.17× |
| Batch24 parallel, 24 files | 107.456 · 1.00× | 26.935 · 3.99× | **25.969 · 4.14×** | 33.453 · 3.21× |
| Batch24 sequential, diff off | 67.697 · 1.00× | 10.235 · 6.61× | **7.445 · 9.09×** | 9.969 · 6.79× |
| Daemon warm, 24 replaces (total) | 23.066 · 1.00× | 23.104 · 1.00× | 24.298 · 0.95× | **22.673 · 1.02×** |
| Daemon warm, 24 hashes (total) | 9.828 · 1.00× | 4.728 · 2.08× | **4.164 · 2.36×** | 4.446 · 2.21× |
| Daemon run-op, 7 children (total) | 201.403 · 1.00× | 186.850 · 1.08× | 186.069 · 1.08× | **174.017 · 1.16×** |
| Cold grep, 20 files × 2000 lines | 68.268 · 1.00× | 12.517 · 5.45× | **9.680 · 7.05×** | 11.033 · 6.19× |
| Serve ping p50, 200 sequential | 0.060 · 1.00× | **0.042 · 1.43×** | 0.043 · 1.40× | 0.045 · 1.33× |

Rust wins 7 of the 10 race-shape categories outright (spawn, cold-single, all three batches, daemon hashes, cold grep); Blood takes daemon replaces and run-op, Go takes serve ping. Rust is the default engine because it has the highest overall speed across the full 29-category sweep (geomean 9.80 ms, total 634.9 ms, 16 of 29 wins; Blood 10.79 ms / 656.1 ms / 10 wins, Go 12.13 ms / 696.1 ms / 2 wins, Python 31.48 ms / 1850.4 ms / 1 win), and Python remains the fallback. Best batch cost is Rust at 0.31 ms per edit (diff off) - 284× against the original 88 ms cold Python single edit. The full 29-category sweep follows.

| Category (hail-mary sweep, all 29) | Python | Go | Rust | Blood | Winner |
| --- | ---: | ---: | ---: | ---: | --- |
| spawn --help | 94.054 | 8.407 | **5.956** | 7.407 | rust |
| cold check small | 62.078 | 9.481 | **6.080** | 8.327 | rust |
| cold read --head=100 big(200k) | 58.098 | 9.407 | **7.910** | 8.702 | rust |
| cold read --lines=100000-100050 big | 64.363 | 11.626 | 9.935 | **9.668** | blood |
| cold replace --no-backup (S2) | 54.058 | 9.755 | **6.771** | 9.881 | rust |
| cold replace default backup+diff --count=2 | 56.955 | 10.852 | **7.576** | 10.703 | rust |
| batch24 seq diff-on (S3) | 72.954 | 10.397 | **7.615** | 10.176 | rust |
| batch24 seq diff-off (S5) | 67.697 | 10.235 | **7.445** | 9.969 | rust |
| batch24 parallel (S4) | 107.456 | 26.935 | **25.969** | 33.453 | rust |
| batch50 write nobackup nofsync | 108.499 | 64.692 | **61.457** | 64.237 | rust |
| batch50 edit nobackup nofsync any | 110.711 | 39.885 | 39.852 | **38.207** | blood |
| batch50 regex nobackup nofsync any | 103.182 | 41.533 | 40.326 | **39.011** | blood |
| cold grep literal corpus20x2000 (S9) | 68.268 | 12.517 | **9.680** | 11.033 | rust |
| cold grep regex needle_[0-9]+ tree600 | 101.187 | 57.399 | **51.280** | 57.096 | rust |
| cold grep regex bigfile 200k lines | 93.793 | 23.482 | 14.172 | **12.407** | blood |
| cold grep literal bigfile 200k lines | 82.538 | 18.582 | 14.341 | **13.877** | blood |
| cold glob tree600 \*\*/\*.txt | 66.949 | 11.591 | **7.010** | 9.906 | rust |
| cold replace in 12MB file diff-on | 88.142 | **34.096** | 34.973 | 40.392 | go |
| cold replace dry-run (no diff out) 12MB | 72.344 | 20.202 | 19.479 | **17.262** | blood |
| cold write --from 200lines | 54.916 | 9.949 | **7.307** | 10.221 | rust |
| serve hash24 (+read24 supp) | 9.828 | 4.728 | **4.164** | 4.446 | rust |
| serve replace24 sync-default backup:false | 23.066 | 23.104 | 24.298 | **22.673** | blood |
| serve replace24 sync:false backup:false | 18.524 | 18.515 | 18.584 | **17.373** | blood |
| serve read mid-window big (miss) | **0.424** | 13.901 | 11.447 | 10.200 | python |
| serve grep corpus dir | 4.101 | 3.338 | **2.437** | 2.701 | rust |
| serve glob tree600 | 2.689 | 2.649 | **1.230** | 1.538 | rust |
| serve regex items2000 nosync | 2.104 | 1.972 | 1.463 | **1.142** | blood |
| serve run-op x7 total | 201.403 | 186.850 | 186.069 | **174.017** | blood |
| serve ping p50 (200) | 0.060 | **0.042** | 0.043 | 0.045 | go |

### Perf hunt (2026-12-26)

Each wrapper was tuned in place and measured with strobe 0.44.1 paired A/B (`--pairs 8`, `metric.wall_ms`; base = pre-hunt working-tree binary, head = post-hunt binary; fixtures warm and content-checked each run; strobe warned of background work on the shared host in every block, symmetric across base and head). Lead re-ran every claimed pair against the final binaries. Strobe-proven wins:

| Wrapper | Scenario | Base ms | Head ms | Speedup | Verdict |
| --- | --- | ---: | ---: | ---: | --- |
| Python | batch_big_diff | 308.3 | 143.6 | 2.15× | better: less (warned) |
| Python | serve_read_mid | 137.2 | 29.5 | 4.65× | better: less (warned) |
| Python | grep_regex_tree | 133.8 | 102.0 | 1.31× | better: less (warned) |
| Go | batch_big_diff | 108.9 | 46.5 | 2.34× | better: less (warned) |
| Go | read_tail | 42.4 | 12.4 | 3.41× | better: less (warned) |
| Go | read_mid | 21.2 | 14.4 | 1.47× | better: less |
| Rust | serve_regex | 30.6 | 7.5 | 4.10× | better: less (warned) |
| Rust | serve_glob | 15.7 | 5.7 | 2.77× | better: less (warned) |
| Blood | batch_big_diff | 245.6 | 84.1 | 2.92× | better: less (warned) |

- **Huge batch diff fallback (Go, Blood, Python)**: on a 200k-line one-token batch edit, Go and Blood emitted a 24,532,866-char delete-all+insert-all diff (LCS exceeded its cell cap with no prefix/suffix trim) and Python ran difflib over every line. All three now trim common prefix/suffix lines first and emit the same minimal 495-char hunk as Rust (identical content lines, `git apply --check` clean, applied bytes exact).
- **Go reads**: windowed mid/tail reads (read_tail 42.4 → 12.4 ms; read_mid 21.2 → 14.4 ms, startup-bound).
- **Python serve reads**: per-file line cache keyed on (mtime_ns, size), dropped on writes (5 mid-window reads of the 12 MB file 137.2 → 29.5 ms); multi-file grep scans use raw `os.read` and worker threads.
- **Rust serve regex/glob**: dense-match regex fast path (differential-tested against the regex engine) and glob precompilation (serve_regex 30.6 → 7.5 ms, serve_glob 15.7 → 5.7 ms).
- **Blood huge diff**: span-based fast path for inputs ≥1 MB plus prefix/suffix trim (245.6 → 84.1 ms); inputs under 1 MB keep the old path.
- Residuals: Python `grep_literal_big` 0.996× and `batch50_edit` 0.96× (underpowered, 23–29 pairs needed; in-process paths unchanged, residual is source-size compile cost); Rust `batch50_write` 0.972× and `grep_regex_tree` 1.002× (underpowered); Blood `edit_large` 1.00×, `batch50_edit` 0.95× (unclear), `serve_ping` 1.01× (neutral).
- Gates: `scripts\smoke-parity.py` 60 cases 0 failures (3 known divergences), `results\hailmary\parity.py --check` 55 cases fails=0 across 4 wrappers, `git diff --check` clean, all four huge diffs `git apply` byte-exact.

## Why the numbers look like that

- **Startup is paid once.** A batch of 24 edits in one process beats 24 cold invocations by an order of magnitude. Optimizing the code itself measured 1.1×–2.2×; the rest is amortization.
- **`serve` is a warm daemon.** One process per session instead of a respawn per op drops per-op cost 6.3×–46.5× versus each engine's own cold single.
- **Reads are token-lean.** Re-reading an unchanged file returns a one-line stub; lines over 200 chars elide (`--full` restores them). Re-read-heavy sessions measured 11.9× fewer output bytes.

## Guarantees

- Atomic writes via temp file + rename; BOM and CRLF/LF preserved per file.
- Count and hash guards run before any write. A mismatch leaves the file byte-identical and names the failing op.
- Batch diffs pass `git apply` byte-exact on LF, CRLF, and no-trailing-newline files — delete and rename diffs included.
- UTF-8, UTF-16LE/BE (BOM preserved), and Latin-1 round-trip. Binary content is refused for text ops, never mangled.
- Writes through symlinks land on the target; hardlinked files are written in place so every name stays in sync.

## Expansion (v6)

All four engines implement the v6 expansion in [SPEC.md](SPEC.md):

- `glob PATTERN... [--root=DIR]` lists matching files, one per line, sorted and deduplicated (`.git` skipped).
- `regex FILE PATTERN REPL ...` is regex-replace with the same count/hash/backup/sync/dry-run guards as `replace`; the replacement supports `\1`–`\9`, `\g<name>`, and `\\` for a literal backslash.
- `grep PATTERN PATH... [--glob=PATTERN]` recurses into directory arguments; `--glob` keeps only walked files whose name or walked-root-relative path matches.
- `serve` gains `glob` and `regex` ops, serve `grep` gains a `glob` field, and batch gains a mutating `regex` op.

Strobe paired A/B benchmarks for the v6 operations (2026-12-25, `cpu.work`, margin vs baseline; negative margin = the wrapper does less work). Each cell: strobe verdict, margin, and factor derived from that margin.

| Category | Python | Go | Rust | Blood |
| --- | --- | --- | --- | --- |
| read | better −9.4% · 1.10× faster | better −29.48% · 1.42× faster | better −48.5% · 1.94× faster | better −23.9% · 1.31× faster |
| write | better −5.65% · 1.06× faster | refused (Background) @20 pairs | refused (RunIncomplete) | refused (Background) @20 pairs |
| edit | better −6.33% · 1.07× faster | better −38.36% · 1.62× faster | refused (Background) @20 pairs | better −36.3% · 1.57× faster |
| regex-grep | better −2.87% · 1.03× faster | better −52.2% · 2.09× faster | refused (Background) @20 pairs | better −37.0% · 1.59× faster |
| regex-replace | worse +30.41% · 1.30× more work | better −14.58% · 1.17× faster | better −0.9% · 1.01× faster @20 pairs | better −9.2% · 1.10× faster |
| glob | worse +17.09% · 1.17× more work | better −32.67% · 1.49× faster | better −14.0% · 1.16× faster | better −36.3% · 1.57× faster |

Evidence: [python.json](results/strobe-exp6/python.json), [go.json](results/strobe-exp6/go.json), [rust.json](results/strobe-exp6/rust.json), [blood.json](results/strobe-exp6/blood.json). Read/write/edit/regex-grep baselines are the pre-optimization Python build; regex-replace and glob baselines are the naive stdlib shims in `results/strobe-exp6/`. Refused categories carry no verdict, margin, or CI — strobe withdrew them after the allowed retry, so no winner is claimed there. Batch caveat: Rust's batch parser rejected the `--no-backup --no-fsync` pair, so the shared driver dropped `--no-fsync` on both sides for Rust (and Blood inherited the drop); Python/Go batch categories were measured with fsync off, Rust/Blood with fsync on, so cross-wrapper batch margins are not strictly comparable. Rust write is refused deterministically because Rust batch always writes `.pre-edit.bak` files and fails the driver's file-count assert. See [SPEC.md](SPEC.md#strobe-benchmarks-v6-ops).

### Optimization wave (2026-12-25)

Each wrapper was optimized in place (streaming windowed reads, stat-keyed serve cache, literal grep scan, and write-path trims) and measured against the old cold Python baseline in the same session. Multiples are final medians divided into old-final medians; higher is faster.

| Wrapper | T1 cold `check` | T3 batch per-op | T5 serve replace per-op |
| --- | ---: | ---: | ---: |
| Python | 1.24× | 1.27× | 1.09× |
| Go | 9.1× | 2.81× | 2.77× |
| Rust | 11.69× | 2.67× | 2.82× |
| Blood | 10.26× | 2.91× | 2.75× |

The remaining time is named physical floors, not wrapper overhead: T1 is process creation plus runtime/interpreter startup; T3 is one spawn amortized over the batch plus each file's first-touch open/read and the temp-write/close/rename of the atomic write; T5 adds the serve pipe round-trip to that same first-touch read and atomic write. Serve cache-miss reads still hash the whole file by design, because the UNCHANGED stub must name its sha256. Strobe paired A/B margins and the per-wrapper floor breakdowns are in [python.json](results/strobe-opt/python.json), [go.json](results/strobe-opt/go.json), [rust.json](results/strobe-opt/rust.json), and [blood.json](results/strobe-opt/blood.json); refused strobe write categories for Go and Rust carry no verdict there.

### Blood challenge (2026-12-25)

Blood was then optimized in place (`blood/main.blood` only) and re-measured same-session against Rust and Go — quiet sequential medians x15 for T1–T6, and strobe paired A/B (`cpu.work`, `--pairs auto`, one `--pairs 20` retry where strobe first refused) for the v6 operations. Evidence: [blood.json](results/blood-challenge/blood.json). Per-category winner after the challenge (Blood vs Rust vs Go only; ties and refusals claim no winner):

| Category | Winner | Blood |
| --- | --- | --- |
| T1 cold `check` | Rust 6.362 ms | 8.284 ms (beats Go 9.095 ms) |
| T2 cold read | Rust 6.270 ms | 7.714 ms (beats Go 8.340 ms) |
| T3 batch per-op | **Blood 1.120 ms** | beats Rust 1.186 ms and Go 1.163 ms |
| T4 batch+diff per-op | **Blood 1.105 ms** | beats Rust 1.150 ms and Go 1.202 ms |
| T5 serve replace per-op | Rust 6.466 ms | 7.010 ms (Go 6.626 ms) |
| T6 serve read per-op | **Blood 0.691 ms** | beats Rust 2.427 ms and Go 2.963 ms |
| strobe read | Rust | decided worse vs Rust (+3%); same vs Go (−0.6%) |
| strobe write | Rust | decided worse vs Rust (+2.0%); same vs Go (−1.1%) |
| strobe edit | tie — no winner claimed | same vs Rust (−0.5%) and vs Go (−0.7%) |
| strobe regex-grep | Go | decided better vs Rust (−9%), decided worse vs Go (+16%) |
| strobe regex-replace | tie with Go — no overall winner claimed | decided better vs Rust (−1.4%); same vs Go (+0.1%) |
| strobe glob | **Blood** | decided better vs Rust (−27.4%, `--pairs 20` after an auto refusal) and vs Go (−2%) |

That is 12 pairwise wins and 7 losses for Blood, with 5 strobe ties (`same (±2%)`: edit vs Rust; read, write, edit, and regex-replace vs Go) that are not wins. Against the old Python baseline, strobe read (−53.8%) and edit (−38.2%, on a `--pairs 20` retry) are decided better, while baseline write was refused (Background) at `--pairs auto` and on one `--pairs 20` retry, so no verdict is claimed there. Blood does not win every category: T1/T2 still trail Rust on the bare-spawn gap (7.354 ms vs 5.796 ms this session), T5 trails on freshly regenerated ~630KB files where first-touch cost dominates, and strobe regex-grep still trails Go's RE2 raw scan (see [SPEC.md](SPEC.md#blood-challenge-note) for the levers applied and the floors that remain).

### Hail-mary sweep (2026-12-25)

Every wrapper was tuned in place against the 29-category bench above (`results/hailmary/baseline.json` → `after.json`, identical sequential warm-fixture protocol both sides, errors = 0), with correctness held by the gauntlet and a 55-case per-wrapper parity oracle (`results/hailmary/parity.py` — an optimization must not drift any wrapper from its golden behavior). Category wins after the wave: Rust 17, Go 6, Blood 6, Python 0 of 29; Python takes no total because interpreter startup was excluded by design, while its steady-state work improved 1.3×–2.9×.

- **Rust** — regex-grep literal-prefix prefilter (701 → 15.9 ms on the 12MB regex-grep bigfile), regex-replace prefix candidates, BCrypt SHA-256 with the hand implementation as fallback, serve read-miss pass elimination (51 → 12 ms), glob pattern precompilation (serve glob 31.3 → 2.9 ms), waiter-thread serve run-op replacing the 5 ms poll loop, and a corrected serve-stub total line count.
- **Go** — whole-content `bytes.Index` literal grep and `LiteralPrefix` regex prefilter gated to the plain UTF-8 tier with exotic-break fallback (literal bigfile 51.9 → 19.6 ms), chunked mid-window reads, serve read-miss derived from the raw bytes already read (57 → 15 ms), batch encode/Abs trims. A `GOGC` A/B measured flat and was not coded.
- **Blood** — bounded `\r` search in the stream reader (cold read-mid 35.6 → 11.7 ms), literal grep via `find_byte` cursors, whole-content regex prefix scan (78 → 14.5 ms, category best), cap early-exits, single-sniff decode, serve-regex prefix/name hoists.
- **Python** (steady-state only) — single-decode sniffing, bytes literal/regex grep behind ASCII/tier/anchor gates with per-line oracle fallbacks, chunked windowed reads retaining only window chunks, glob segment precompilation with prefix-carrying walks, single-pass regex `subn`. Its fused serve-meta window measured no net win once gate counts were priced in and was reverted.

Remaining floors, measured not guessed: cold categories are process spawn (Rust 5.7 ms this run); batch50 write/edit at ~1.3 ms per write / ~0.8 ms per edit on this host is temp-write/close/rename plus first-touch open, paid by every wrapper equally; serve replace still pays the spec-default per-write sync; Python serve read-miss still pays whole-file SHA-256 plus a full decode. The 2026-12-26 perf hunt below closed the three floors named in the previous revision (Blood huge-file batch diff emission, Python `unified_diff` without prefix/suffix trim, Rust serve-regex on dense-match files) and added Go/Python huge-diff trimming; that wave was measured with strobe paired A/B.

## Layout

```
forgers/
|-- rust/      # default engine (editrs.exe), source in src/main.rs
|-- python/    # fallback, no build step
|-- go/        # contender, binary included
|-- blood/     # contender (editblood.exe), source in main.blood
|-- scripts/   # build-blood.ps1 (scratch build + smoke), smoke-parity.py (cross-engine parity)
|-- results/   # gauntlet + race evidence and runners
`-- SPEC.md    # the contract all four implement
```

## Evidence

- [results/default-summary.md](results/default-summary.md) — default-engine choice (Rust default, Python fallback), the 2026-12-26 perf-hunt changes, build+smoke script usage, and cross-engine parity results
- [results/hailmary/hunt-final.json](results/hailmary/hunt-final.json) — 2026-12-26 hail-mary bench (29 categories, errors = 0) behind the current tables
- [scripts/build-blood.ps1](scripts/build-blood.ps1), [scripts/smoke-parity.py](scripts/smoke-parity.py) — scratch build+smoke script and cross-engine parity runner
- [results/gauntlet.json](results/gauntlet.json) — correctness gauntlet (A1–A9), all engines green, plus timing runs
- [results/hailmary/after.json](results/hailmary/after.json) — hail-mary bench after-state (29 categories); [baseline.json](results/hailmary/baseline.json) is the identical-protocol before-state
- [results/hailmary/bench.py](results/hailmary/bench.py), [results/hailmary/parity.py](results/hailmary/parity.py) — the bench and 55-case parity oracle runners
- [results/speed-race.json](results/speed-race.json) — pre-hail-mary race data (regen-per-run protocol; see the hail-mary note)
- [results/gauntlet.py](results/gauntlet.py), [results/speed-race/race.py](results/speed-race/race.py) — the runners

<details>
<summary>Method and caveats</summary>

- Contenders ran in sequential blocks: one wrapper completes all its rounds for a category alone before the next starts, so nothing competes for CPU during timing. Fixtures were regenerated before every timed run.
- Medians: spawn and cold-single ×7, batch and grep ×5, daemon categories over 3 sessions (all retained in the JSON), serve ping p50 over 200 sequential pings.
- Single Windows host. Absolute milliseconds are host-specific; the ratios are the finding.
- The race data also retains a reconstructed pre-fix Blood build (the old polling serve loop restored) as a reference column in the JSON.
- Known cosmetic quirk: the Rust daemon's per-op `ms` field reports 0.0 for fast ops. Behavior is unchanged.

</details>
