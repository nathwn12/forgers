# Default engine: Rust

Date: 2026-12-26. Branch `main`.

## Outcome, baseline, review date

- **Outcome**: Rust (`editrs.exe`) is the default wrapper; Python (`edit.py`) is the fallback; Go and Blood stay available. Perf-hunt changes are strobe-verified (table below).
- **Baseline**: pre-hunt binaries in `S:\artifacts\forgers-hunt-20261226\lead\baseline-hunt\` (python sha `73040005…`, go `0802EF95…`, rust `D6C047FA…`, blood `4103DF82…`), 29-category bench `results/hailmary/vex-after.json`.
- **Target**: hidden ≥2× perf wins per wrapper proven by strobe paired A/B with parity intact, then default the fastest-overall wrapper. Met by Rust overall (9.80 ms geomean vs Blood 10.79); 4× stretch met only by Python `serve_read_mid` (4.65×) and Rust `serve_regex` (4.10×).
- **Review date**: 2026-12-26 (re-review after the next bench wave or if Blood/Go retake geomean).

## What changed

- **Default engine is Rust** (`rust/target/x86_64-pc-windows-gnu/release/editrs.exe`), built from `rust/src/main.rs` with `cargo build --release --target x86_64-pc-windows-gnu` in `rust/`. It has the highest overall speed in the 2026-12-26 `hunt-final` hail-mary sweep: 9.80 ms geomean, 634.9 ms total, 16 of 29 category wins (Blood 10.79 ms / 656.1 ms / 10 wins, Go 12.13 ms / 696.1 ms / 2 wins, Python 31.48 ms / 1850.4 ms / 1 win).
- **Python** (`python/edit.py`) stays the fallback: stdlib only, no build step.
- **Go** (`go/`) and **Blood** (`blood/`) remain available; all four implement the frozen command contract in [SPEC.md](../SPEC.md).
- The command contract is unchanged. The only output change is the huge-file batch diff: Go, Blood and Python now trim common prefix/suffix lines before diffing and emit the same minimal ~495-char unified diff as Rust on a 200k-line one-token edit (previously Go and Blood emitted a 24,532,866-char delete-all+insert-all diff and Python ran difflib over every line). Format rules are unchanged; all four diffs are `git apply --check` clean and apply to byte-identical results.
- Supersedes the earlier uncommitted Blood-default draft: that draft was a product choice made while Blood led geomean. After the 2026-12-26 hunt Rust leads geomean, total and category wins, so the default follows the fastest overall wrapper. The local opencode `forgers-io` plugin now defaults to `editrs.exe` (env `FORGERS_IO_EDITRS`, legacy `FORGERS_IO_EDITBLOOD` still honored as kill switch/override).

## Concurrency hardening (FORGERS-LOCK-20261226)

All four wrappers now take an OS-released per-target lock (Windows LockFileEx byte lock on a sidecar under `%TEMP%\forgers-locks`, sha256 of the absolute target path) around every mutating CLI/batch/serve path. Lead-verified on the final binaries (serialized passes, one wrapper at a time): disjoint concurrent edits 20/20 both applied and same-token edits 20/20 one rc0 + one rc2, 0 silent losses (lead spot re-check 10/10 each); hash-guarded conflict 10/10 one-won-one-rc2; kill mid-batch 0 corrupt files, immediate rerun OK; `parity.py --check` fails=0 (55 cases, 4 wrappers); `smoke-parity.py --engines blood,go,rust,python` 60 cases, 0 failures, 3 known divergences; `git diff --check` clean. Lock overhead within the 5% target on `batch_big_diff` / `batch50_write` for all four (worst point estimate Go +2.93%, CI upper 5.6% under host load; Python +2.1%; Blood +2.56%; Rust +0.4%). Final binary hashes: python `AF5F03B7…FFAA9C1`, go `57A649B0…D55DDCDC`, rust `D1F2231F…D608A6B`, blood `7E8AA590…F912713`.

## Perf hunt (2026-12-26)

Each wrapper was tuned in place (disjoint ownership: `python/edit.py`, `go/main.go`, `rust/src/main.rs`, `blood/main.blood`) and measured with strobe 0.44.1 paired A/B (`--pairs 8`, `metric.wall_ms`; base = pre-hunt working-tree binary snapshot, head = post-hunt binary; fixtures warm and content-checked each run). Lead re-ran every claimed pair against the final binaries; strobe warned of background work on the shared host in every block, symmetric across base and head.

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

Changes:

- **Python** (`python/edit.py`): `unified_diff` trims common prefix/suffix lines for inputs over 20000 lines before `difflib` (small inputs keep the byte-identical legacy path); serve read caches decoded lines per file keyed on (mtime_ns, size), dropped on writes; multi-file grep scans use raw `os.read` and worker threads instead of `concurrent.futures`.
- **Go** (`go/main.go`, rebuilt `go/editgo.exe`, sha256 `9D18EFD3…B15165`): `unifiedDiff`/`lcsOpcodes` trim common prefix/suffix lines before LCS so the 4M-cell cap no longer falls back to delete-all+insert-all; windowed mid/tail reads.
- **Rust** (`rust/src/main.rs`, rebuilt `editrs.exe`, sha256 `653900A6…CFE227B8F`): dense-match regex fast path (differential-tested against the regex engine), glob precompilation for serve.
- **Blood** (`blood/main.blood`, rebuilt `blood/editblood.exe`, sha256 `E1E85A94…5A009AF76`): `unified_diff` trims prefix/suffix in the large-cell branch and adds a span-based `unified_diff_huge` path for inputs ≥1 MB; inputs under 1 MB keep the old path. This builds on the earlier 2026-12-26 Blood wave (grep literal fast path, single-pass replace, serve fast paths).

Spot checks and residuals (lead re-run):

- Python `grep_literal_big` 0.996× and `batch50_edit` 0.96× were underpowered (23–29 pairs needed); in-process code paths are unchanged, the residual is source-size compile cost.
- Go `read_mid` 1.47× (startup floor), below 2×. Go `spawn_help` strobe runs were refused (RunIncomplete) on retry; the 2026-12-26 bench shows spawn_help 8.407 ms (after.json 8.747 ms), no startup regression. `editgo.exe` is 4.5 MB because it was rebuilt with plain `go build -o editgo.exe .`; the README build command adds `-trimpath -ldflags="-s -w"`.
- Rust `batch50_write` 0.972× (underpowered, 15 pairs needed) and `grep_regex_tree` 1.002× (underpowered, 75 pairs needed) — no regression claimed; `batch50_write` was not claimed as a win.
- Blood `batch_big_diff` 2.92× (stretch 4× missed; remaining ~57 ms is batch core plus ~16 ms diff), `grep_regex_tree` and spawn/read gaps not attempted. Blood spot checks (leaf): edit_large 1.00×, batch50_edit 0.95× (unclear), serve_ping 1.01× (neutral).

## Gates

1. `python scripts\smoke-parity.py --engines blood,go,rust,python`: cases=60, smoke_failures=0, parity_failures=0, known_divergences=3. PASS (lead re-run against final binaries).
2. `python results\hailmary\parity.py --check`: fails=0, cases=55, wrappers=4. PASS (lead re-run).
3. `git diff --check`: clean.
4. Huge batch diff: all four wrappers emit 495 chars, `git apply --check` rc=0, applied bytes byte-identical to the expected edit, content lines identical across wrappers.
5. Strobe paired A/B verdicts in the table above; raw JSON under `S:\artifacts\forgers-hunt-20261226\lead\strobe-hunt\out\leadverify\`.
6. `plugins\forgers-io` (opencode-stack): `node index.test.mjs` 11/11 passed with the default now `editrs.exe`.

## Build + smoke script

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-blood.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-blood.ps1 -OutFile C:\scratch\editblood.exe
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-blood.ps1 -SkipSmoke     # build only
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-blood.ps1 -SmokeOnly     # smoke existing -OutFile
```

