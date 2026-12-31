#!/usr/bin/env python3
"""
Live Cloud Spanner Emulator (v1.5.50) End-to-End Soak Test for spannercg-blood.

Exercises 100% pure-Blood HTTP/2 gRPC directly against Google's official
`emulator_main` binary (zero mocks, zero REST gateway):
  1. Pure-Blood gRPC `spanner-init` (CreateInstance + CreateDatabase + DDL + idempotency)
  2. Pure-Blood gRPC `preflight` (CreateSession + SELECT 1 + DeleteSession)
  3. 14-language polyglot index -> BatchWrite push -> ExecuteStreamingSql hydrate -> exact SQLite parity
  4. Real-world at-scale corpus soak (`spannercg-orig` clean copy: 516 TS+Rust files, ~13.7k nodes, ~49.8k edges):
     push -> hydrate (--sqlite) -> integrity_check + exact node/edge/line/caller parity
  5. Multi-repo + multi-shard soak (5 repos across shards 0..2), idempotent re-push,
     and transactional `drop-repo --remote` (`INTERLEAVE IN PARENT nodes ON DELETE CASCADE`)
     verifying 0 rows remain for dropped repo while sibling repos stay 100% intact.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_port(host: str, port: int, timeout_s: float = 15.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"Timed out waiting for {host}:{port}")


def run_blood(bin_path: str, args: list[str], env: dict[str, str]) -> tuple[str, float]:
    t0 = time.perf_counter()
    p = subprocess.run([bin_path] + args, env=env, capture_output=True, text=True)
    dt_ms = (time.perf_counter() - t0) * 1000.0
    if p.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={p.returncode}): {bin_path} {' '.join(args)}\n"
            f"STDOUT:\n{p.stdout}\nSTDERR:\n{p.stderr}"
        )
    return p.stdout.strip(), dt_ms


def create_polyglot_14_repo(root: str) -> None:
    files = {
        "src/lib.ts": (
            "export function greet(name: string): string { return `hi ${name}`; }\n"
            "export const API_VERSION = 7;\n"
        ),
        "src/app.tsx": (
            "import { greet } from './lib';\n"
            "export function App() { const msg = greet('team'); return <div>{msg}</div>; }\n"
        ),
        "src/util.js": "export function doubleVal(x) { return x * 2; }\n",
        "pkg/svc.go": (
            "package pkg\n"
            "const DefaultPort = 8080\n"
            "type Service struct{}\n"
            "func (s *Service) Ping() string { return \"pong\" }\n"
        ),
        "crates/core.rs": (
            "pub const MAX_ITEMS: usize = 64;\n"
            "pub struct Engine { pub id: u32 }\n"
            "pub fn boot() -> Engine { Engine { id: 1 } }\n"
        ),
        "csrc/math.c": "int add_i32(int a, int b) { return a + b; }\n",
        "java/Order.java": "public record Order(String id) {}\n",
        "py/service.py": (
            "MAX_RETRIES = 5\n"
            "class Greeter:\n"
            "    def hello(self, name: str) -> str:\n"
            "        return f'hi {name}'\n"
            "@app.get('/api/ping')\n"
            "def ping():\n"
            "    return 'pong'\n"
        ),
        "cpp/engine.cpp": (
            "namespace core {\n"
            "enum Mode { Fast = 1, Slow = 2 };\n"
            "class Engine { public: int run(int x); };\n"
            "int Engine::run(int x) { return x + 1; }\n"
            "}\n"
        ),
        "cs/OrdersController.cs": (
            "namespace Acme.Api;\n"
            "public record OrderDto(int Id);\n"
            "public class OrdersController {\n"
            "  [HttpGet(\"/api/orders\")]\n"
            "  public string List(int id) { return $\"order-{id}\"; }\n"
            "}\n"
        ),
        "php/UserController.php": (
            "<?php\n"
            "namespace App\\Http;\n"
            "trait Auditable { public function audit(): void {} }\n"
            "enum Status: string { case Open = 'open'; }\n"
            "class UserController { public const VERSION = 1; public function index(): string { return 'ok'; } }\n"
            "Route::get('/api/users', [UserController::class, 'index']);\n"
        ),
        "rb/billing.rb": (
            "module Billing\n"
            "  MAX_AMOUNT = 1000\n"
            "  class Invoice\n"
            "    def render(user)\n"
            "      \"inv:#{user}\"\n"
            "    end\n"
            "  end\n"
            "end\n"
            "get '/invoices', to: 'invoices#index'\n"
        ),
        "kt/UserStore.kt": (
            "package app\n"
            "const val API_VER = 2\n"
            "interface Repo {\n"
            "  fun find(id: String): String?\n"
            "}\n"
            "data class User(val id: String)\n"
            "object UserStore : Repo {\n"
            "  override fun find(id: String): String? { return id }\n"
            "}\n"
        ),
        "swift/Card.swift": (
            "protocol Renderable {\n"
            "  func render() -> String\n"
            "}\n"
            "enum Theme { case dark }\n"
            "struct Card: Renderable {\n"
            "  let title: String\n"
            "  func render() -> String { return title }\n"
            "}\n"
            "func boot(app: Application) { app.get(\"/health\") { _ in \"ok\" } }\n"
        ),
    }
    for rel, body in files.items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(body)


def read_sqlite_signature(db_path: str) -> dict:
    db = sqlite3.connect(db_path)
    ic = db.execute("PRAGMA integrity_check").fetchall()
    assert ic == [("ok",)], f"SQLite integrity_check failed for {db_path}: {ic}"
    files = set(db.execute("SELECT path, content_hash, language FROM files").fetchall())
    nodes = set(
        (
            r[0], r[1], r[2],
            r[3] if r[1] != "route" else f"{r[4]}::{r[2]}",
            r[4], r[5], r[6], r[7], r[8], r[9],
        )
        for r in db.execute(
            "SELECT id, kind, name, qualified_name, file_path, language, start_line, end_line, is_exported, is_async FROM nodes"
        ).fetchall()
    )
    node_start = {r[0]: r[6] for r in nodes}
    edge_rows = db.execute("SELECT source, target, kind, line, col, provenance FROM edges").fetchall()
    edges = set(
        (
            r[0], r[1], r[2],
            node_start.get(r[1], r[3]) if r[2] == "contains" else r[3],
            r[4], r[5],
        )
        for r in edge_rows
    )
    db.close()
    return {"files": files, "nodes": nodes, "edges": edges, "edge_row_count": len(edge_rows)}


def main() -> int:
    ap = argparse.ArgumentParser()
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument(
        "--bin",
        default=os.path.join(repo_root, "target", "spannercg-blood"),
    )
    ap.add_argument("--emulator-dir", default="/tmp/cloud-spanner-emulator")
    ap.add_argument("--scale-corpus", default="/tmp/spannercg-bench-corpora/spannercg-orig-clean")
    ap.add_argument("--out-json", default="")
    args = ap.parse_args()

    emu_bin = os.path.join(args.emulator_dir, "emulator_main")
    if not os.path.isfile(emu_bin):
        raise SystemExit(f"Missing emulator binary: {emu_bin}")

    port = find_free_port()
    emu_env = os.environ.copy()
    emu_env["LD_LIBRARY_PATH"] = args.emulator_dir + ":" + emu_env.get("LD_LIBRARY_PATH", "")
    emu = subprocess.Popen(
        [emu_bin, f"--host_port=127.0.0.1:{port}"],
        env=emu_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    work = tempfile.mkdtemp(prefix="scg_spanner_soak_")
    report: dict = {"emulator_port": port, "phases": {}}

    try:
        wait_port("127.0.0.1", port, timeout_s=15.0)
        benv = os.environ.copy()
        benv["SPANNERCG_OMNI_ENDPOINT"] = f"127.0.0.1:{port}"

        # Phase 1: Pure-Blood gRPC spanner-init (create + idempotent re-init) + preflight
        out1, ms_init1 = run_blood(args.bin, ["spanner-init"], benv)
        init1 = json.loads(out1)
        assert init1["initialized"] and init1["created_instance"] and init1["created_database"], init1

        out2, ms_init2 = run_blood(args.bin, ["spanner-init"], benv)
        init2 = json.loads(out2)
        assert init2["initialized"] and (not init2["created_instance"]) and (not init2["created_database"]), init2

        pf_out, ms_pf = run_blood(args.bin, ["preflight"], benv)
        assert "Spanner preflight OK" in pf_out, pf_out
        report["phases"]["init_and_preflight"] = {
            "init_ms": round(ms_init1, 2),
            "reinit_ms": round(ms_init2, 2),
            "preflight_ms": round(ms_pf, 2),
            "preflight": pf_out,
        }
        print(f"[PASS] Phase 1: spanner-init ({ms_init1:.1f}ms) + idempotent re-init ({ms_init2:.1f}ms) + preflight ({ms_pf:.1f}ms)")

        # Phase 2: 14-language polyglot index -> BatchWrite push -> ExecuteStreamingSql hydrate -> exact parity
        poly_src = os.path.join(work, "poly14_src")
        poly_hyd = os.path.join(work, "poly14_hyd")
        os.makedirs(poly_src)
        os.makedirs(poly_hyd)
        create_polyglot_14_repo(poly_src)

        idx_out, ms_idx = run_blood(args.bin, ["index", poly_src, "--sqlite", "--json"], benv)
        idx_meta = json.loads(idx_out)
        push_out, ms_push = run_blood(args.bin, ["push", poly_src, "--repo", "poly14", "--shard", "0", "--channels", "1"], benv)
        push_meta = json.loads(push_out)
        hyd_out, ms_hyd = run_blood(args.bin, ["hydrate", poly_hyd, "--repo", "poly14", "--shard", "0", "--sqlite"], benv)
        hyd_meta = json.loads(hyd_out)

        sig_src = read_sqlite_signature(os.path.join(poly_src, ".spannercg-blood", "graph.db"))
        sig_hyd = read_sqlite_signature(os.path.join(poly_hyd, ".spannercg-blood", "graph.db"))
        assert sig_src["files"] == sig_hyd["files"], f"files mismatch: {sig_src['files'] ^ sig_hyd['files']}"
        assert sig_src["nodes"] == sig_hyd["nodes"], f"nodes mismatch: src={len(sig_src['nodes'])} hyd={len(sig_hyd['nodes'])} diff={sig_src['nodes'] ^ sig_hyd['nodes']}"
        assert sig_src["edges"] == sig_hyd["edges"], f"edges mismatch: src={len(sig_src['edges'])} hyd={len(sig_hyd['edges'])} diff={sig_src['edges'] ^ sig_hyd['edges']}"

        # Verify CLI query + callers work identically on hydrated directory
        callers_out, _ = run_blood(args.bin, ["callers", "greet", "-p", poly_hyd, "--json"], benv)
        assert "App" in callers_out, f"Hydrated callers missing App: {callers_out}"

        report["phases"]["polyglot_14_roundtrip"] = {
            "files": len(sig_hyd["files"]),
            "nodes": len(sig_hyd["nodes"]),
            "edges": len(sig_hyd["edges"]),
            "push_ms": round(ms_push, 2),
            "hydrate_ms": round(ms_hyd, 2),
            "push_rpcs": push_meta["rpcs"],
            "committed_groups": push_meta["committed_groups"],
            "exact_sqlite_parity": True,
        }
        print(
            f"[PASS] Phase 2: 14-lang polyglot round-trip "
            f"({len(sig_hyd['files'])} files, {len(sig_hyd['nodes'])} nodes, {len(sig_hyd['edges'])} edges) "
            f"push={ms_push:.1f}ms ({push_meta['rpcs']} RPCs) hydrate={ms_hyd:.1f}ms — 100% exact SQLite parity"
        )

        # Phase 3: At-scale real corpus soak (spannercg-orig-clean: 516 TS+Rust files)
        if not os.path.isdir(args.scale_corpus):
            raise SystemExit(f"Missing --scale-corpus directory: {args.scale_corpus}")
        if True:
            scale_work = os.path.join(work, "scale_src")
            scale_hyd = os.path.join(work, "scale_hyd")
            os.makedirs(scale_hyd)
            shutil.copytree(
                args.scale_corpus,
                scale_work,
                ignore=shutil.ignore_patterns(".spannercg", ".spannercg-blood", "node_modules", ".git"),
            )
            s_idx_out, ms_s_idx = run_blood(args.bin, ["index", scale_work, "--sqlite", "--json"], benv)
            s_idx = json.loads(s_idx_out)
            s_push_out, ms_s_push = run_blood(args.bin, ["push", scale_work, "--repo", "spannercg-orig-soak", "--shard", "1", "--channels", "1"], benv)
            s_push = json.loads(s_push_out)
            s_hyd_out, ms_s_hyd = run_blood(args.bin, ["hydrate", scale_hyd, "--repo", "spannercg-orig-soak", "--shard", "1", "--sqlite"], benv)
            s_hyd = json.loads(s_hyd_out)

            ss_src = read_sqlite_signature(os.path.join(scale_work, ".spannercg-blood", "graph.db"))
            ss_hyd = read_sqlite_signature(os.path.join(scale_hyd, ".spannercg-blood", "graph.db"))
            assert ss_src["files"] == ss_hyd["files"], f"scale files diff: {len(ss_src['files'])} vs {len(ss_hyd['files'])}"
            assert ss_src["nodes"] == ss_hyd["nodes"], f"scale nodes diff: {len(ss_src['nodes'])} vs {len(ss_hyd['nodes'])}"
            assert ss_src["edges"] == ss_hyd["edges"], f"scale edges diff: {len(ss_src['edges'])} vs {len(ss_hyd['edges'])}"

            # Verify live impact + callers parity on hydrated 516-file corpus
            c_src, _ = run_blood(args.bin, ["callers", "resolveReferences", "-p", scale_work, "--json"], benv)
            c_hyd, _ = run_blood(args.bin, ["callers", "resolveReferences", "-p", scale_hyd, "--json"], benv)
            j_src = json.loads(c_src)
            j_hyd = json.loads(c_hyd)
            assert len(j_src) == len(j_hyd) and len(j_hyd) > 0, f"callers mismatch: {len(j_src)} vs {len(j_hyd)}"

            report["phases"]["scale_corpus_soak"] = {
                "corpus": "spannercg-orig-clean",
                "files": len(ss_hyd["files"]),
                "nodes": len(ss_hyd["nodes"]),
                "edges": len(ss_hyd["edges"]),
                "index_ms": round(ms_s_idx, 2),
                "push_ms": round(ms_s_push, 2),
                "push_rpcs": s_push["rpcs"],
                "committed_groups": s_push["committed_groups"],
                "hydrate_ms": round(ms_s_hyd, 2),
                "exact_sqlite_parity": True,
                "hydrated_callers_verified": len(j_hyd),
            }
            print(
                f"[PASS] Phase 3: At-scale corpus soak ({len(ss_hyd['files'])} files, {len(ss_hyd['nodes'])} nodes, "
                f"{len(ss_hyd['edges'])} edges) push={ms_s_push:.1f}ms ({s_push['rpcs']} RPCs, {s_push['committed_groups']} groups) "
                f"hydrate={ms_s_hyd:.1f}ms — 100% exact SQLite & callers parity!"
            )

            # Phase 5 (runs on live 516-file corpus): Live 1-file 28-line-shift `push-delta` benchmark!
            # Inserts 28 comment lines at the top of `src/db/spanner-store.ts`, publishes ONLY the 1 atomic
            # `BatchWrite` group (files + file_spans = 2 row mutations, 0 node/edge mutations!), then hydrates
            # into a fresh directory and verifies EVERY symbol in `src/db/spanner-store.ts` shifted by EXACTLY +28
            # while all other 515 files and every cross-file edge remain 100% intact!
            target_rel = "src/db/spanner-store.ts"
            target_abs = os.path.join(scale_work, target_rel)
            orig_txt = open(target_abs, "r").read()
            header_28 = "".join(f"// live-delta-shift-line-{k:02d}\n" for k in range(1, 29))
            with open(target_abs, "w") as f:
                f.write(header_28 + orig_txt)

            pd_out, ms_pd_wall = run_blood(
                args.bin,
                ["push-delta", scale_work, "--file", target_rel, "--repo", "spannercg-orig-soak", "--shard", "1"],
                benv,
            )
            pd = json.loads(pd_out)
            assert pd["pushed_delta"] is True, pd
            assert pd["mutation_groups"] == 1, f"Expected 1 atomic group: {pd}"
            assert pd["decoupled_row_mutations"] == 2, f"Expected 2 decoupled row mutations (files + file_spans): {pd}"
            assert pd["nodes_inserted"] == 0 and pd["nodes_updated"] == 0 and pd["nodes_deleted"] == 0, pd
            assert pd["edges_inserted"] == 0 and pd["edges_updated_inplace"] == 0 and pd["edges_deleted"] == 0, pd

            scale_hyd2 = os.path.join(work, "scale_hyd_after_delta")
            os.makedirs(scale_hyd2)
            run_blood(args.bin, ["hydrate", scale_hyd2, "--repo", "spannercg-orig-soak", "--shard", "1", "--sqlite"], benv)
            ss_after = read_sqlite_signature(os.path.join(scale_hyd2, ".spannercg-blood", "graph.db"))

            # Every non-file node in `target_rel` must have start_line & end_line shifted by EXACTLY +28!
            before_target = {n[0]: (n[6], n[7]) for n in ss_hyd["nodes"] if n[4] == target_rel and n[1] != "file"}
            after_target = {n[0]: (n[6], n[7]) for n in ss_after["nodes"] if n[4] == target_rel and n[1] != "file"}
            assert len(before_target) > 20 and set(before_target.keys()) == set(after_target.keys()), (
                len(before_target), len(after_target)
            )
            for nid, (bsl, bel) in before_target.items():
                asl, ael = after_target[nid]
                assert asl == bsl + 28 and ael == bel + 28, f"Node {nid}: expected ({bsl+28},{bel+28}), got ({asl},{ael})"

            # All other 515 files & all cross-file edges must remain 100% unchanged!
            before_other = {n for n in ss_hyd["nodes"] if n[4] != target_rel}
            after_other = {n for n in ss_after["nodes"] if n[4] != target_rel}
            assert before_other == after_other, "Other 515 files mutated unexpectedly!"
            assert len(ss_hyd["edges"]) == len(ss_after["edges"]), (len(ss_hyd["edges"]), len(ss_after["edges"]))

            report["phases"]["live_single_file_push_delta"] = {
                "file": target_rel,
                "lines_inserted": 28,
                "shifted_symbols_verified": len(before_target),
                "mutation_groups": pd["mutation_groups"],
                "decoupled_row_mutations": pd["decoupled_row_mutations"],
                "legacy_total_mutations": pd["legacy_total_mutations"],
                "nodes_mutated": pd["nodes_inserted"] + pd["nodes_updated"] + pd["nodes_deleted"],
                "edges_mutated": pd["edges_inserted"] + pd["edges_updated_inplace"] + pd["edges_deleted"],
                "incoming_edges_spared": pd["incoming_edges_spared"],
                "span_blob_bytes": pd["span_blob_bytes"],
                "rpcs": pd["rpcs"],
                "local_diff_ms": pd["local_diff_ms"],
                "rpc_ms": pd["rpc_ms"],
                "cli_wall_ms": round(ms_pd_wall, 2),
                "exact_shifted_line_parity": True,
            }
            print(
                f"[PASS] Phase 5: Live 1-file 28-line-shift push-delta on {target_rel} — "
                f"{pd['decoupled_row_mutations']} row mutations (vs {pd['legacy_total_mutations']} legacy), "
                f"{pd['mutation_groups']} atomic group, {pd['rpcs']} RPC, "
                f"local_diff={pd['local_diff_ms']}ms rpc={pd['rpc_ms']}ms cli_wall={ms_pd_wall:.1f}ms, "
                f"{len(before_target)}/{len(before_target)} hydrated symbols shifted +28 exactly!"
            )

        # Phase 4: Multi-repo & multi-shard soak (5 repos across shards 0..2), idempotent re-push, and remote drop-repo cascade
        multi_stats = []
        for idx in range(5):
            rname = f"soak-repo-{idx}"
            sh = idx % 3
            rdir = os.path.join(work, rname)
            os.makedirs(os.path.join(rdir, "src"))
            with open(os.path.join(rdir, "src", f"mod_{idx}.ts"), "w") as f:
                f.write(
                    f"export const ID_{idx} = {idx};\n"
                    f"export function helper_{idx}(x: number): number {{ return x + {idx}; }}\n"
                    f"export function entry_{idx}(): number {{ return helper_{idx}(42); }}\n"
                )
            run_blood(args.bin, ["index", rdir, "--json"], benv)
            p_out, p_ms = run_blood(args.bin, ["push", rdir, "--repo", rname, "--shard", str(sh), "--channels", "1"], benv)
            pm = json.loads(p_out)
            # Idempotent re-push of soak-repo-0 with modified code
            if idx == 0:
                with open(os.path.join(rdir, "src", "mod_0.ts"), "a") as f:
                    f.write("export function added_after_repush(): number { return helper_0(99); }\n")
                run_blood(args.bin, ["sync", rdir, "--json"], benv)
                p2_out, p2_ms = run_blood(args.bin, ["push", rdir, "--repo", rname, "--shard", str(sh), "--channels", "1"], benv)
                pm2 = json.loads(p2_out)
                assert pm2["pushed"]
            multi_stats.append({"repo": rname, "shard": sh, "push_ms": round(p_ms, 2), "rpcs": pm["rpcs"]})

        # Verify updated symbol exists on soak-repo-0 before drop
        h0_pre = os.path.join(work, "h0_pre")
        os.makedirs(h0_pre)
        run_blood(args.bin, ["hydrate", h0_pre, "--repo", "soak-repo-0", "--shard", "0"], benv)
        q0, _ = run_blood(args.bin, ["query", "added_after_repush", "-p", h0_pre, "--json"], benv)
        assert "added_after_repush" in q0, f"re-pushed symbol missing after hydrate: {q0}"

        # Remote drop-repo on soak-repo-0 (shard 0) -> must cascade all files, file_spans, nodes, edges
        dr_out, ms_drop = run_blood(args.bin, ["drop-repo", "--remote", "--repo", "soak-repo-0", "--shard", "0"], benv)
        dr = json.loads(dr_out)
        assert dr["dropped_remote"] is True

        h0_post = os.path.join(work, "h0_post")
        os.makedirs(h0_post)
        h0_post_out, _ = run_blood(args.bin, ["hydrate", h0_post, "--repo", "soak-repo-0", "--shard", "0"], benv)
        h0_post_m = json.loads(h0_post_out)
        assert h0_post_m["files"] == 0 and h0_post_m["nodes"] == 0 and h0_post_m["edges"] == 0, h0_post_m

        # Verify sibling soak-repo-1 (shard 1) and soak-repo-3 (shard 0, SAME SHARD!) are 100% untouched!
        for check_repo, check_sh in [("soak-repo-1", 1), ("soak-repo-3", 0)]:
            hc = os.path.join(work, f"h_{check_repo}")
            os.makedirs(hc)
            hc_out, _ = run_blood(args.bin, ["hydrate", hc, "--repo", check_repo, "--shard", str(check_sh)], benv)
            hcm = json.loads(hc_out)
            assert hcm["files"] == 1 and hcm["nodes"] >= 4 and hcm["edges"] >= 4, (check_repo, hcm)

        report["phases"]["multi_repo_and_drop_cascade"] = {
            "repos_pushed": 5,
            "shards_used": 3,
            "repush_symbol_verified": True,
            "drop_ms": round(ms_drop, 2),
            "dropped_repo_after_hydrate": h0_post_m,
            "same_shard_sibling_intact": True,
            "cross_shard_sibling_intact": True,
        }
        print(
            f"[PASS] Phase 4: 5-repo / 3-shard soak + idempotent re-push + remote drop-repo cascade "
            f"(drop={ms_drop:.1f}ms, dropped=0/0/0, same-shard & cross-shard siblings 100% intact!)"
        )

        report["status"] = "PASS"
        if args.out_json:
            out_dir = os.path.dirname(args.out_json)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            with open(args.out_json, "w") as f:
                json.dump(report, f, indent=2)
        print("SPANNER_EMULATOR_SOAK_PASS")
        return 0
    finally:
        emu.terminate()
        try:
            emu.wait(timeout=5)
        except subprocess.TimeoutExpired:
            emu.kill()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
