# SpannerCG Head-to-Head Benchmark: `spannercg-orig` vs `spannercg-blood`

All numbers below come directly from [true-benchmark-results.json](true-benchmark-results.json) and [spanner-emulator-soak.json](spanner-emulator-soak.json), produced by [run-true-benchmark.py](../scripts/run-true-benchmark.py) and [run-spanner-emulator-soak.py](../scripts/run-spanner-emulator-soak.py).

- `spannercg-orig` (`v0.1.19`, Node `v22.23.4`) ran unmodified (`git status` clean) with its native 20-language Rust `codegraph-kernel.node` enabled (`orig_rust_kernel_active: true`).
- `spannercg-blood` (`0.1.0`, `extraction=v25`, `schema=v10`, Blood `v0.0.26`, `BLOOD_CPU=native --release --opt 3`) ran with 14-language pure-Blood Tree-Sitter (`vendor/tree_sitter` + `grammars/*.bstb`, zero C FFI, zero `unsafe`) in both `.bcg` native mode and `--sqlite` parity mode.
- Warm persistent MCP JSON-RPC (`T3b`, 126/126 protocol-`ok` calls) removes Node.js process startup and separates anonymous private residency (`RssAnon`) from file-backed `mmap` residency (`RssFile`). Note: Blood's `explore` returns a lightweight 5-hit summary whereas `orig` performs deeper graph exploration, and `T3b` checks JSON-RPC success status rather than payload equivalence.
- Independent compiler ground truth (`T4b`) decodes a raw 14.65 MB `scip-typescript` index (216 TS files, 2,373 cross-file callable/type reference triples) and scores both engines independently; in `+SCIP` mode, the same `.scip` file is supplied as input to both engines.

## Host and corpora

| Dimension | Value |
|---|---|
| Host | Linux `5.4.0-216-generic` (`x86_64`), AMD EPYC 9354P 32-Core / 64-Thread, 125.4 GB RAM |
| `spannercg-orig` | `v0.1.19`, Node `v22.23.4`, native Rust `codegraph-kernel.node` active |
| `spannercg-blood` | `0.1.0` (`extraction=v25`, `schema=v10`), Blood `v0.0.26` (`BLOOD_CPU=native --release --opt 3`) |
| Corpus 1 | `spannercg-orig` clean snapshot: 516–546 TS + Rust files, plus 14.65 MB `scip-typescript` index |
| Corpus 2 | `kubernetes/kubernetes` (`9480e9938f`): 14,036 code files (`orig` also records ~6.6k YAML files) |
| Corpus 3 | `grafana/grafana` (`ff0e715aec`): 18,718–18,953 TS/TSX + Go files |
| Protocol | T1: 1 warmup + 2 timed runs (medians); T2 sync: 2 runs, no warmup; T3a CLI: 10 hot symbols; clean `.spannercg*` dirs before each cold index |

## Summary

