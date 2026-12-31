# spannercg-blood

A holiday experiment rewriting SpannerCG in [Blood](https://github.com/anomalyco/blood) (`v0.0.26`) using native zero-GC code, 14-language pure-Blood Tree-Sitter parsing (zero C FFI, zero `unsafe`), and compact storage and wire layouts. This is a proof of concept and is not production-ready.

Test parity: 100% of applicable non-Node-runtime suites are ported (194 of `spannercg-orig`'s 227 test files; 492 tests passing uncached with `BLOOD_NO_VERDICT_CACHE=1`, 20 live-SUT `pkg/verify` formal models, `@budget(max_heap_allocs: 0)` checks on CSR decoding primitives, and 0 strict `blood lint` warnings). The remaining 33 upstream test files cover Node daemon/IPC watchdogs, worker-thread pools, `node:sqlite` WAL healing, JS WASM grammar bundling, npm/version checks, and live GCP/Omni setup scripts.

Code size: 59,674 LOC production Blood, 32,441 LOC tests and formal models, and 14,940 LOC vendored pure-Blood `tree_sitter` runtime/scanners, compared to `spannercg-orig`'s 126,399 LOC production code (102,104 TS + 24,295 Rust kernel) and 70,731 LOC tests.

## Local benchmarks (apples-to-apples)

Measured on Linux `x86_64` (AMD EPYC 9354P 32-core / 64-thread, 125 GB RAM), 1 warmup + 2 timed runs (medians). `spannercg-orig` (`v0.1.19`, Node `v22.23.4`) ran unmodified with its Rust `codegraph-kernel.node` active. Both engines indexed `.yaml`/`.yml`/`.properties` and fixture files, ran all 30 framework/dispatch synthesizers on small repos, and generated full `explore` output (flow, blast radius, dynamic dispatch, source excerpts). Raw JSON: [true-benchmark-results.json](benchmarks/true-benchmark-results.json), [spanner-emulator-soak.json](benchmarks/spanner-emulator-soak.json).

| Workload | `spannercg-orig` (TS + Rust kernel) | `spannercg-blood` (`.bcg`) | `spannercg-blood` (`--sqlite`) | Speedup (`.bcg` / `--sqlite`) |
|---|---:|---:|---:|---:|
| Cold index: `spannercg-orig` (546 vs 554 files) | 5.03s / 1,443 MB | 0.58s / 229 MB | 0.64s / 229 MB | 8.7× / 7.9× |
| Cold index: `spannercg-orig` (+15 MB SCIP) | 4.52s / 1,262 MB | 0.66s / 244 MB | 0.61s / 242 MB | 6.8× / 7.5× |
| Cold index: `kubernetes` (20.7k vs 20.8k files, incl. YAML) | 87.74s / 6,023 MB | 2.98s / 1,241 MB | 3.61s / 2,113 MB | 29.4× / 24.3× |
| Cold index: `grafana` (19.0k vs 20.2k files) | 83.15s / 6,085 MB | 3.18s / 1,102 MB | 3.76s / 1,833 MB | 26.2× / 22.1× |
| Incremental sync (`edit+new`, no warmup): `kubernetes` | 11.14s (noop 1.77s) | 1.01s (noop 0.13s) | 1.67s (noop 0.13s) | 11.0× / 6.7× |
| Incremental sync (`edit+new`, no warmup): `grafana` | 11.03s (noop 1.75s) | 0.63s (noop 0.10s) | 1.25s (noop 0.10s) | 17.5× / 8.8× |
| Cold CLI `explore` (10 symbols): `kubernetes` / `grafana` | 2,996 ms / 3,197 ms | 7.6 ms / 8.1 ms | — | 394× / 395× |
| Warm MCP (126 calls, no startup): `kubernetes` | 2.1 calls/s (p95 2,212 ms, 11.9 MB anon) | 2,282 calls/s (p95 1.33 ms, 1.8 MB anon) | — | ~1,091× |
| Warm MCP (126 calls, no startup): `grafana` | 2.1 calls/s (p95 2,345 ms, 12.3 MB anon) | 2,828 calls/s (p95 1.01 ms, 0.9 MB anon) | — | ~1,338× |
| Core decl recall/precision: `kubernetes` / `grafana` / `orig` | baseline | 100.0% / 93.8% / 94.1% recall | 98.2% / 95.2% / 82.2% prec | — |
| TS callable/type refs vs `scip-typescript` (heuristic) | 78.7% P / 68.4% R / 73.2% F1 | 96.3% P / 96.0% R / 96.1% F1 | — | +22.9 F1 |
| TS callable/type refs vs `scip-typescript` (+SCIP input) | 100.0% P / 75.0% R / 85.7% F1 | 97.6% P / 97.6% R / 97.6% F1 | — | +11.9 F1 |
| Live emulator `push-delta` (+28 lines, 268 symbols) | 11,078 modeled legacy writes | 2 row mutations, 1 atomic group, 37.4 ms wall | — | 5,539× fewer writes |

Notes on local comparability:
- `--sqlite` writes standard SQLite tables (`files`, `nodes`, `edges`, `scip_defs`, `scip_ext_refs`, `unresolved_refs`) alongside `.bcg` (`777 MiB` combined on Kubernetes, `592 MiB` on Grafana vs `1,079 MiB` and `1,285 MiB` for `orig`), without SQLite FTS5 virtual tables (search uses `.bcg`'s segment index).
- Upstream precision guards (`#999` ubiquitous ceiling, `#1276` external-receiver filtering) keep heuristic caller-file recall on the 25 hottest Kubernetes/Grafana symbols at `59.1%` / `55.2%`.
- Warm MCP throughput ratios use raw elapsed time (`59.991s / 0.055s` on Kubernetes, `60.210s / 0.045s` on Grafana) and measure local read paths only. `+SCIP` oracle scoring evaluates against the same `.scip` file passed as input.

## Live Spanner serving benchmarks (0 ms vs 220 ms WAN RTT)

To test Cloud Spanner serving directly, `spannercg-blood` implements `spannercg-orig`'s exact 16-statement `schema.spanner.sql` DDL (including `SEARCH INDEX nodes_search`, `PROPERTY GRAPH cg_graph`, and `file_contents`), incremental `push-v1` / `sync-push-v1`, and remote MCP (`mcp --remote` stateless and `mcp --remote --cache` with 1-RTT CSR hydration).

Both engines ran against Cloud Spanner Emulator `v1.5.50` behind an HTTP/2 gRPC proxy (`scripts/spanner-wan-proxy.mjs`) injecting symmetric `0 ms` and `220 ms` RTT. A bidirectional interop check passed first (`orig` writes read by `blood mcp --remote`, and `blood push-v1 --store-source` read by unmodified `orig serve --mcp`).

### 546-file repo (`spannercg-orig`, `benchmarks/spanner-wan-benchmark-results.json`)

S1/S2 kept local workbenches on both engines (`--store-source`). S3 ran 31 warm MCP calls (`status` plus 5 symbols × `search`, `node` with `includeCode: true`, `callers`, `callees`, `impact`, `explore`) against the same `orig`-populated database (`bench_orig_0`) with `SPANNERCG_NO_DAEMON=1` and isolated `HOME` directories per mode.

| Workload (`schema.spanner.sql`) | `spannercg-orig` (`0 ms`) | `spannercg-blood` (`0 ms`) | `spannercg-orig` (`220 ms` WAN) | `spannercg-blood` (`220 ms` WAN) | Speedup (`220 ms` WAN) |
|---|---:|---:|---:|---:|---:|
| S1 Cold `index + push` (`--store-source`) | 28.10s (49 RPCs) | 20.58s (15 RPCs) | 36.19s (49 RPCs) | 31.38s (15 RPCs) | 1.15× (3.3× fewer RPCs) |
| S2 1-file `+28`-line `sync + push` | 7.90s (40 RPCs) | 1.32s (6 RPCs) | 16.31s (40 RPCs) | 2.43s (6 RPCs) | 6.7× (6.7× fewer RPCs) |
| S3 Warm MCP, pure Spanner (31 calls, no cache) | 208.0s (421 RPCs) | 12.9s (41 RPCs) | 279.5s (420 RPCs) | 22.5s (41 RPCs) | 12.4× (10.2× fewer RPCs) |
| S3 Warm MCP, hydrated index (`SearchShim` vs CSR) | 156.4s (259 RPCs) | 0.11s (9 RPCs) | 204.0s (258 RPCs) | 2.11s (9 RPCs) | 96.6× (28.7× fewer RPCs) |

Per-tool medians at `220 ms` WAN RTT on `bench_orig_0`:

| Tool (`220 ms` WAN) | `orig` pure Spanner | `blood` pure Spanner | `orig` default (`SearchShim`) | `blood` remote CSR (`--cache`) |
|---|---:|---:|---:|---:|
| Attach + warmup | 2,503 ms (5 RPCs) | 223 ms (2 RPCs) | 4,704 ms (5 RPCs) | 916 ms (3 RPCs) |
| `spannercg_search` | 907 ms (2.0 RPCs) | 346 ms (1.0 RPC) | 1.8 ms (0 RPCs) | 0.1 ms (0 RPCs) |
| `spannercg_node` (`includeCode`) | 2,658 ms (7.4 RPCs) | 302 ms (1.0 RPC) | 2,189 ms (6.6 RPCs) | 230 ms (0.8 RPCs) |
| `spannercg_callers` | 892 ms (2.0 RPCs) | 595 ms (1.0 RPC) | 1.3 ms (0 RPCs) | 0.1 ms (0 RPCs) |
| `spannercg_callees` | 960 ms (2.0 RPCs) | 602 ms (1.0 RPC) | 0.9 ms (0 RPCs) | 0.1 ms (0 RPCs) |
| `spannercg_impact` (`depth=2`) | 4,252 ms (6.0 RPCs) | 826 ms (1.0 RPC) | 3,244 ms (4.2 RPCs) | 0.1 ms (0 RPCs) |
| `spannercg_explore` | 44,084 ms (64.2 RPCs) | 1,600 ms (3.0 RPCs) | 32,080 ms (40.4 RPCs) | 233 ms (1.0 RPC) |

Server-side Spanner indexing and `BatchWrite` commits dominate cold `index + push` on both engines (31.4s vs 36.2s at 220 ms WAN); Blood saves round trips mostly by batching `project_metadata` into `BatchWrite` instead of 24 sequential transactions. On the 1-file `+28`-line shift, Blood stays on the unchanged `schema.spanner.sql`: because node IDs exclude line numbers, zero nodes are deleted, `nodes_search` is not rebuilt, and zero cross-file edges cascade, completing in 1 `BatchWrite` RPC (2.43s vs 16.31s). In this first 546-file run, Blood's `explore` output was smaller (7.2 KB stateless / 13.3 KB CSR vs `orig`'s 21–23 KB); we upgraded both remote paths to emit full 28–34 KB reports for the larger corpus below.

### Larger corpus (`kubernetes/pkg`: 3,449 files, 81,773 nodes, 325,749 edges)

Unmodified `spannercg-orig index --store-source` populated `k8s_pkg_shared` (`159.5s`, 125 RPCs, `323.8 MB` sent; `orig` baselines were recorded on the identical `orig`-populated database). All four isolated MCP modes queried `k8s_pkg_shared` at `220 ms` WAN RTT across 5 symbols (`Kubelet`, `Scheduler`, `DeploymentController`, `SyncPod`, `NewMainKubelet`) with a `120s` per-call timeout ([spanner-large-s3-results.json](benchmarks/spanner-large-s3-results.json)).

| Metric (`220 ms` WAN, `k8s_pkg_shared`) | `orig` pure Spanner | `blood` pure Spanner | `orig` default (`SearchShim`) | `blood` remote CSR (`--cache`) |
|---|---:|---:|---:|---:|
| Attach + warmup | 7.27s (5 RPCs) | 1.41s (2 RPCs) | 24.07s (5 RPCs) | 5.58s (3 RPCs) |
| Peak VmRSS | 58.2 MB | 10.8 MB | 58.1 MB | 27.0 MB |
| 31-call suite total (timeouts) | 1,183.4s (440 RPCs, 6 timeouts) | 136.9s (46 RPCs, 0 timeouts) | 1,033.6s (282 RPCs, 5 timeouts) | 2.39s (9 RPCs, 0 timeouts) |
| `spannercg_search` median | 4,437 ms (4.4 RPCs) | 1,189 ms (1.0 RPC) | 5,421 ms* (4.0 RPCs) | 0.1 ms (0 RPCs) |
| `spannercg_node` (`includeCode`) median | 15,638 ms (14.0 RPCs, 1 timeout) | 771 ms (1.0 RPC) | 13,534 ms (15.4 RPCs) | 244 ms (0.8 RPCs) |
| `spannercg_callers` / `callees` median | 3,562 / 3,556 ms (7.0 / 7.2 RPCs) | 3,024 / 2,975 ms (1.0 RPC) | 5.0 / 3.9 ms (0 RPCs) | 0.1 / 0.1 ms (0 RPCs) |
| `spannercg_impact` (`depth=2`) median | 32,213 ms (6.6 RPCs) | 4,617 ms (1.0 RPC) | 25,755 ms (4.6 RPCs) | 0.1 ms (0 RPCs) |
| `spannercg_explore` median (output KB) | >120s timeout 5/5 (48.4 RPCs) | 12.50s (4.0 RPCs, 28.2 KB) | >120s timeout 5/5 (32.0 RPCs) | 257 ms (1.0 RPC, 33.8 KB) |

*\*On `orig_default_shim`, each `explore` timeout respawned the server, so the next `search` call absorbed `SearchShim` rebuild (`21.3 MB` streamed). Once warm, `SearchShim` answered `callers`/`callees` in `3.9–5.0 ms`.*

- `blood` pure Spanner finished all 31 calls with 0 timeouts at `10.8 MB` RSS (`28.2 KB` `explore` in 4 pipelined RPCs and `12.50s` median after pushing `LIMIT` onto `edges` CTEs before joins and removing duplicate `implements`/`extends` scans). `orig` timed out (`>120s`) on all 5 `explore` calls in both modes after issuing `17–66` RPCs per call.
- `blood` remote CSR (`--cache`, built with `--lto thin`) streams `PartialResultSet` frames straight from `[u8]` slices without intermediate `Vec<str>` rows, interns file paths with `Map<Vec<u8>, u32>.index_of_slice_opt`, packs edges into 8-byte CSR and lookups into sorted `(u32 hash, u32 idx)` arrays, compacts vector slack, and calls `std.mem.trim_heap()`. That hydrated 81.8k nodes and 233k edges in `5.58s` (`3.34s` on an idle host) at `27.0 MB` peak VmRSS (`2.15×` less RAM and `4.3×` faster attach than `orig`'s `SearchShim` at `24.07s` / `58.1 MB`), running the 31-call suite in `2.39s` (`257 ms` `explore`, `33.8 KB` output). Larger multi-hundred-thousand-node repos would still need scoped segment hydration to bound attach time and RAM.
- Both runs hit the single-process emulator (`v1.5.50`) + `220 ms` proxy rather than hosted 100 PU Cloud Spanner. Single-threaded emulator SQL scans account for most of `blood` pure Spanner's `4.62s` `impact` and `12.50s` `explore` latency; the RPC-count ratios (`4` vs `32–64` on `explore`, `1` vs `6.6–15.4` on `node`/`impact`) are what carry over to real Spanner.

## Trade-offs and call-outs

- Blood `v0.0.26` is pre-alpha and its `std.crypto` and `pkg/tls` implementations are unaudited. Do not point this binary at production Cloud Spanner with real credentials.
- All live Spanner tests ran against local Emulator `v1.5.50`, not multi-region Cloud Spanner under IAM/WIF traffic or concurrent fleet writers. The 11,078 legacy write baseline in the local soak is modeled from the coupled schema formula rather than measured on `orig`, and `push-delta` covers line-shift/metadata updates (body-edit call-edge changes require `sync` + `push`).
- The experimental multitenant DDL (`schema.spanner.multitenant.sql`) drops absolute line columns, `SEARCH INDEX`, and `PROPERTY GRAPH` (`cg_graph`), breaking direct Cloud Spanner GQL and Search serving. Production serving needs those kept (as in `schema.spanner.sql`), with line-shift compression via a virtual line map.
- 14 languages use pure-Blood Tree-Sitter AST extraction (Go, TypeScript, TSX, JavaScript, Rust, C, Java, Python, C++, C#, PHP, Ruby, Kotlin, Swift); executable-relative grammar lookup uses Linux `/proc/self/exe` (falling back to CWD `grammars/` on other OSes). Remaining languages use line scanners.
- Two pieces transfer directly to `spannercg-orig` without changing languages: the AST-scoped TypeScript call/chain/suppression rules, and a compact CSR read path inside `codegraph-kernel.node` for local MCP and segment hydration.

## Run it

Requires Blood `v0.0.26` and Clang 16+.

```sh
# Build native release binary (add `--lto thin` when `ld.lld` is on PATH)
BLOOD_CPU=native blood build --release --opt 3 -o target/spannercg-blood

# Type-check, strict lint (`blood-lint.json` with `lexicon: true`), and run all 492 tests + 20 formal models uncached
blood check
blood lint
BLOOD_NO_VERDICT_CACHE=1 blood test
```

Index and query any local repository:

```sh
./target/spannercg-blood index /path/to/repo --json
./target/spannercg-blood index /path/to/repo --scip index.scip --sqlite --json
./target/spannercg-blood sync /path/to/repo --json

./target/spannercg-blood query "Store" -p /path/to/repo --json
./target/spannercg-blood callers "ApproveInvoice" -p /path/to/repo --json
./target/spannercg-blood impact "ApproveInvoice" -p /path/to/repo -d 2 --json
./target/spannercg-blood explore "invoice" -p /path/to/repo

# Start stdio MCP server (local or attached to live Cloud Spanner)
./target/spannercg-blood mcp /path/to/repo
./target/spannercg-blood mcp --remote --cache
```

Reproduce the benchmarks:

```sh
# Live Spanner v1 WAN-RTT benchmark (0 ms & 220 ms RTT, bidirectional interop + S1/S2/S3)
node scripts/run-spanner-wan-benchmark.mjs

# Large-scale kubernetes/pkg S3 benchmark at 220 ms WAN RTT (3,449 files, 81,773 nodes, 325,749 edges)
node scripts/run-spanner-large-s3.mjs --rtts 220

# 5-phase emulator soak and local apples-to-apples benchmark
python3 scripts/run-spanner-emulator-soak.py
python3 scripts/run-true-benchmark.py --runs 2
```
