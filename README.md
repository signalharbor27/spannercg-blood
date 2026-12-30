# spannercg-blood

A holiday experiment rewriting SpannerCG in [Blood](https://github.com/anomalyco/blood) (`v0.0.26`) to see how far native zero-GC code, pure-Blood Tree-Sitter parsing, and decoupled storage/wire layouts can push indexing, MCP latency, and Cloud Spanner write amplification.

This is a proof of concept and is not production-ready.

## Benchmark results

Measured on Linux `x86_64` (AMD EPYC 9354P 32-core / 64-thread, 125 GB RAM), 1 warmup + 2 timed runs (medians). `spannercg-orig` (`v0.1.19`, Node `v22.23.4`) ran unmodified with its native Rust `codegraph-kernel.node` enabled. `spannercg-blood` ran with 14-language pure-Blood Tree-Sitter (`BLOOD_CPU=native --release --opt 3`, zero C FFI, zero `unsafe`).

| Workload | `spannercg-orig` (TS + Rust kernel) | `spannercg-blood` (`.bcg`) | `spannercg-blood` (`--sqlite`) | Speedup (`.bcg` / `--sqlite`) |
|---|---:|---:|---:|---:|
| Cold index: `spannercg-orig` (516 TS+Rust) | 4.85s / 1,332 MB | 0.20s / 175 MB | 0.18s / 173 MB | 23.8× / 27.7× |
| Cold index: `spannercg-orig` (+15 MB SCIP) | 4.98s / 1,285 MB | 0.26s / 176 MB | 0.29s / 174 MB | 18.9× / 17.2× |
| Cold index: `kubernetes` (14k code files)* | 85.77s / 5,879 MB | 2.13s / 876 MB | 7.80s / 1,428 MB | 40.3× / 11.0× |
| Cold index: `grafana` (18.7k–19.0k files) | 82.82s / 6,178 MB | 2.29s / 1,002 MB | 2.95s / 1,696 MB | 36.2× / 28.1× |
| Incremental sync (`edit+new`, no warmup): `kubernetes` | 10.80s | 0.60s | 1.05s | 17.9× / 10.3× |
| Incremental sync (`edit+new`, no warmup): `grafana` | 10.24s | 0.59s | 0.99s | 17.3× / 10.4× |
| Cold CLI `explore` (10 symbols): `kubernetes` / `grafana` | 2,926 ms / 3,436 ms | 4.9 ms / 5.4 ms | — | 602× / 632× |
| Warm MCP (126 calls, no startup): `kubernetes` | 2.2 calls/s (p95 2,078 ms, 12.4 MB anon) | 2,895 calls/s (p95 0.94 ms, 1.7 MB anon) | — | ~1,332× |
| Warm MCP (126 calls, no startup): `grafana` | 2.1 calls/s (p95 2,421 ms, 12.5 MB anon) | 3,990 calls/s (p95 0.76 ms, 1.4 MB anon) | — | ~1,926× |
| TS callable/type refs vs `scip-typescript` (heuristic) | 78.7% P / 68.4% R / 73.2% F1 | 96.5% P / 96.2% R / 96.4% F1 | — | +23.1 F1 |
| TS callable/type refs vs `scip-typescript` (+SCIP input) | 100.0% P / 75.0% R / 85.7% F1 | 99.6% P / 97.6% R / 98.6% F1 | — | +12.9 F1 |
| Live emulator `push-delta` (+28 lines, 299 symbols) | 10,774 modeled legacy writes | 2 row mutations, 1 atomic group, 27.2 ms wall | — | 5,387× fewer writes |

*\*Kubernetes `--sqlite` output directory (`.bcg` + `graph.db`) is 582 MiB combined and varied across runs (2.79s warmup, 6.68s and 8.92s timed runs). `orig` also indexes ~6.6k YAML file rows on Kubernetes (20,663 files vs Blood's 14,036 code files). Warm MCP ratios use raw elapsed time (`57.974s / 0.044s`, `60.810s / 0.032s`).*

Code size: 30,840 LOC production Blood + 7,760 LOC tests and `pkg/verify` formal models + 14,940 LOC vendored pure-Blood `tree_sitter` runtime/scanners, compared to `spannercg-orig`'s 126,399 LOC production code (102,104 TS + 24,295 Rust kernel) and 70,731 LOC tests.

Full tables and raw JSON live in [benchmarks/TRUE_BENCHMARK_REPORT.md](benchmarks/TRUE_BENCHMARK_REPORT.md), [benchmarks/true-benchmark-results.json](benchmarks/true-benchmark-results.json), and [benchmarks/spanner-emulator-soak.json](benchmarks/spanner-emulator-soak.json).

## Trade-offs and call-outs

- Blood `v0.0.26` is pre-alpha. Its `std.crypto` and `pkg/tls` implementations are unaudited, so this binary should not be pointed at production Cloud Spanner with real credentials.
- All live Spanner tests ran against the local Cloud Spanner Emulator `v1.5.50`, not multi-region Cloud Spanner under production IAM/WIF traffic or concurrent fleet writers. The 10,774 legacy mutation baseline is modeled from the coupled schema formula rather than measured directly on `orig`, and `push-delta` is scoped to line-shift / metadata updates (call-edge changes after body edits require `sync` + `push`).
- Comparability caveats: Blood's `explore` returns a lightweight 5-hit summary while `orig` performs deeper graph exploration; the 126-call MCP suite verifies JSON-RPC success status rather than identical response payloads; `+SCIP` oracle scoring evaluates against the same `.scip` file supplied as input; and `.bcg` is a custom `mmap` CSR format (97–106 MiB on Kubernetes/Grafana vs 1.08–1.28 GiB for `orig`'s SQLite DB). `--sqlite` parity mode writes a standard SQLite3 database alongside `.bcg` and is slower on sync and disk (11–28× faster than `orig` on cold index).
- 14 languages use pure-Blood Tree-Sitter AST extraction (Go, TypeScript, TSX, JavaScript, Rust, C, Java, Python, C++, C#, PHP, Ruby, Kotlin, Swift), and executable-relative grammar lookup uses Linux `/proc/self/exe` (falling back to CWD `grammars/` on other OSes). The remaining languages use line scanners.
- `spannercg-orig` has 227 test files covering years of edge cases and deeper legacy framework support (CFML, COBOL, Drupal, Play) that this repo only partially covers.
- Three ideas here are straightforward to bring back into `spannercg-orig` without changing languages: decoupling per-file coordinates into an `FS01` span blob, an `mmap` CSR read path for MCP queries, and the AST-scoped TypeScript call/chain/suppression rules.

## Run it

Requires Blood `v0.0.26` and Clang 16+.

```sh
# Build native release binary
BLOOD_CPU=native blood build --release --opt 3 -o target/spannercg-blood

# Type-check, strict lint (`blood-lint.json` with `lexicon: true`), and run all 81 tests + formal models uncached
blood check
blood lint
BLOOD_NO_VERDICT_CACHE=1 blood test
```

Index and query any local repository (on Linux, the binary resolves `grammars/*.bstb` via `/proc/self/exe` before checking CWD `grammars/`):

```sh
./target/spannercg-blood index /path/to/repo --json
./target/spannercg-blood index /path/to/repo --scip index.scip --sqlite --json
./target/spannercg-blood sync /path/to/repo --json

./target/spannercg-blood query "Store" -p /path/to/repo --json
./target/spannercg-blood callers "ApproveInvoice" -p /path/to/repo --json
./target/spannercg-blood impact "ApproveInvoice" -p /path/to/repo -d 2 --json
./target/spannercg-blood explore "invoice" -p /path/to/repo

# Start stdio MCP server
./target/spannercg-blood mcp /path/to/repo
```

Reproduce the benchmarks and live 5-phase Cloud Spanner Emulator soak:

```sh
# 5-phase emulator soak (init, 14-lang round-trip, 516-file hydrate, 1-file +28-line push-delta, 5-repo drop cascade)
python3 scripts/run-spanner-emulator-soak.py

# Head-to-head benchmark vs spannercg-orig
python3 scripts/run-true-benchmark.py --runs 2
```