| Track | Workload | `orig` (TS + Rust kernel) | `blood` (`.bcg`) | `blood` (`--sqlite`) | Speedup (`.bcg` / `--sqlite`) | Memory reduction |
|---|---|---:|---:|---:|---:|---:|
| T1 Cold Index | `spannercg-orig` (516 TS+Rust) | 4.849s / 1,332 MB | 0.204s / 175 MB | 0.175s / 173 MB | 23.8× / 27.7× | 7.6× / 7.7× |
| T1 Cold Index | `spannercg-orig` (+15 MB SCIP) | 4.978s / 1,285 MB | 0.264s / 176 MB | 0.289s / 174 MB | 18.9× / 17.2× | 7.3× / 7.4× |
| T1 Cold Index | `kubernetes` (14k Go)* | 85.770s / 5,879 MB | 2.130s / 876 MB | 7.800s / 1,428 MB | 40.3× / 11.0× | 6.7× / 4.1× |
| T1 Cold Index | `grafana` (18.7k TS+Go) | 82.815s / 6,178 MB | 2.290s / 1,002 MB | 2.948s / 1,696 MB | 36.2× / 28.1× | 6.2× / 3.6× |
| T2 Sync (`noop`) | `kubernetes` / `grafana` | 1,608 ms / 1,728 ms | 122 ms / 95 ms | 119 ms / 89 ms | 13.2× / 18.2× | 9.6× / 7.0× |
| T2 Sync (`shift`) | `kubernetes` / `grafana` | 3,624 ms / 3,136 ms | 542 ms / 604 ms | 1,859 ms / 1,787 ms | 6.7× / 5.2× | 2.3× / 1.8× |
| T2 Sync (`edit+new`) | `kubernetes` / `grafana` | 10,798 ms / 10,243 ms | 602 ms / 592 ms | 1,047 ms / 987 ms | 17.9× / 17.3× | 6.6× / 6.3× |
| T3a Cold CLI `explore` (10 symbols) | `kubernetes` / `grafana` | 2,926 ms / 3,436 ms | 4.9 ms / 5.4 ms | — | 601.5× / 632.3× | 48.0× / 66.3× |
| T3b Warm MCP (126 calls) | `kubernetes` (no startup) | 2.2 calls/s (p50 53.2 ms, p95 2,078 ms) | 2,895.1 calls/s (p50 0.14 ms, p95 0.94 ms) | — | ~1,332× elapsed (2,212× p95) | 7.3× less anon (`1.70` vs `12.41 MB`) |
| T3b Warm MCP (126 calls) | `grafana` (no startup) | 2.1 calls/s (p50 55.3 ms, p95 2,421 ms) | 3,989.8 calls/s (p50 0.11 ms, p95 0.76 ms) | — | ~1,926× elapsed (3,202× p95) | 8.8× less anon (`1.41` vs `12.46 MB`) |
| T4b SCIP Oracle | `spannercg-orig` (heuristic) | 78.72% P / 68.44% R / 73.22% F1 | 96.53% P / 96.17% R / 96.35% F1 | — | +17.8 P / +27.7 R / +23.1 F1 | 5.4× fewer FPs (`82` vs `439`) |
| T4b SCIP Oracle | `spannercg-orig` (+15 MB SCIP) | 100.00% P / 74.97% R / 85.69% F1 | 99.57% P / 97.56% R / 98.55% F1 | — | +22.6 R / +12.9 F1 | 10.2× fewer FNs (`58` vs `594`) |
| Live Emulator `push-delta` | `src/db/spanner-store.ts` (+28 lines, 299 symbols) | 10,774 modeled legacy writes | 27.2 ms CLI wall (21 ms diff, 1 ms RPC), 2 row mutations, 1 atomic group | — | 5,387× fewer writes | 782 incoming edges spared |

*\*Kubernetes `--sqlite` output directory (`.bcg` + `graph.db`) is 582 MiB combined and varied across runs (`2.791s` warmup, `6.681s` and `8.919s` timed runs). Legacy mutation totals (10,774 and 7,710) are modeled from the coupled schema formula in `src/db/semantic_diff.blood`, not measured directly on `orig`.*

## Pure-Blood Tree-Sitter AST counts (14 languages, zero FFI)

`spannercg-blood` runs `vendor/tree_sitter` (pure-Blood GLR parser and external scanners + 14 `.bstb` v2 tables in `grammars/`) on Go, TypeScript, TSX, JavaScript, Rust, C, Java, Python, C++, C#, PHP, Ruby, Kotlin, and Swift:

| AST symbol kind | Corpus | `orig` (Rust Tree-Sitter) | `blood` (Pure-Blood Tree-Sitter) |
|---|---|---:|---:|
| React `component` (JSX, `memo`, `forwardRef`, `PureComponent`) | `grafana` | 304 | 4,190 |
| Web/HTTP `route` | `grafana` | 573 | 1,383 |
| Go `constant` (including grouped `const (...)`) | `kubernetes` | 10,602 | 10,872 |
| Go `route` | `kubernetes` | 128 | 340 |
| `constant` / `enum_member` / `interface` | `grafana` | 17,840 / 2,347 / 7,928 | 18,420 / 2,337 / 7,930 |

## T1 — Full cold indexing and disk footprint

