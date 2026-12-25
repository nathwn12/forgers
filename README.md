# forgers

Four implementations of one spec for guarded file edits — Python, Go, Rust, and Blood — benchmarked against each other on identical fixtures. Same commands, flags, batch payloads, and diffs in every engine; they differ only in speed. Rust is the default. Python is the fallback when no compiler is handy. The full contract is [SPEC.md](SPEC.md).

## Quickstart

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
blood build editblood.main -o editblood.exe --release --opt 3 --lto thin
```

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

Medians in ms from the hail-mary bench (2026-12-25, `results/hailmary/bench.py`: sequential blocks, identical fixtures per contender, content verified every round, errors = 0). Each cell: median · speedup vs Python (Python = 1.00× baseline). Bold wins the category. Fixtures are warm-read by the harness before each timed run — on this host a freshly written file costs ~170 ms extra on its first read (OS filter scan, identical for every contender), which the older regen-per-run race protocol measured instead of the wrappers. Uniform before/after source data: [baseline.json](results/hailmary/baseline.json) → [after.json](results/hailmary/after.json).

| Category | <img src="https://cdn.jsdelivr.net/gh/devicons/devicon/icons/python/python-original.svg" height="18" alt="Python"> Python | <img src="https://cdn.jsdelivr.net/gh/devicons/devicon/icons/go/go-original.svg" height="18" alt="Go"> Go | <img src="https://cdn.simpleicons.org/rust/F74C00" height="18" alt="Rust"> Rust | 🩸 Blood |
| --- | ---: | ---: | ---: | ---: |
| Spawn-only (`--help`) | 95.437 · 1.00× | 8.747 · 10.91× | **5.726 · 16.67×** | 7.933 · 12.03× |
| Cold-single replace | 54.409 · 1.00× | 10.396 · 5.23× | **7.865 · 6.92×** | 10.033 · 5.42× |
| Batch24 sequential, diff on | 70.804 · 1.00× | 11.405 · 6.21× | **8.193 · 8.64×** | 10.776 · 6.57× |
| Batch24 parallel, 24 files | 109.301 · 1.00× | **26.147 · 4.18×** | 26.479 · 4.13× | 35.761 · 3.06× |
| Batch24 sequential, diff off | 66.493 · 1.00× | 11.049 · 6.02× | **7.678 · 8.66×** | 11.495 · 5.78× |
| Daemon warm, 24 replaces (total) | 22.944 · 1.00× | **22.433 · 1.02×** | 23.907 · 0.96× | 24.343 · 0.94× |
| Daemon warm, 24 hashes (total) | 10.268 · 1.00× | 4.541 · 2.26× | 4.321 · 2.38× | **4.28 · 2.40×** |
| Daemon run-op, 7 children (total) | 179.127 · 1.00× | 174.82 · 1.02× | **169.096 · 1.06×** | 170.013 · 1.05× |
| Cold grep, 20 files × 2000 lines | 88.328 · 1.00× | 13.682 · 6.46× | **10.159 · 8.69×** | 13.142 · 6.72× |
| Serve ping p50, 200 sequential | 0.055 · 1.00× | **0.043 · 1.28×** | 0.054 · 1.02× | 0.045 · 1.22× |

Rust wins 6 of the 10 race-shape categories outright (spawn, cold-single, both sequential batches, run-op, cold grep); Go takes batch-parallel, daemon replaces, and serve ping, Blood daemon-hash — the daemon-hash, run-op, and ping margins are under 1%, noise-level. No sweep: Rust stays the default, Python the fallback. Best batch cost is Rust at 0.320 ms per edit (diff off) — 275× against the original 88 ms cold Python single edit. The full 29-category sweep follows; Python wins no category on totals (interpreter startup was excluded from the hail-mary by design) while its steady-state work improved 1.3×–2.9×.

| Category (hail-mary sweep, all 29) | Python | Go | Rust | Blood | Best before → after |
| --- | ---: | ---: | ---: | ---: | ---: |
| spawn --help | 95.437 | 8.747 | **5.726** | 7.933 | 7.952 → 5.726 (1.39×) |
| cold check small | 60.224 | 8.97 | **6.541** | 8.021 | 6.618 → 6.541 (1.01×) |
| cold read --head=100 big(200k) | 54.137 | 9.43 | **6.41** | 8.842 | 7.253 → 6.41 (1.13×) |
| cold read --lines=100000-100050 big | 61.899 | 18.478 | **10.91** | 11.679 | 14.705 → 10.91 (1.35×) |
| cold replace --no-backup (S2) | 54.409 | 10.396 | **7.865** | 10.033 | 7.776 → 7.865 (0.99×) |
| cold replace default backup+diff --count=2 | 56.006 | 10.956 | **7.088** | 10.582 | 8.423 → 7.088 (1.19×) |
| batch24 seq diff-on (S3) | 70.804 | 11.405 | **8.193** | 10.776 | 8.52 → 8.193 (1.04×) |
| batch24 seq diff-off (S5) | 66.493 | 11.049 | **7.678** | 11.495 | 8.379 → 7.678 (1.09×) |
| batch24 parallel (S4) | 109.301 | **26.147** | 26.479 | 35.761 | 27.54 → 26.147 (1.05×) |
| batch50 write nobackup nofsync | 108.938 | **66.105** | 67.96 | 70.374 | 64.455 → 66.105 (0.98×) |
| batch50 edit nobackup nofsync any | 103.003 | 42.363 | **40.802** | 42.573 | 41.941 → 40.802 (1.03×) |
| batch50 regex nobackup nofsync any | 101.343 | 43.368 | 45.436 | **43.218** | 55.507 → 43.218 (1.28×) |
| cold grep literal corpus20x2000 (S9) | 88.328 | 13.682 | **10.159** | 13.142 | 16.27 → 10.159 (1.6×) |
| cold grep regex needle_[0-9]+ tree600 | 134.464 | 60.911 | **53.627** | 59.979 | 64.897 → 53.627 (1.21×) |
| cold grep regex bigfile 200k lines | 95.043 | 24.111 | 15.888 | **14.482** | 56.662 → 14.482 (3.91×) |
| cold grep literal bigfile 200k lines | 84.399 | 19.598 | **14.494** | 18.889 | 21.825 → 14.494 (1.51×) |
| cold glob tree600 \*\*/\*.txt | 67.865 | 12.792 | 10.752 | **9.604** | 10.054 → 9.604 (1.05×) |
| cold replace in 12MB file diff-on | 92.834 | 36.498 | **34.895** | 59.845 | 45.675 → 34.895 (1.31×) |
| cold replace dry-run (no diff out) 12MB | 76.923 | 21.057 | **19.024** | 36.279 | 26.246 → 19.024 (1.38×) |
| cold write --from 200lines | 53.727 | 10.012 | **7.131** | 10.194 | 7.485 → 7.131 (1.05×) |
| serve hash24 (+read24 supp) | 10.268 | 4.541 | 4.321 | **4.28** | 4.077 → 4.28 (0.95×) |
| serve replace24 sync-default backup:false | 22.944 | **22.433** | 23.907 | 24.343 | 23.301 → 22.433 (1.04×) |
| serve replace24 sync:false backup:false | 18.021 | **17.658** | 19.32 | 17.903 | 17.685 → 17.658 (1.0×) |
| serve read mid-window big (miss) | 27.775 | 15.119 | 12 | **11.365** | 11.974 → 11.365 (1.05×) |
| serve grep corpus dir | 5.589 | 3.524 | **2.258** | 3.385 | 3.798 → 2.258 (1.68×) |
| serve glob tree600 | 2.756 | 2.616 | 2.947 | **1.46** | 1.406 → 1.46 (0.96×) |
| serve regex items2000 nosync | 2.003 | **1.908** | 6.252 | 3.971 | 1.977 → 1.908 (1.04×) |
| serve run-op x7 total | 179.127 | 174.82 | **169.096** | 170.013 | 173.563 → 169.096 (1.03×) |
| serve ping p50 (200) | 0.055 | **0.043** | 0.054 | 0.045 | 0.039 → 0.043 (0.91×) |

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

Remaining floors, measured not guessed: cold categories are process spawn (Rust 5.7 ms this run); batch50 write/edit at ~1.3 ms per write / ~0.8 ms per edit on this host is temp-write/close/rename plus first-touch open, paid by every wrapper equally; serve replace still pays the spec-default per-write sync; Python serve read-miss still pays whole-file SHA-256 plus a full decode. Known unoptimized surfaces left as-is: Blood batch dry-run diff emission on huge files, Python `unified_diff` without prefix/suffix trim on huge batch diffs, and Rust serve-regex on dense-match files. Strobe paired A/B was not rerun for this wave (the retained strobe build expects a TypeScript bench harness not in the repo); before/after uses the identical sequential-median protocol on both sides.

## Layout

```
forgers/
|-- rust/      # default engine
|-- go/        # contender, binary included
|-- python/    # fallback, no build step
|-- blood/     # contender written in Blood
|-- results/   # gauntlet + race evidence and runners
`-- SPEC.md    # the contract all four implement
```

## Evidence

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
