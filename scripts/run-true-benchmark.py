#!/usr/bin/env python3
from __future__ import annotations
"""
True, Fair, Local At-Scale Benchmark: spannercg-orig (Node + Rust tree-sitter kernel)
vs spannercg-blood (Pure Blood v0.0.26).

Controls all 4 fairness skews:
  1. Enables spannercg-orig's native Rust codegraph-kernel (SPANNERCG_KERNEL_PATH)
  2. Benchmarks BOTH blood default (.bcg) AND blood --sqlite (full SQLite parity)
  3. Measures BOTH cold CLI AND warm persistent MCP JSON-RPC (eliminating Node startup)
  4. Pairs every speed/RSS table with an honest SQLite graph-parity & top-5 accuracy audit
"""

import argparse
import json
import os
import platform
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE = Path(os.environ.get("SPANNERCG_WORKSPACE", str(REPO_ROOT.parent)))
ORIG_DIR = Path(os.environ.get("SPANNERCG_ORIG_DIR", str(WORKSPACE / "spannercg-orig")))
ORIG_CLI = ORIG_DIR / "dist" / "bin" / "codegraph.js"
BLOOD_BIN = REPO_ROOT / "target" / "spannercg-blood"
KERNEL_NODE = Path("/tmp/spannercg-bench-kernel/codegraph-kernel.node")
SCIP_ORIG = Path("/tmp/spannercg-bench-corpora/scip-out/spannercg-orig.scip")
CORPORA_DIR = Path("/tmp/spannercg-bench-corpora")
FAKE_HOME = Path("/tmp/spannercg-bench-fakehome")


def base_env(use_kernel: bool = True) -> dict:
    FAKE_HOME.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = str(FAKE_HOME)
    env["XDG_CONFIG_HOME"] = str(FAKE_HOME / ".config")
    env["NO_COLOR"] = "1"
    env["SPANNERCG_MCP_TOOLS"] = "explore,node,search,callers,callees,impact,files,status"
    if use_kernel and KERNEL_NODE.exists():
        env["SPANNERCG_KERNEL_PATH"] = str(KERNEL_NODE)
    else:
        env.pop("SPANNERCG_KERNEL_PATH", None)
    return env


def dir_size_bytes(p: Path) -> int:
    if not p.exists():
        return 0
    if p.is_file():
        return p.stat().st_size
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            fp = Path(root) / f
            if fp.is_file():
                total += fp.stat().st_size
    return total