| Corpus | Engine | Median wall | Throughput | Peak RSS | On-disk size | Files / Nodes / Edges |
|---|---|---:|---:|---:|---:|---|
| `spannercg-orig` (heuristic) | `orig` (Rust kernel) | 4.849s | 112.6 files/s | 1,331.5 MB | 54.47 MB | 546 / 11,074 / 46,195 |
| `spannercg-orig` (heuristic) | `blood` (`.bcg`) | 0.204s | 2,529.4 files/s | 175.0 MB | 4.44 MB | 516 / 13,256 / 48,959 |
| `spannercg-orig` (heuristic) | `blood` (`--sqlite`) | 0.175s | 2,948.6 files/s | 173.4 MB | 17.53 MB | 516 / 13,248 / 48,959 |
| `spannercg-orig` (+15 MB SCIP) | `orig` (Rust kernel) | 4.978s | 109.7 files/s | 1,284.6 MB | 50.85 MB | 546 / 11,074 / 48,280 (14,795 SCIP) |
| `spannercg-orig` (+15 MB SCIP) | `blood` (`.bcg`) | 0.264s | 1,954.5 files/s | 175.5 MB | 9.30 MB | 516 / 14,154 / 66,938 (33,558 SCIP) |
| `spannercg-orig` (+15 MB SCIP) | `blood` (`--sqlite`) | 0.289s | 1,785.5 files/s | 174.2 MB | 31.06 MB | 516 / 14,146 / 66,938 (33,558 SCIP) |
| `kubernetes` (14k Go) | `orig` (Rust kernel) | 85.770s | 240.9 files/s | 5,878.8 MB | 1,078.85 MB | 20,663* / 277,279 / 1,259,375 |
| `kubernetes` (14k Go) | `blood` (`.bcg`) | 2.130s | 6,589.7 files/s | 876.5 MB | 96.68 MB | 14,036 / 342,308 / 1,894,017 |
| `kubernetes` (14k Go) | `blood` (`--sqlite`) | 7.800s | 1,799.5 files/s | 1,427.6 MB | 581.72 MB | 14,036 / 342,308 / 1,894,017 |
| `grafana` (18.7k TS+Go) | `orig` (Rust kernel) | 82.815s | 228.9 files/s | 6,177.8 MB | 1,284.52 MB | 18,953 / 320,896 / 1,266,133 |
| `grafana` (18.7k TS+Go) | `blood` (`.bcg`) | 2.290s | 8,173.8 files/s | 1,002.4 MB | 105.85 MB | 18,718 / 383,419 / 1,441,039 |
| `grafana` (18.7k TS+Go) | `blood` (`--sqlite`) | 2.948s | 6,349.4 files/s | 1,696.3 MB | 553.34 MB | 18,718 / 383,419 / 1,441,039 |

*\*On Kubernetes, `orig` also records ~6,690 YAML files as file-only rows; `blood` indexes the 14,036 code files. On disk, `blood` `.bcg` is 11.2×–12.1× smaller than `orig`'s SQLite DB (`96.7–105.9 MB` vs `1.08–1.28 GB`).*

## T2 — Incremental sync

| Corpus | Engine | No-op sync | 1-line comment shift | Edit + new file | Peak sync RSS |
|---|---|---:|---:|---:|---:|
| `kubernetes` | `orig` (Rust kernel) | 1,608.0 ms | 3,623.9 ms | 10,798.4 ms | 1,478.9 MB |
| `kubernetes` | `blood` (`.bcg`) | 122.1 ms (13.2×) | 541.9 ms (6.7×) | 601.9 ms (17.9×) | 224.9 MB (6.6×) |
| `kubernetes` | `blood` (`--sqlite`) | 118.5 ms | 1,858.9 ms | 1,047.5 ms | 493.8 MB |
| `grafana` | `orig` (Rust kernel) | 1,727.9 ms | 3,136.0 ms | 10,243.3 ms | 1,428.0 MB |
| `grafana` | `blood` (`.bcg`) | 94.8 ms (18.2×) | 604.3 ms (5.2×) | 591.7 ms (17.3×) | 227.2 MB (6.3×) |
| `grafana` | `blood` (`--sqlite`) | 89.2 ms | 1,787.2 ms | 986.5 ms | 555.6 MB |

## T3a and T3b — Cold CLI and warm persistent MCP server

### T3a — Cold one-shot CLI (`p50` / `p95` across 10 hot symbols)

| Corpus | Command | `orig` p50 (RSS) | `blood` p50 (RSS) | `blood` p95 | Speedup |
|---|---|---:|---:|---:|---:|
| `kubernetes` | `query` | 650.0 ms (353 MB) | 3.6 ms (7 MB) | 9.0 ms | 178.8× |
| `kubernetes` | `callers` | 740.4 ms (368 MB) | 4.1 ms (7 MB) | 9.8 ms | 181.0× |
| `kubernetes` | `impact -d 2` | 809.9 ms (397 MB) | 4.7 ms (12 MB) | 11.7 ms | 173.2× |
| `kubernetes` | `explore` | 2,926.3 ms (483 MB) | 4.9 ms (10 MB) | 11.4 ms | 601.5× |
| `grafana` | `query` | 643.8 ms (385 MB) | 4.1 ms (6 MB) | 7.8 ms | 157.6× |
| `grafana` | `callers` | 693.5 ms (389 MB) | 4.4 ms (7 MB) | 10.7 ms | 156.2× |
| `grafana` | `impact -d 2` | 738.9 ms (399 MB) | 5.1 ms (11 MB) | 11.5 ms | 145.3× |
| `grafana` | `explore` | 3,436.4 ms (491 MB) | 5.4 ms (7 MB) | 33.7 ms | 632.3× |