- Default `-OutFile`: `S:\artifacts\forgers-blood-20261226\orin\build\editblood.exe`.
- Build command: `& 'C:\Users\nathan\AppData\Local\Programs\Blood\bin\blood.exe' build editblood.main -o <OutFile> --release --opt 3 --lto thin`.
- `blood/main.blood` and `blood/package.blood` are staged into `<OutFile dir>\src` and built there, so the compiler's `.blood` cache never lands in the repo and the script **never overwrites** `blood/editblood.exe` (it refuses that path with exit 1).
- After building it runs `scripts/smoke-parity.py --engines blood --blood-binary <OutFile>` and fails if any of the 60 smoke cases fails.

## Cross-engine parity

Runner: `python scripts\smoke-parity.py [--engines blood,go,rust,python] [--blood-binary PATH] [--json OUT]`.
Each case runs in an isolated scratch directory per engine; rc, stdout and the resulting file map are compared across engines. stderr is compared as present/absent because error wording differs per engine; the required contract tokens (`op N`/index, `unsupported regex construct: NAME`) are asserted by per-case checks.

Result against the current binaries — blood `blood/editblood.exe` (sha256 `E1E85A94…5A009AF76`), go `go/editgo.exe` (sha256 `9D18EFD3…B15165`), rust `editrs.exe` (sha256 `653900A6…CFE227B8F`), python `python/edit.py` (sha256 `6BF47E24…D7E097`, Python 3.15.3):

| Suite | Result |
| --- | --- |
| `scripts/smoke-parity.py` (60 cases × 4 engines) | `smoke_failures=0 parity_failures=0`, 3 known divergences |
| `results/hailmary/parity.py --check` (55 cases × 4 wrappers, committed `parity-golden.json`) | `fails=0 cases=55 wrappers=4` |

Known divergences recorded (not drift):

1. Help text differs per engine; Blood `--help` exits 2 (SPEC v4 known limit), the other three exit 0.
2. Rust accepts an unknown `--type` value (rc 0); Blood, Go and Python refuse rc 2. Pre-existing wrapper divergence, not caused by this change.
3. Python is the full-regex oracle and accepts pattern backreferences; Go, Rust and Blood refuse rc 2 with `unsupported regex construct: backreference` (SPEC v6 engine limits).
4. Error message wording (path prefixes, "file untouched" suffix, "op 1" vs "op1") differs across engines; rc, stdout and file effects match, and the spec-required tokens are checked. Go's `check` prints `json=INVALID (<parser detail>)`; the runner collapses the parenthetical to the `json=INVALID` contract shape.

## Bench evidence

- [results/hailmary/hunt-final.json](hailmary/hunt-final.json) — 2026-12-26 hail-mary bench (29 categories, errors = 0), source of the README tables
- [results/hailmary/baseline.json](hailmary/baseline.json) → [results/hailmary/after.json](hailmary/after.json) — 2026-12-25 hail-mary before/after
- [results/hailmary/vex-before.json](hailmary/vex-before.json), [results/hailmary/vex-after.json](hailmary/vex-after.json) — Blood wave before/after
- [results/hailmary/parity-golden.json](hailmary/parity-golden.json) — 55-case per-wrapper parity goldens
- [results/gauntlet.json](gauntlet.json) — correctness gauntlet A1–A9 plus timings
- [results/blood-challenge/blood.json](blood-challenge/blood.json), [results/speed-race.json](speed-race.json), `results/strobe-exp6/*.json`, `results/strobe-opt/*.json`