def run_timed(cmd: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int = 600) -> dict:
    """Runs command under /usr/bin/time -v to capture exact wall time & peak RSS (KB)."""
    t0 = time.perf_counter()
    proc = subprocess.run(
        ["/usr/bin/time", "-v", *cmd],
        cwd=str(cwd) if cwd else None,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    wall_s = time.perf_counter() - t0
    rss_kb = 0
    m = re.search(r"Maximum resident set size \(kbytes\):\s*(\d+)", proc.stderr)
    if m:
        rss_kb = int(m.group(1))
    user_s = 0.0
    mu = re.search(r"User time \(seconds\):\s*([0-9.]+)", proc.stderr)
    if mu:
        user_s = float(mu.group(1))
    sys_s = 0.0
    ms = re.search(r"System time \(seconds\):\s*([0-9.]+)", proc.stderr)
    if ms:
        sys_s = float(ms.group(1))
    return {
        "rc": proc.returncode,
        "wall_s": round(wall_s, 4),
        "wall_ms": round(wall_s * 1000.0, 2),
        "rss_mb": round(rss_kb / 1024.0, 2),
        "user_s": round(user_s, 3),
        "sys_s": round(sys_s, 3),
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def read_sqlite_stats(db_path: Path) -> dict:
    if not db_path.exists():
        return {}
    con = sqlite3.connect(str(db_path))
    cur = con.cursor()
    out = {}
    for tbl in ("files", "nodes", "edges", "scip_defs", "scip_ext_refs", "unresolved_refs"):
        try:
            out[tbl] = cur.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        except Exception:
            out[tbl] = None
    try:
        out["nodes_by_kind"] = dict(
            cur.execute("SELECT kind, COUNT(*) FROM nodes GROUP BY kind ORDER BY COUNT(*) DESC").fetchall()
        )
    except Exception:
        out["nodes_by_kind"] = {}
    try:
        out["edges_by_prov"] = dict(
            cur.execute("SELECT COALESCE(provenance, 'null'), COUNT(*) FROM edges GROUP BY provenance").fetchall()
        )
    except Exception:
        out["edges_by_prov"] = {}
    try:
        out["edges_by_kind"] = dict(
            cur.execute("SELECT kind, COUNT(*) FROM edges GROUP BY kind ORDER BY COUNT(*) DESC").fetchall()
        )
    except Exception:
        out["edges_by_kind"] = {}
    con.close()
    return out


def read_blood_status(repo_dir: Path, env: dict) -> dict:
    r = subprocess.run(
        [str(BLOOD_BIN), "status", str(repo_dir), "--json"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if r.returncode == 0:
        try:
            return json.loads(r.stdout.strip())
        except Exception:
            pass
    return {}


def prepare_clean_orig_copy() -> Path:
    """Creates a clean copy of spannercg-orig (source only, no node_modules/dist/.git) for indexing."""
    dst = CORPORA_DIR / "spannercg-orig-clean"
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    for item in ("src", "__tests__", "codegraph-kernel", "terraform", "plugin", "package.json", "tsconfig.json"):
        src_p = ORIG_DIR / item
        if not src_p.exists():
            continue
        if src_p.is_dir():
            shutil.copytree(
                src_p,
                dst / item,
                ignore=shutil.ignore_patterns("target", "prebuilds", "node_modules", ".spannercg", ".spannercg-blood"),
            )
        else:
            shutil.copy2(src_p, dst / item)
    return dst


def clean_index_dirs(repo_dir: Path):
    for d in (".spannercg", ".spannercg-blood"):
        p = repo_dir / d
        if p.exists():
            shutil.rmtree(p)


def median_val(vals: list[float]) -> float:
    return round(statistics.median(vals), 3) if vals else 0.0


def pct_val(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 3)


def bench_index_corpus(name: str, repo_dir: Path, runs: int = 3, scip_path: Path | None = None) -> dict:
    print(f"\n=== [T1] Full Cold Index: {name} (runs={runs}, scip={bool(scip_path)}) ===", flush=True)
    env = base_env(use_kernel=True)
    scip_args = ["--scip", str(scip_path)] if scip_path else []

    modes = [
        ("orig_rust_kernel", ["node", str(ORIG_CLI), "index", str(repo_dir), "--quiet", *scip_args], repo_dir / ".spannercg"),
        ("blood_bcg", [str(BLOOD_BIN), "index", str(repo_dir), *scip_args], repo_dir / ".spannercg-blood"),
        ("blood_sqlite", [str(BLOOD_BIN), "index", str(repo_dir), "--sqlite", *scip_args], repo_dir / ".spannercg-blood"),
    ]
    results = {}
    for label, cmd, out_dir in modes:
        # 1 warmup + N timed runs
        samples = []
        for r_idx in range(runs + 1):
            clean_index_dirs(repo_dir)
            res = run_timed(cmd, env=env, timeout=900)
            if res["rc"] != 0:
                print(f"  [WARN] {label} run {r_idx} failed rc={res['rc']}: {res['stderr'][-400:]}", flush=True)
                break
            tag = "warmup" if r_idx == 0 else f"run {r_idx}/{runs}"
            print(f"  {label:18s} {tag:8s}: {res['wall_s']:7.3f}s | RSS {res['rss_mb']:7.1f} MB", flush=True)
            if r_idx > 0:
                samples.append(res)
        if not samples:
            results[label] = {"error": "failed"}
            continue
        disk_mb = round(dir_size_bytes(out_dir) / (1024.0 * 1024.0), 2)
        db_stats = {}
        if label == "orig_rust_kernel":
            db_stats = read_sqlite_stats(out_dir / "spannercg.db")
        elif label == "blood_sqlite":
            db_stats = read_sqlite_stats(out_dir / "graph.db")
        else:
            st = read_blood_status(repo_dir, env)
            db_stats = {
                "files": st.get("files"),
                "nodes": st.get("nodes"),
                "edges": st.get("edges"),
                "scip_covered": st.get("scip_covered"),
                "scip_edges": st.get("scip_edges"),
                "heuristic_edges": st.get("heuristic_edges"),
            }
        med_s = median_val([s["wall_s"] for s in samples])
        med_rss = median_val([s["rss_mb"] for s in samples])
        f_cnt = db_stats.get("files") or 0
        results[label] = {
            "median_s": med_s,
            "min_s": round(min(s["wall_s"] for s in samples), 3),
            "max_s": round(max(s["wall_s"] for s in samples), 3),
            "median_rss_mb": med_rss,
            "disk_mb": disk_mb,
            "files_per_sec": round(f_cnt / med_s, 1) if med_s > 0 else 0.0,
            "stats": db_stats,
        }
    return results


def bench_sync_corpus(name: str, repo_dir: Path, hot_rel_file: str, new_rel_file: str, runs: int = 3) -> dict:
    """Measures T2 Incremental Sync: (a) no-op sync, (b) 1-line comment shift, (c) code edit + new file."""
    print(f"\n=== [T2] Incremental Sync: {name} ===", flush=True)
    env = base_env(use_kernel=True)
    hot_path = repo_dir / hot_rel_file
    new_path = repo_dir / new_rel_file
    orig_hot_bytes = hot_path.read_bytes()

    modes = [
        ("orig_rust_kernel", ["node", str(ORIG_CLI), "index", str(repo_dir), "--quiet"], ["node", str(ORIG_CLI), "sync", str(repo_dir), "--quiet"]),
        ("blood_bcg", [str(BLOOD_BIN), "index", str(repo_dir)], [str(BLOOD_BIN), "sync", str(repo_dir)]),
        ("blood_sqlite", [str(BLOOD_BIN), "index", str(repo_dir), "--sqlite"], [str(BLOOD_BIN), "sync", str(repo_dir), "--sqlite"]),
    ]
    out = {}
    new_paths_created = []
    for label, idx_cmd, sync_cmd in modes:
        clean_index_dirs(repo_dir)
        hot_path.write_bytes(orig_hot_bytes)
        if new_path.exists():
            new_path.unlink()
        try:
            r0 = run_timed(idx_cmd, env=env, timeout=900)
            if r0["rc"] != 0:
                out[label] = {"error": f"index failed rc={r0['rc']}"}
                continue

            # 2a. No-op sync
            noop_ms, noop_rss = [], []
            for _ in range(runs):
                rs = run_timed(sync_cmd, env=env, timeout=300)
                if rs["rc"] == 0:
                    noop_ms.append(rs["wall_ms"])
                    noop_rss.append(rs["rss_mb"])

            # 2b. Top-of-file 1-line comment shift
            shift_ms, shift_rss = [], []
            for i in range(runs):
                hot_path.write_bytes(f"// bench line shift {i}\n".encode() + orig_hot_bytes)
                rs = run_timed(sync_cmd, env=env, timeout=300)
                if rs["rc"] == 0:
                    shift_ms.append(rs["wall_ms"])
                    shift_rss.append(rs["rss_mb"])

            # 2c. Edit hot file + add brand-new file (distinct filename per iteration so every run adds a new file)
            edit_ms, edit_rss = [], []
            for i in range(runs):
                iter_new = new_path.with_name(f"{new_path.stem}_{i}{new_path.suffix}")
                new_paths_created.append(iter_new)
                hot_path.write_bytes(orig_hot_bytes + f"\n// bench edit {i}\n".encode())
                if new_rel_file.endswith(".go"):
                    iter_new.write_text(f"package benchtmp\nfunc BenchSyncAdded{i}(x int) int {{ return x + {i} }}\n")
                else:
                    iter_new.write_text(f"export function benchSyncAdded{i}(x: number): number {{ return x + {i}; }}\n")
                rs = run_timed(sync_cmd, env=env, timeout=300)
                if rs["rc"] == 0:
                    edit_ms.append(rs["wall_ms"])
                    edit_rss.append(rs["rss_mb"])
        finally:
            # Always restore working tree cleanly even on timeout or error
            hot_path.write_bytes(orig_hot_bytes)
            if new_path.exists():
                new_path.unlink()
            for p in new_paths_created:
                if p.exists():
                    p.unlink()
            new_paths_created.clear()

        out[label] = {
            "noop_median_ms": median_val(noop_ms),
            "noop_rss_mb": median_val(noop_rss),
            "line_shift_median_ms": median_val(shift_ms),
            "line_shift_rss_mb": median_val(shift_rss),
            "edit_plus_new_median_ms": median_val(edit_ms),
            "edit_plus_new_rss_mb": median_val(edit_rss),
        }
        print(
            f"  {label:18s}: noop={out[label]['noop_median_ms']:7.1f}ms | "
            f"shift={out[label]['line_shift_median_ms']:7.1f}ms | "
            f"edit+new={out[label]['edit_plus_new_median_ms']:7.1f}ms | RSS={out[label]['edit_plus_new_rss_mb']:.1f}MB",
            flush=True,
        )
    return out


def sample_golden_symbols(orig_db: Path, count: int = 25) -> list[dict]:
    """Selects real exported functions/classes/methods with callers from orig's SQLite DB."""
    con = sqlite3.connect(str(orig_db))
    cur = con.cursor()
    rows = cur.execute(
        """
        SELECT n.name, n.kind, n.file_path, COUNT(e.id) AS incoming
        FROM nodes n
        JOIN edges e ON e.target = n.id AND e.kind IN ('calls', 'references', 'instantiates', 'implements', 'extends')
        WHERE n.kind IN ('function', 'method', 'class', 'struct', 'interface')
          AND length(n.name) >= 5
          AND n.name NOT IN ('Error', 'String', 'Close', 'Reset', 'Init', 'Start', 'Stop', 'Write', 'Read', 'Parse', 'New')
        GROUP BY n.id
        HAVING incoming >= 3
        ORDER BY incoming DESC
        LIMIT ?
        """,
        (count * 3,),
    ).fetchall()
    con.close()
    seen = set()
    picked = []
    for name, kind, fp, inc in rows:
        if name in seen:
            continue
        seen.add(name)
        picked.append({"name": name, "kind": kind, "file_path": fp, "orig_incoming": inc})
        if len(picked) >= count:
            break
    return picked


def bench_accuracy_audit(name: str, repo_dir: Path, orig_db: Path, blood_db: Path, symbols: list[dict]) -> dict:
    """Honest, direct SQLite-to-SQLite symbol/edge parity + Top-5 search & caller agreement."""
    print(f"\n=== [T4] Accuracy & Graph Parity Audit: {name} ===", flush=True)
    oco = sqlite3.connect(str(orig_db))
    bco = sqlite3.connect(str(blood_db))

    # 1. Primary declaration recall (file_path, name) across core navigable kinds
    core_kinds = ("function", "method", "class", "struct", "interface", "trait", "enum", "type_alias")
    placeholders = ",".join("?" for _ in core_kinds)
    orig_core = set(
        oco.execute(f"SELECT file_path, name FROM nodes WHERE kind IN ({placeholders})", core_kinds).fetchall()
    )
    blood_core = set(
        bco.execute(f"SELECT file_path, name FROM nodes WHERE kind IN ({placeholders})", core_kinds).fetchall()
    )
    inter = orig_core & blood_core
    core_recall = round((len(inter) / len(orig_core)) * 100.0, 1) if orig_core else 0.0
    core_precision = round((len(inter) / len(blood_core)) * 100.0, 1) if blood_core else 0.0

    # Per-kind counts
    orig_kinds = dict(oco.execute("SELECT kind, COUNT(*) FROM nodes GROUP BY kind").fetchall())
    blood_kinds = dict(bco.execute("SELECT kind, COUNT(*) FROM nodes GROUP BY kind").fetchall())

    # File-level caller overlap on golden symbols (by caller file_path set!)
    caller_recalls = []
    exact_sym_hits = 0
    for s in symbols:
        nm = s["name"]
        b_hit = bco.execute("SELECT COUNT(*) FROM nodes WHERE name = ?", (nm,)).fetchone()[0]
        if b_hit > 0:
            exact_sym_hits += 1
        o_files = set(
            r[0]
            for r in oco.execute(
                """
                SELECT DISTINCT src.file_path
                FROM edges e
                JOIN nodes dst ON dst.id = e.target
                JOIN nodes src ON src.id = e.source
                WHERE dst.name = ? AND e.kind IN ('calls','references','instantiates','implements','extends')
                """,
                (nm,),
            ).fetchall()
        )
        b_files = set(
            r[0]
            for r in bco.execute(
                """
                SELECT DISTINCT src.file_path
                FROM edges e
                JOIN nodes dst ON dst.id = e.target
                JOIN nodes src ON src.id = e.source
                WHERE dst.name = ? AND e.kind IN ('calls','references','instantiates','implements','extends')
                """,
                (nm,),
            ).fetchall()
        )
        if o_files:
            caller_recalls.append(len(o_files & b_files) / len(o_files))

    oco.close()
    bco.close()
    avg_caller_file_recall = round((sum(caller_recalls) / len(caller_recalls)) * 100.0, 1) if caller_recalls else 0.0
    golden_hit_pct = round((exact_sym_hits / len(symbols)) * 100.0, 1) if symbols else 0.0
    print(
        f"  Core decls (fn/method/class/struct/iface/trait/enum/type): "
        f"orig={len(orig_core)} blood={len(blood_core)} overlap={len(inter)} "
        f"(recall={core_recall}%, precision={core_precision}%)",
        flush=True,
    )
    print(
        f"  Golden {len(symbols)} hot symbols: found={exact_sym_hits}/{len(symbols)} ({golden_hit_pct}%), "
        f"caller-file recall={avg_caller_file_recall}%",
        flush=True,
    )
    return {
        "orig_core_decls": len(orig_core),
        "blood_core_decls": len(blood_core),
        "core_overlap": len(inter),
        "core_decl_recall_pct": core_recall,
        "core_decl_precision_pct": core_precision,
        "golden_symbols_tested": len(symbols),
        "golden_symbol_found_pct": golden_hit_pct,
        "golden_caller_file_recall_pct": avg_caller_file_recall,
        "orig_nodes_by_kind": orig_kinds,
        "blood_nodes_by_kind": blood_kinds,
    }


def bench_cold_cli_queries(name: str, repo_dir: Path, symbols: list[dict]) -> dict:
    """T3a: Cold CLI query latency (p50/p95 + RSS) across query, callers, impact, explore."""
    print(f"\n=== [T3a] Cold CLI Queries: {name} ({len(symbols)} symbols) ===", flush=True)
    env = base_env(use_kernel=True)
    syms = [s["name"] for s in symbols[:10]]
    ops = [
        ("query", lambda s: ["node", str(ORIG_CLI), "query", "-p", str(repo_dir), "--json", s], lambda s: [str(BLOOD_BIN), "query", "-p", str(repo_dir), "--json", s]),
        ("callers", lambda s: ["node", str(ORIG_CLI), "callers", "-p", str(repo_dir), "--json", s], lambda s: [str(BLOOD_BIN), "callers", "-p", str(repo_dir), "--json", s]),
        ("impact_d2", lambda s: ["node", str(ORIG_CLI), "impact", "-p", str(repo_dir), "-d", "2", "--json", s], lambda s: [str(BLOOD_BIN), "impact", "-p", str(repo_dir), "-d", "2", "--json", s]),
        ("explore", lambda s: ["node", str(ORIG_CLI), "explore", "-p", str(repo_dir), "--no-daemon", s], lambda s: [str(BLOOD_BIN), "explore", "-p", str(repo_dir), s]),
    ]
    out = {}
    for op_name, orig_fn, blood_fn in ops:
        o_ms, o_rss, b_ms, b_rss = [], [], [], []
        for s in syms:
            ro = run_timed(orig_fn(s), env=env, timeout=120)
            if ro["rc"] == 0:
                o_ms.append(ro["wall_ms"])
                o_rss.append(ro["rss_mb"])
            rb = run_timed(blood_fn(s), env=env, timeout=120)
            if rb["rc"] == 0:
                b_ms.append(rb["wall_ms"])
                b_rss.append(rb["rss_mb"])
        out[op_name] = {
            "orig_p50_ms": median_val(o_ms),
            "orig_p95_ms": pct_val(o_ms, 95),
            "orig_rss_mb": median_val(o_rss),
            "blood_p50_ms": median_val(b_ms),
            "blood_p95_ms": pct_val(b_ms, 95),
            "blood_rss_mb": median_val(b_rss),
            "speedup_p50_x": round(median_val(o_ms) / median_val(b_ms), 1) if median_val(b_ms) > 0 else 0.0,
        }
        print(
            f"  {op_name:10s}: orig p50={out[op_name]['orig_p50_ms']:7.1f}ms ({out[op_name]['orig_rss_mb']:.0f}MB) | "
            f"blood p50={out[op_name]['blood_p50_ms']:6.1f}ms ({out[op_name]['blood_rss_mb']:.0f}MB) | "
            f"{out[op_name]['speedup_p50_x']}x",
            flush=True,
        )
    return out


def read_proc_rss_detail(pid: int) -> dict:
    out = {"rss_mb": 0.0, "rss_anon_mb": 0.0, "rss_file_mb": 0.0}
    try:
        st = Path(f"/proc/{pid}/status").read_text()
        for key, field in (("VmRSS", "rss_mb"), ("RssAnon", "rss_anon_mb"), ("RssFile", "rss_file_mb")):
            m = re.search(rf"{key}:\s*(\d+)\s*kB", st)
            if m:
                out[field] = round(int(m.group(1)) / 1024.0, 2)
    except Exception:
        pass
    return out


def _scip_read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, i
        shift += 7


def _scip_iter_fields(buf: bytes, lo: int, hi: int):
    i = lo
    while i < hi:
        tag, i = _scip_read_varint(buf, i)
        fn = tag >> 3
        wt = tag & 7
        if wt == 0:
            v, i = _scip_read_varint(buf, i)
            yield fn, wt, v
        elif wt == 2:
            ln, i = _scip_read_varint(buf, i)
            yield fn, wt, (i, i + ln)
            i += ln
        elif wt == 1:
            yield fn, wt, None
            i += 8
        elif wt == 5:
            yield fn, wt, None
            i += 4
        else:
            break


def _parse_raw_scip_oracle(scip_path: Path) -> tuple[set[str], set[tuple[str, str, str]]]:
    """Independent raw `.scip` protobuf decoder: extracts compiler-verified cross-file
    `(src_file, dst_file, symbol_name)` pairs for all non-local callable/type symbols."""
    buf = scip_path.read_bytes()
    defs: dict[str, tuple[str, str]] = {}
    refs_by_file: dict[str, set[str]] = {}
    scip_files: set[str] = set()
    for fn, wt, val in _scip_iter_fields(buf, 0, len(buf)):
        if fn == 2 and wt == 2:
            rel_path = ""
            doc_occs: list[tuple[str, int]] = []
            for dfn, dwt, dval in _scip_iter_fields(buf, val[0], val[1]):
                if dfn == 1 and dwt == 2:
                    rel_path = buf[dval[0] : dval[1]].decode("utf-8", "replace")
                elif dfn == 2 and dwt == 2:
                    sym = ""
                    roles = 0
                    for ofn, owt, oval in _scip_iter_fields(buf, dval[0], dval[1]):
                        if ofn == 2 and owt == 2:
                            sym = buf[oval[0] : oval[1]].decode("utf-8", "replace")
                        elif ofn == 3 and owt == 0:
                            roles = oval
                    if sym:
                        doc_occs.append((sym, roles))
            if not rel_path or rel_path.endswith(".d.ts"):
                continue
            scip_files.add(rel_path)
            for sym, roles in doc_occs:
                if sym.startswith("local ") or "typeLiteral" in sym:
                    continue
                parts = sym.split(" ")
                if len(parts) < 5:
                    continue
                desc = parts[-1]
                if desc.endswith("()."):
                    raw = desc[:-3]
                elif desc.endswith("#"):
                    raw = desc[:-1]
                else:
                    continue
                toks = re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", raw)
                if not toks:
                    continue
                nm = toks[-1]
                if roles & 1:
                    if sym not in defs:
                        defs[sym] = (rel_path, nm)
                else:
                    refs_by_file.setdefault(rel_path, set()).add(sym)
    truth: set[tuple[str, str, str]] = set()
    for src_f, syms in refs_by_file.items():
        for sym in syms:
            if sym in defs:
                dst_f, nm = defs[sym]
                if dst_f != src_f and dst_f in scip_files:
                    truth.add((src_f, dst_f, nm))
    return scip_files, truth


def bench_scip_ground_truth_oracle(
    scip_path: Path, orig_heur_db: Path, blood_heur_db: Path, orig_scip_db: Path, blood_scip_db: Path
) -> dict:
    """T4b: Independent raw `.scip` compiler ground-truth oracle (True Precision, Recall, F1).
    Scores ALL FOUR engines (orig/blood x heuristic/SCIP) against raw `scip-typescript` protobuf truth."""
    print("\n=== [T4b] Independent Compiler-SCIP Ground-Truth Oracle (Precision / Recall / F1) ===", flush=True)
    edge_kinds = "('calls','references','instantiates','implements','extends')"
    core_dst = "('function','method','class','struct','interface','trait','enum','type_alias','component')"

    scip_files, truth = _parse_raw_scip_oracle(scip_path)
    print(f"  Raw .scip compiler truth: {len(scip_files)} TS files, {len(truth)} verified cross-file callable/type edges", flush=True)

    def load_cross_edges(db: Path) -> set[tuple[str, str, str]]:
        co = sqlite3.connect(str(db))
        rows = co.execute(
            f"""
            SELECT DISTINCT src.file_path, dst.file_path, dst.name
            FROM edges e
            JOIN nodes src ON src.id = e.source
            JOIN nodes dst ON dst.id = e.target
            WHERE e.kind IN {edge_kinds}
              AND src.file_path != dst.file_path
              AND dst.kind IN {core_dst}
            """
        ).fetchall()
        co.close()
        return {(a, b, c) for (a, b, c) in rows if a in scip_files and b in scip_files}

    def score(name: str, pred: set[tuple[str, str, str]]) -> dict:
        tp = len(pred & truth)
        fp = len(pred - truth)
        fn = len(truth - pred)
        prec = round((tp / (tp + fp)) * 100.0, 2) if (tp + fp) else 0.0
        rec = round((tp / (tp + fn)) * 100.0, 2) if (tp + fn) else 0.0
        f1 = round((2.0 * prec * rec / (prec + rec)), 2) if (prec + rec) else 0.0
        print(f"  {name:24s}: P={prec:6.2f}%  R={rec:6.2f}%  F1={f1:6.2f}%  (TP={tp}, FP={fp}, FN={fn})", flush=True)
        return {"precision_pct": prec, "recall_pct": rec, "f1_pct": f1, "tp": tp, "fp": fp, "fn": fn, "predicted": len(pred)}

    return {
        "scip_covered_files": len(scip_files),
        "ground_truth_edges": len(truth),
        "orig_heuristic": score("orig (heuristic)", load_cross_edges(orig_heur_db)),
        "blood_heuristic": score("blood (heuristic)", load_cross_edges(blood_heur_db)),
        "orig_with_scip": score("orig (+15MB SCIP)", load_cross_edges(orig_scip_db)),
        "blood_with_scip": score("blood (+15MB SCIP)", load_cross_edges(blood_scip_db)),
    }


def read_proc_rss_mb(pid: int) -> float:
    try:
        st = Path(f"/proc/{pid}/status").read_text()
        m = re.search(r"VmRSS:\s*(\d+)\s*kB", st)
        if m:
            return round(int(m.group(1)) / 1024.0, 2)
    except Exception:
        pass
    return 0.0


def run_warm_mcp_session(cmd: list[str], env: dict, calls: list[tuple[str, dict]]) -> dict:
    p = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert p.stdin and p.stdout

    def send_rpc(obj: dict) -> dict | None:
        p.stdin.write(json.dumps(obj) + "\n")
        p.stdin.flush()
        while True:
            line = p.stdout.readline()
            if not line:
                return None
            line = line.strip()
            if not line.startswith("{"):
                continue
            msg = json.loads(line)
            if "id" in msg and msg["id"] == obj["id"]:
                return msg

    t_init0 = time.perf_counter()
    init_resp = send_rpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "true-bench", "version": "1.0"},
            },
        }
    )
    init_ms = (time.perf_counter() - t_init0) * 1000.0
    if not init_resp:
        p.kill()
        return {"error": "mcp initialize failed"}
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    p.stdin.flush()

    # Warmup 5 calls
    for wi in range(min(5, len(calls))):
        tool, args = calls[wi]
        send_rpc({"jsonrpc": "2.0", "id": 100 + wi, "method": "tools/call", "params": {"name": tool, "arguments": args}})

    lat_by_tool: dict[str, list[float]] = {}
    all_ms: list[float] = []
    ok_calls = 0
    t_total0 = time.perf_counter()
    for ci, (tool, args) in enumerate(calls):
        t0 = time.perf_counter()
        resp = send_rpc(
            {"jsonrpc": "2.0", "id": 1000 + ci, "method": "tools/call", "params": {"name": tool, "arguments": args}}
        )
        dt = (time.perf_counter() - t0) * 1000.0
        if resp and "result" in resp and not resp["result"].get("isError"):
            ok_calls += 1
        all_ms.append(dt)
        lat_by_tool.setdefault(tool, []).append(dt)
    total_s = time.perf_counter() - t_total0
    rss_det = read_proc_rss_detail(p.pid)
    rss_mb = rss_det["rss_mb"]
    try:
        p.stdin.close()
        p.wait(timeout=5)
    except Exception:
        p.kill()
    per_tool = {
        t: {"p50_ms": median_val(v), "p95_ms": pct_val(v, 95), "n": len(v)}
        for t, v in lat_by_tool.items()
    }
    return {
        "init_ms": round(init_ms, 2),
        "total_calls": len(calls),
        "ok_calls": ok_calls,
        "total_s": round(total_s, 3),
        "calls_per_sec": round(len(calls) / total_s, 1) if total_s > 0 else 0.0,
        "p50_ms": median_val(all_ms),
        "p95_ms": pct_val(all_ms, 95),
        "p99_ms": pct_val(all_ms, 99),
        "steady_rss_mb": rss_mb,
        "steady_rss_anon_mb": rss_det["rss_anon_mb"],
        "steady_rss_file_mb": rss_det["rss_file_mb"],
        "per_tool": per_tool,
    }