### T3b — Warm persistent MCP server (126/126 `ok` JSON-RPC calls)

| Corpus | Engine | Init | Total (126 calls) | Throughput | p50 | p95 | `RssAnon` (heap) | `RssFile` (`mmap`) | `VmRSS` |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `kubernetes` | `orig` MCP | 394.3 ms | 57.974s | 2.2 calls/s | 53.218 ms | 2,077.5 ms | 12.41 MB | 44.21 MB | 56.62 MB |
| `kubernetes` | `blood` MCP | 0.82 ms | 0.044s | 2,895.1 calls/s | 0.140 ms | 0.939 ms | 1.70 MB | 80.93 MB | 82.62 MB |
| `grafana` | `orig` MCP | 442.7 ms | 60.810s | 2.1 calls/s | 55.315 ms | 2,420.5 ms | 12.46 MB | 45.42 MB | 57.88 MB |
| `grafana` | `blood` MCP | 0.71 ms | 0.032s | 3,989.8 calls/s | 0.105 ms | 0.756 ms | 1.41 MB | 80.57 MB | 81.98 MB |

Per-tool warm MCP `p50` on `grafana`: `search` `0.059 ms` vs `44.6 ms` (756×), `node` `0.091 ms` vs `15.3 ms` (169×), `callers` `0.096 ms` vs `50.5 ms` (526×), `impact` `0.391 ms` vs `91.0 ms` (233×), `explore` `0.130 ms` vs `2,233.1 ms` (17,178×), `status` `0.031 ms` vs `104.0 ms` (3,353×).

## T4 and T4b — Accuracy and independent compiler SCIP oracle

### T4b — Raw `.scip` ground truth (`spannercg-orig`, 216 TS files, 2,373 cross-file edges)

| Engine | Precision | Recall | F1 | True positives | False positives | False negatives |
|---|---:|---:|---:|---:|---:|---:|
| `orig` (heuristic) | 78.72% | 68.44% | 73.22% | 1,624 | 439 | 749 |
| `blood` (heuristic) | 96.53% | 96.17% | 96.35% | 2,282 | 82 | 91 |
| `orig` (+15 MB SCIP) | 100.00% | 74.97% | 85.69% | 1,779 | 0 | 594 |
| `blood` (+15 MB SCIP) | 99.57% | 97.56% | 98.55% | 2,315 | 10 | 58 |

### T4 — At-scale SQLite parity

| Corpus | Core decl recall `(file, name)` | Core decl precision `(file, name)` | Hot 25 symbols found | Bare-name caller-file overlap vs `orig` |
|---|---:|---:|---:|---:|
| `spannercg-orig` (+15 MB SCIP) | 83.4% (`4,528/5,431`) | 74.8% | 100% (25/25) | 90.5% |
| `kubernetes` (14k Go) | 99.9% (`118,970/119,052`) | 98.3% | 100% (25/25) | 76.5% |
| `grafana` (18.7k TS+Go) | 93.5% (`109,902/117,522`) | 91.6% | 100% (25/25) | 64.1% |

