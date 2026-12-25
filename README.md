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

Medians in ms from one sequential run on 2026-12-25 (one wrapper at a time per category, identical regenerated fixtures, nothing else running). Each cell: median · speedup vs Python (Python = 1.00× baseline). Bold wins the category.

| Category | <img src="https://cdn.jsdelivr.net/gh/devicons/devicon/icons/python/python-original.svg" height="18" alt="Python"> Python | <img src="https://cdn.jsdelivr.net/gh/devicons/devicon/icons/go/go-original.svg" height="18" alt="Go"> Go | <img src="https://cdn.simpleicons.org/rust/F74C00" height="18" alt="Rust"> Rust | 🩸 Blood |
| --- | ---: | ---: | ---: | ---: |
| Spawn-only (`--help`) | 93.887 · 1.00× | 9.627 · 9.75× | **7.265 · 12.92×** | 8.935 · 10.51× |
| Cold-single replace | 53.909 · 1.00× | 9.706 · 5.55× | **6.105 · 8.83×** | 8.436 · 6.39× |
| Batch24 sequential, diff on | 60.195 · 1.00× | 8.988 · 6.70× | **6.111 · 9.85×** | 8.492 · 7.09× |
| Batch24 parallel, 24 files | 100.554 · 1.00× | 25.352 · 3.97× | **24.581 · 4.09×** | 33.036 · 3.04× |
| Batch24 sequential, diff off | 60.315 · 1.00× | 9.239 · 6.53× | **6.364 · 9.48×** | 9.107 · 6.62× |
| Daemon warm, 24 replaces (total) | 27.832 · 1.00× | **21.212 · 1.31×** | 23.272 · 1.20× | 22.703 · 1.23× |
| Daemon warm, 24 hashes (total) | 10.024 · 1.00× | 4.751 · 2.11× | **4.172 · 2.40×** | 4.573 · 2.19× |
| Daemon run-op, 7 children (total) | **160.262 · 1.00×** | 161.707 · 0.99× | 168.534 · 0.95× | 165.808 · 0.97× |
| Cold grep, 20 files x 2000 lines | 83.360 · 1.00× | 18.208 · 4.58× | 98.421 · 0.85× | **10.921 · 7.63×** |
| Serve ping p50, 200 sequential | 0.077 · 1.00× | 0.063 · 1.22× | **0.059 · 1.31×** | 0.065 · 1.18× |

Rust wins 7 of 10 (spawn, cold-single, all three batch categories, daemon-hash, serve ping). Blood takes cold grep by a wide margin (10.921 ms vs Go's 18.208 ms) after its phase-5 literal fast path, and it edges Rust on daemon replaces and run-op — but Go wins daemon replaces and Python wins run-op, which is mostly child-process spawn. Blood is also 39× faster than its own pre-fix serve loop on ping (2.553 ms → 0.065 ms p50). No sweep, so Rust stays the default and Python the fallback. Best batch cost is Rust at 0.255 ms per edit — 346× against the original 88 ms cold Python single edit.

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
- [results/speed-race.json](results/speed-race.json) — full race data behind the table above
- [results/gauntlet.py](results/gauntlet.py), [results/speed-race/race.py](results/speed-race/race.py) — the runners

<details>
<summary>Method and caveats</summary>

- Contenders ran in sequential blocks: one wrapper completes all its rounds for a category alone before the next starts, so nothing competes for CPU during timing. Fixtures were regenerated before every timed run.
- Medians: spawn and cold-single ×7, batch and grep ×5, daemon categories over 3 sessions (all retained in the JSON), serve ping p50 over 200 sequential pings.
- Single Windows host. Absolute milliseconds are host-specific; the ratios are the finding.
- The race data also retains a reconstructed pre-fix Blood build (the old polling serve loop restored) as a reference column in the JSON.
- Known cosmetic quirk: the Rust daemon's per-op `ms` field reports 0.0 for fast ops. Behavior is unchanged.

</details>