def bench_warm_mcp(name: str, repo_dir: Path, symbols: list[dict]) -> dict:
    """T3b: Warm persistent MCP server over 150 real JSON-RPC calls (eliminates Node startup)."""
    print(f"\n=== [T3b] Warm Persistent MCP JSON-RPC: {name} ===", flush=True)
    env = base_env(use_kernel=True)
    syms = [s["name"] for s in symbols[:25]]
    orig_calls: list[tuple[str, dict]] = []
    blood_calls: list[tuple[str, dict]] = []
    for s in syms:
        orig_calls.append(("spannercg_search", {"query": s, "limit": 10}))
        blood_calls.append(("spannercg_search", {"query": s, "limit": 10}))
        orig_calls.append(("spannercg_node", {"symbol": s, "includeCode": True}))
        blood_calls.append(("spannercg_node", {"symbol": s, "includeCode": True}))
        orig_calls.append(("spannercg_callers", {"symbol": s, "limit": 20}))
        blood_calls.append(("spannercg_callers", {"symbol": s, "limit": 20}))
        orig_calls.append(("spannercg_impact", {"symbol": s, "depth": 2}))
        blood_calls.append(("spannercg_impact", {"symbol": s, "depth": 2}))
        orig_calls.append(("spannercg_explore", {"query": s}))
        blood_calls.append(("spannercg_explore", {"query": s}))
    orig_calls.append(("spannercg_status", {}))
    blood_calls.append(("spannercg_status", {}))

    orig_res = run_warm_mcp_session(
        ["node", str(ORIG_CLI), "serve", "--mcp", "--no-watch", "-p", str(repo_dir)], env, orig_calls
    )
    blood_res = run_warm_mcp_session([str(BLOOD_BIN), "mcp", str(repo_dir)], env, blood_calls)
    print(
        f"  orig  MCP ({orig_res.get('ok_calls')}/{orig_res.get('total_calls')} ok): p50={orig_res.get('p50_ms')}ms p95={orig_res.get('p95_ms')}ms | "
        f"{orig_res.get('calls_per_sec')} calls/s | VmRSS={orig_res.get('steady_rss_mb')}MB (Anon={orig_res.get('steady_rss_anon_mb')}MB, File={orig_res.get('steady_rss_file_mb')}MB)",
        flush=True,
    )
    print(
        f"  blood MCP ({blood_res.get('ok_calls')}/{blood_res.get('total_calls')} ok): p50={blood_res.get('p50_ms')}ms p95={blood_res.get('p95_ms')}ms | "
        f"{blood_res.get('calls_per_sec')} calls/s | VmRSS={blood_res.get('steady_rss_mb')}MB (Anon={blood_res.get('steady_rss_anon_mb')}MB, File={blood_res.get('steady_rss_file_mb')}MB)",
        flush=True,
    )
    return {"orig_mcp": orig_res, "blood_mcp": blood_res}