On `grafana`, `blood` classifies 4,190 JSX/`memo`/`PureComponent` declarations as `component` (vs `orig`'s 304) and isolates `field_type_map` by language family to avoid cross-language hits such as TS `Record<K, V>` matching Go `struct Record`.

## T5 — Local wire benchmarks and live Cloud Spanner Emulator `v1.5.50` soak

- `pkg/kubelet/kubelet.go` 28-line shift (`semantic-diff-bench`): 423 nodes and 538 edges verified with 0 navigation mismatches, 120/120 incoming edges spared, 11 decoupled mutations vs 7,710 legacy mutations (700.9× reduction), diff + protobuf encode in `0.590 ms`.
- Local HTTP/2 gRPC 500-repo fleet push (`127.0.0.1:50087`, 4 channels × pipeline 8): 4,150 rows / 910.8 KB wire payload in `2 ms` (`379 MB/s` loopback throughput).
- Live 5-phase Cloud Spanner Emulator `v1.5.50` soak ([run-spanner-emulator-soak.py](../scripts/run-spanner-emulator-soak.py), [spanner-emulator-soak.json](spanner-emulator-soak.json)):
  1. Phase 1 (`spanner-init` + `preflight`): `CreateInstance` + `CreateDatabase` + 4-table interleaved DDL (`9.3 ms`), idempotent re-init (`4.4 ms`), `CreateSession` + `SELECT 1` + `DeleteSession` (`3.8 ms`).
  2. Phase 2 (14-language polyglot round-trip): 14 files, 75 nodes, 75 edges, `push=10.9 ms` (2 RPCs), 4-way parallel `hydrate=12.0 ms`, exact SQLite parity.
  3. Phase 3 (`spannercg-orig-clean` corpus soak): 516 files, 13,248 nodes, 48,951 edges, chunked retried `BatchWrite` `push=3.17 s` (10 RPCs, 152 groups), 4-way parallel `ExecuteStreamingSql` `hydrate=491.9 ms`, exact SQLite and `callers` parity.
  4. Phase 5 (1-file 28-line shift `push-delta` on `src/db/spanner-store.ts`): 2 row mutations (`files` + `file_spans`, 0 `nodes` and 0 `edges` mutations vs 10,774 legacy = 5,387× reduction), 1 atomic group, 1 RPC, `21 ms` diff + `1 ms` RPC (`27.2 ms` CLI wall), 782 incoming edges spared, and `hydrate` confirms 299/299 symbols shifted by +28 lines.
  5. Phase 4 (5-repo / 3-shard soak + remote `drop-repo` cascade): 5 repos across shards `0..2`, idempotent re-push verified via `hydrate`, remote `drop-repo` (`ON DELETE CASCADE`) in `7.8 ms` leaving `0/0/0` for the dropped repo while same-shard and cross-shard siblings remain intact.

## Formal verification, linting, and tests

- `blood check`: `ok: check`
- `blood lint` (`blood-lint.json` with `{"lexicon": true}`, zero `"allow"` suppressions): exit `0`, `0` warnings
- `BLOOD_NO_VERDICT_CACHE=1 blood test`: `81/81` passed (`0` failed, skipped, or refused)

Formal `pkg/verify` state-space models and fuzzers live in `src/tests/formal_verify_tests.blood`, `src/tests/formal_models_core_tests.blood`, `src/tests/formal_models_parity_tests.blood`, and `src/tests/formal_models_advanced_tests.blood`:
- Core & storage models: `SpannerBatchRetryModel`, `IncrementalSyncModel`, `JobLedgerModel`, `SemanticDiffAbiModel`, `PhasedFleetWireModel`, `PersistentH2Model`, `TsLexModel`, `McpLiveReloadModel`, `LiveBatchWriteRetryModel`, `ZeroDecodeSyncEquivalenceModel`, `ZeroCopyMcpImpactModel`, `ResolverSoundnessModel`, `ScopeAndImportSoundnessModel`.
- Branching live-SUT models and fuzzing:
  - `TreeSitterCrossLangReuseModel` — exhaustive 8×8 (64 ordered language pairs) across Tier 1 and Tier 2 grammars (`tsx`, `go`, `rust`, `java`, `python`, `cpp`, `kotlin`, `swift`) stepping `extract_file_source` + `ts_ast_augment_file` live on one shared `TsWorkerScratch`, plus 3 killed negative mutants.
  - `SpannerDeltaHydrateLifecycleModel` + `partial_result_set_arbitrary_chunk_fuzz` — cyclic in-memory push / shift-delta / chunked hydrate / drop / re-push lifecycle stepping `encode_file_spans`, `diff_file_semantic`, `encode_semantic_diff_batch_write`, `decode_partial_result_sets`, and `lookup_span_by_node_id` live, plus a 60-trial randomized chunk-boundary fuzzer and 3 killed negative mutants (real DDL/table/cascade behavior is verified against `emulator_main` in the 5-phase soak above).
  - `AstCallScopeMatrixModel` — full 2⁴ (16-state) feature-interaction lattice synthesizing TypeScript sources and running `extract_file_source` + `ts_ast_augment_file` + `resolve_references_flat_with_failed` live in memory across every subset, plus 4 killed negative mutants.

## Trade-offs and caveats

- Pure-Blood `.bstb` v2 Tree-Sitter covers 14 mainstream languages; long-tail languages (COBOL, Terraform, Lua, Dart, Erlang, Solidity, Vue/Svelte/Astro, etc.) use line scanners in `src/extraction/polyglot.blood`.
- Cloud Spanner Emulator enforces a single database-wide read-write lock, so `spanner_batch_write_parallel` serializes writes (`channels = 1`) for `backend == "emulator"` while using `--channels N` (default 4) for Cloud Spanner and Spanner Omni; read-only `hydrate` streams 4 channels concurrently on all backends.
- Blood `v0.0.26`'s built-in `pkg/tls` and `std.crypto` are unaudited; production Cloud Spanner deployments require an audited TLS/crypto backend or proxy.