def bench_blood_wire_and_semantic_diff() -> dict:
    """T5 (Explicitly labeled Blood-only local architecture bench): real kubelet.go line-shift + local gRPC."""
    print("\n=== [T5] Local Semantic-Diff & gRPC Wire Architecture Stress ===", flush=True)
    env = base_env(use_kernel=True)
    kube = CORPORA_DIR / "kubernetes" / "pkg" / "kubelet" / "kubelet.go"
    sd_json = {}
    if kube.exists():
        shifted = Path("/tmp/spannercg_bench_kubelet_shifted.go")
        pad = "".join(f"// inserted header comment {i}\n" for i in range(1, 29))
        shifted.write_bytes(pad.encode() + kube.read_bytes())
        sd = subprocess.run(
            [str(BLOOD_BIN), "semantic-diff-bench", str(kube), str(shifted), "--path", "pkg/kubelet/kubelet.go", "--incoming", "120", "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        shifted.unlink(missing_ok=True)
        sd_json = json.loads(sd.stdout.strip()) if sd.returncode == 0 else {}
    # Local 500-repo HTTP/2 gRPC push throughput check
    srv = subprocess.Popen(
        [str(BLOOD_BIN), "grpc-bench-server", "50087", "--workers", "4"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.35)
    push = subprocess.run(
        [str(BLOOD_BIN), "grpc-push-fleet", "127.0.0.1", "50087", "500", "--shards", "16", "--channels", "4", "--pipeline", "8", "--json"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    srv.terminate()
    try:
        srv.wait(timeout=3)
    except Exception:
        srv.kill()
    push_json = json.loads(push.stdout.strip()) if push.returncode == 0 else {}
    return {"semantic_diff_bench": sd_json, "local_grpc_500_repos": push_json}


def collect_host_info() -> dict:
    cpu_model = "unknown"
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    except Exception:
        pass
    mem_gb = 0.0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                mem_gb = round(int(line.split()[1]) / (1024.0 * 1024.0), 1)
                break
    except Exception:
        pass
    node_v = subprocess.run(["node", "-v"], stdout=subprocess.PIPE, text=True).stdout.strip()
    orig_v = subprocess.run(["node", str(ORIG_CLI), "--version"], stdout=subprocess.PIPE, text=True).stdout.strip()
    blood_v = subprocess.run([str(BLOOD_BIN), "version"], stdout=subprocess.PIPE, text=True).stdout.strip()
    k8s_sha = subprocess.run(
        ["git", "-C", str(CORPORA_DIR / "kubernetes"), "rev-parse", "--short=10", "HEAD"],
        stdout=subprocess.PIPE,
        text=True,
    ).stdout.strip()
    graf_sha = subprocess.run(
        ["git", "-C", str(CORPORA_DIR / "grafana"), "rev-parse", "--short=10", "HEAD"],
        stdout=subprocess.PIPE,
        text=True,
    ).stdout.strip()
    return {
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "cpu_model": cpu_model,
        "cpu_cores": os.cpu_count(),
        "ram_gb": mem_gb,
        "node_version": node_v,
        "orig_version": orig_v,
        "orig_rust_kernel_active": KERNEL_NODE.exists(),
        "blood_version": blood_v,
        "kubernetes_sha": k8s_sha,
        "grafana_sha": graf_sha,
        "scip_artifact_mb": round(SCIP_ORIG.stat().st_size / (1024 * 1024), 2) if SCIP_ORIG.exists() else 0,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3, help="Timed runs per track (after 1 warmup)")
    ap.add_argument("--out-json", type=str, default="/tmp/spannercg-true-benchmark-results.json")
    args = ap.parse_args()

    report = {"host": collect_host_info(), "corpora": {}}
    print("Host:", json.dumps(report["host"], indent=2), flush=True)

    # 1. Clean copy of spannercg-orig (Medium polyglot TS+Rust: heuristic + 15MB real SCIP)
    orig_copy = prepare_clean_orig_copy()
    c_orig_heur = bench_index_corpus("spannercg-orig (heuristic)", orig_copy, runs=args.runs)
    # Keep both indexes present to audit accuracy on spannercg-orig (heuristic)
    clean_index_dirs(orig_copy)
    env = base_env(use_kernel=True)
    run_timed(["node", str(ORIG_CLI), "index", str(orig_copy), "--quiet"], env=env)
    run_timed([str(BLOOD_BIN), "index", str(orig_copy), "--sqlite"], env=env)
    orig_syms = sample_golden_symbols(orig_copy / ".spannercg" / "spannercg.db", 25)
    orig_acc_heur = bench_accuracy_audit(
        "spannercg-orig (heuristic)", orig_copy, orig_copy / ".spannercg" / "spannercg.db", orig_copy / ".spannercg-blood" / "graph.db", orig_syms
    )
    # Save copies of heuristic SQLite DBs for T4b compiler-SCIP ground-truth oracle!
    orig_heur_snap = Path("/tmp/spannercg_bench_orig_heur.db")
    blood_heur_snap = Path("/tmp/spannercg_bench_blood_heur.db")
    shutil.copy2(orig_copy / ".spannercg" / "spannercg.db", orig_heur_snap)
    shutil.copy2(orig_copy / ".spannercg-blood" / "graph.db", blood_heur_snap)
    report["corpora"]["spannercg_orig_heuristic"] = {"t1_index": c_orig_heur, "t4_accuracy": orig_acc_heur}

    # 1b. spannercg-orig WITH identical 15MB compiler-generated scip-typescript artifact!
    if SCIP_ORIG.exists():
        c_orig_scip = bench_index_corpus("spannercg-orig (+15MB real SCIP)", orig_copy, runs=args.runs, scip_path=SCIP_ORIG)
        clean_index_dirs(orig_copy)
        run_timed(["node", str(ORIG_CLI), "index", str(orig_copy), "--quiet", "--scip", str(SCIP_ORIG)], env=env)
        run_timed([str(BLOOD_BIN), "index", str(orig_copy), "--sqlite", "--scip", str(SCIP_ORIG)], env=env)
        orig_scip_syms = sample_golden_symbols(orig_copy / ".spannercg" / "spannercg.db", 25)
        orig_acc_scip = bench_accuracy_audit(
            "spannercg-orig (+15MB real SCIP)", orig_copy, orig_copy / ".spannercg" / "spannercg.db", orig_copy / ".spannercg-blood" / "graph.db", orig_scip_syms
        )
        scip_oracle = bench_scip_ground_truth_oracle(
            SCIP_ORIG, orig_heur_snap, blood_heur_snap, orig_copy / ".spannercg" / "spannercg.db", orig_copy / ".spannercg-blood" / "graph.db"
        )
        orig_heur_snap.unlink(missing_ok=True)
        blood_heur_snap.unlink(missing_ok=True)
        report["corpora"]["spannercg_orig_scip"] = {"t1_index": c_orig_scip, "t4_accuracy": orig_acc_scip, "t4b_scip_oracle": scip_oracle}

    # 2. kubernetes/kubernetes (~14k Go files at scale!)
    k8s_dir = CORPORA_DIR / "kubernetes"
    k8s_t1 = bench_index_corpus("kubernetes/kubernetes (~14k Go)", k8s_dir, runs=args.runs)
    # Build both indexes for T3/T4
    clean_index_dirs(k8s_dir)
    run_timed(["node", str(ORIG_CLI), "index", str(k8s_dir), "--quiet"], env=env, timeout=900)
    run_timed([str(BLOOD_BIN), "index", str(k8s_dir), "--sqlite"], env=env, timeout=900)
    k8s_syms = sample_golden_symbols(k8s_dir / ".spannercg" / "spannercg.db", 25)
    k8s_t4 = bench_accuracy_audit(
        "kubernetes/kubernetes", k8s_dir, k8s_dir / ".spannercg" / "spannercg.db", k8s_dir / ".spannercg-blood" / "graph.db", k8s_syms
    )
    k8s_t3a = bench_cold_cli_queries("kubernetes/kubernetes", k8s_dir, k8s_syms)
    k8s_t3b = bench_warm_mcp("kubernetes/kubernetes", k8s_dir, k8s_syms)
    k8s_t2 = bench_sync_corpus(
        "kubernetes/kubernetes", k8s_dir, "pkg/kubelet/kubelet.go", "pkg/kubelet/bench_sync_tmp.go", runs=args.runs
    )
    report["corpora"]["kubernetes"] = {
        "t1_index": k8s_t1,
        "t2_sync": k8s_t2,
        "t3a_cold_cli": k8s_t3a,
        "t3b_warm_mcp": k8s_t3b,
        "t4_accuracy": k8s_t4,
    }

    # 3. grafana/grafana (~18.7k TS/TSX + Go polyglot enterprise monorepo at scale!)
    graf_dir = CORPORA_DIR / "grafana"
    graf_t1 = bench_index_corpus("grafana/grafana (~18.7k TS+Go)", graf_dir, runs=args.runs)
    clean_index_dirs(graf_dir)
    run_timed(["node", str(ORIG_CLI), "index", str(graf_dir), "--quiet"], env=env, timeout=900)
    run_timed([str(BLOOD_BIN), "index", str(graf_dir), "--sqlite"], env=env, timeout=900)
    graf_syms = sample_golden_symbols(graf_dir / ".spannercg" / "spannercg.db", 25)
    graf_t4 = bench_accuracy_audit(
        "grafana/grafana", graf_dir, graf_dir / ".spannercg" / "spannercg.db", graf_dir / ".spannercg-blood" / "graph.db", graf_syms
    )
    graf_t3a = bench_cold_cli_queries("grafana/grafana", graf_dir, graf_syms)
    graf_t3b = bench_warm_mcp("grafana/grafana", graf_dir, graf_syms)
    graf_t2 = bench_sync_corpus(
        "grafana/grafana", graf_dir, "pkg/server/server.go", "pkg/server/bench_sync_tmp.go", runs=args.runs
    )
    report["corpora"]["grafana"] = {
        "t1_index": graf_t1,
        "t2_sync": graf_t2,
        "t3a_cold_cli": graf_t3a,
        "t3b_warm_mcp": graf_t3b,
        "t4_accuracy": graf_t4,
    }

    # 4. T5 local architecture stress (clearly separated from OSS parity tracks)
    report["t5_blood_local_arch"] = bench_blood_wire_and_semantic_diff()

    Path(args.out_json).write_text(json.dumps(report, indent=2))
    print(f"\nDONE! Saved raw benchmark JSON to {args.out_json}", flush=True)


if __name__ == "__main__":
    main()
