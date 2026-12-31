#!/usr/bin/env node
/**
 * Large-Scale Cloud Spanner WAN-RTT Benchmark (kubernetes/pkg — 3,721 Go files, ~100k+ nodes)
 * + 1:1-Rich Explore Parity Comparison (`spannercg-orig` vs `spannercg-blood`).
 *
 * Zero-dependency Node ESM script (no Python).
 * 1. Populates ONE shared `schema.spanner.sql` database on `emulator_main` using unmodified
 *    `spannercg-orig index --store-source` on `/tmp/spannercg-bench-corpora/kubernetes/pkg`
 *    (so every table, search index, property graph, and `file_contents` row is 100% identical!).
 * 2. Runs ALL 4 isolated warm MCP modes (`SPANNERCG_NO_DAEMON=1`, isolated `HOME` & attach dir)
 *    against that EXACT SAME database at `220 ms` symmetric WAN RTT (and optionally `0 ms`),
 *    measuring attach/hydration time, peak VmRSS (MB), per-tool latency, exact RPC counts,
 *    wire bytes, and exact output payload size (`mean_out_chars`) across 5 Kubernetes core symbols.
 */

import fs from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const ROOT = path.resolve(__dirname, '..');
const ORIG_ROOT = path.resolve(ROOT, '..', 'spannercg-orig');
const ORIG_CLI = path.join(ORIG_ROOT, 'dist', 'bin', 'codegraph.js');
const BLOOD_BIN = path.join(ROOT, 'target', 'spannercg-blood');
const PROXY_JS = path.join(ROOT, 'scripts', 'spanner-wan-proxy.mjs');
const EMULATOR_DIR = '/tmp/cloud-spanner-emulator';
const EMULATOR_BIN = path.join(EMULATOR_DIR, 'emulator_main');
const DEFAULT_CORPUS = '/tmp/spannercg-bench-corpora/kubernetes/pkg';

const K8S_SYMBOLS = [
  'Kubelet',
  'Scheduler',
  'DeploymentController',
  'SyncPod',
  'NewMainKubelet',
];

function parseArgs(argv) {
  const out = {
    corpus: DEFAULT_CORPUS,
    outJson: path.join(ROOT, 'benchmarks', 'spanner-large-s3-results.json'),
    rtts: [220],
    bloodOnly: false,
  };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--corpus') out.corpus = argv[++i];
    else if (a === '--out-json') out.outJson = argv[++i];
    else if (a === '--rtts') out.rtts = argv[++i].split(',').map((x) => Number(x.trim()));
    else if (a === '--blood-only') out.bloodOnly = true;
  }
  return out;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function readVmRssMb(pid) {
  try {
    const txt = fs.readFileSync(`/proc/${pid}/status`, 'utf8');
    const m = txt.match(/^VmRSS:\s+(\d+)\s+kB/m);
    return m ? Number(m[1]) / 1024 : 0;
  } catch {
    return 0;
  }
}

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, '127.0.0.1', () => {
      const port = srv.address().port;
      srv.close(() => resolve(port));
    });
    srv.on('error', reject);
  });
}

async function waitPort(port, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ok = await new Promise((resolve) => {
      const sock = net.createConnection({ host: '127.0.0.1', port }, () => {
        sock.destroy();
        resolve(true);
      });
      sock.on('error', () => {
        sock.destroy();
        resolve(false);
      });
    });
    if (ok) return;
    await sleep(50);
  }
  throw new Error(`port ${port} did not open within ${timeoutMs}ms`);
}

function httpGetJson(url) {
  return new Promise((resolve, reject) => {
    http.get(url, (res) => {
      let body = '';
      res.on('data', (c) => { body += c; });
      res.on('end', () => {
        try { resolve(JSON.parse(body)); } catch (e) { reject(e); }
      });
    }).on('error', reject);
  });
}

class ProxyController {
  constructor(controlPort) { this.base = `http://127.0.0.1:${controlPort}`; }
  async setRtt(ms) { return httpGetJson(`${this.base}/rtt?ms=${ms}`); }
  async reset() { return httpGetJson(`${this.base}/reset`); }
  async stats() { return httpGetJson(`${this.base}/stats`); }
}

function spannerEnv(proxyPort, db, { storeSource = true, noShim = true, homeDir = null } = {}) {
  const env = { ...process.env };
  for (const k of Object.keys(env)) {
    if (k.startsWith('SPANNERCG_') || k === 'SPANNER_EMULATOR_HOST') delete env[k];
  }
  env.SPANNERCG_SPANNER_BACKEND = 'omni';
  env.SPANNERCG_SPANNER_ENDPOINT = `127.0.0.1:${proxyPort}`;
  env.SPANNERCG_SPANNER_DATABASE = db;
  env.SPANNERCG_MCP_TOOLS = 'explore,search,node,callers,callees,impact,files,status';
  env.SPANNERCG_NO_DAEMON = '1';
  if (storeSource) env.SPANNERCG_STORE_SOURCE = '1';
  if (noShim) env.SPANNERCG_NO_SEARCH_SHIM = '1';
  if (homeDir) {
    fs.mkdirSync(homeDir, { recursive: true });
    env.HOME = homeDir;
  }
  return env;
}

async function startStack() {
  const emuGrpc = await freePort();
  const proxyGrpc = await freePort();
  const proxyCtrl = await freePort();

  const emuEnv = { ...process.env, LD_LIBRARY_PATH: `${EMULATOR_DIR}:${process.env.LD_LIBRARY_PATH || ''}` };
  const emu = spawn(EMULATOR_BIN, [`--host_port=127.0.0.1:${emuGrpc}`], { env: emuEnv, stdio: 'ignore' });
  await waitPort(emuGrpc, 15000);

  const proxy = spawn(
    'node',
    [PROXY_JS, '--listen-port', String(proxyGrpc), '--target-host', '127.0.0.1', '--target-port', String(emuGrpc), '--control-port', String(proxyCtrl), '--rtt-ms', '0'],
    { stdio: 'ignore' },
  );
  await waitPort(proxyGrpc, 10000);
  await waitPort(proxyCtrl, 10000);

  const boot = spawnSync(
    BLOOD_BIN,
    ['spanner-init', '--project', 'default', '--instance', 'default', '--database', 'emuboot'],
    { env: spannerEnv(proxyGrpc, 'emuboot', { storeSource: false }), encoding: 'utf8', timeout: 30000 },
  );
  if (boot.status !== 0) throw new Error(`emulator bootstrap failed: ${boot.stderr}`);

  const ctrl = new ProxyController(proxyCtrl);
  await ctrl.reset();
  return { emu, proxy, proxyPort: proxyGrpc, ctrl };
}

class McpClient {
  constructor(cmd, args, cwd, env) {
    this.proc = spawn(cmd, args, { cwd, env, stdio: ['pipe', 'pipe', 'pipe'] });
    this.rl = readline.createInterface({ input: this.proc.stdout });
    this.pending = new Map();
    this.stderrBuf = '';
    this.idSeq = 0;
    this.peakRssMb = 0;
    this.rssTimer = setInterval(() => {
      if (this.proc.pid) {
        const mb = readVmRssMb(this.proc.pid);
        if (mb > this.peakRssMb) this.peakRssMb = mb;
      }
    }, 100);

    this.proc.stderr.on('data', (d) => { this.stderrBuf += d.toString('utf8'); });
    this.rl.on('line', (line) => {
      const s = line.trim();
      if (!s) return;
      try {
        const msg = JSON.parse(s);
        if (msg.id !== undefined && this.pending.has(msg.id)) {
          const { resolve } = this.pending.get(msg.id);
          this.pending.delete(msg.id);
          resolve(msg);
        }
      } catch { /* ignore */ }
    });
  }

  sampleRss() {
    if (this.proc.pid) {
      const mb = readVmRssMb(this.proc.pid);
      if (mb > this.peakRssMb) this.peakRssMb = mb;
    }
  }

  async init(waitAfterMs = 0) {
    const id = ++this.idSeq;
    await this.request(id, {
      jsonrpc: '2.0',
      id,
      method: 'initialize',
      params: { protocolVersion: '2024-11-05', capabilities: {}, clientInfo: { name: 'spanner-large-s3', version: '1.0' } },
    }, 120000);
    this.proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized', params: {} }) + '\n');
    this.sampleRss();
    if (waitAfterMs > 0) await sleep(waitAfterMs);
    this.sampleRss();
  }

  request(id, payload, timeoutMs = 180000) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`MCP id=${id} timed out (${timeoutMs}ms); stderr=${this.stderrBuf.slice(-400)}`));
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (msg) => { clearTimeout(timer); resolve(msg); },
      });
      this.proc.stdin.write(JSON.stringify(payload) + '\n');
    });
  }

  async callTool(name, args, timeoutMs = 180000) {
    const id = ++this.idSeq;
    const t0 = performance.now();
    const resp = await this.request(id, {
      jsonrpc: '2.0',
      id,
      method: 'tools/call',
      params: { name, arguments: args },
    }, timeoutMs);
    const ms = performance.now() - t0;
    this.sampleRss();
    const res = resp.result || {};
    const isErr = Boolean(res.isError) || ('error' in resp);
    const text = (res.content && res.content[0] && res.content[0].text) || JSON.stringify(resp);
    return { ms, ok: !isErr, text };
  }

  close() {
    clearInterval(this.rssTimer);
    try { this.rl.close(); } catch {}
    try { this.proc.stdin.end(); } catch {}
    try { this.proc.kill('SIGTERM'); } catch {}
  }
}

function median(xs) {
  const s = [...xs].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
}
const mean = (xs) => xs.reduce((a, b) => a + b, 0) / xs.length;

async function benchMcpMode(label, cmd, args, cwd, env, ctrl, rttMs, waitAfterMs = 0) {
  await ctrl.setRtt(rttMs);
  await ctrl.reset();
  const tOpen0 = performance.now();
  const client = new McpClient(cmd, args, cwd, env);
  await client.init(waitAfterMs);
  const w = await client.callTool('spannercg_search', { query: 'Kubelet' }, 180000);
  const openMs = performance.now() - tOpen0;
  if (!w.ok || !w.text.includes('Kubelet')) {
    client.close();
    throw new Error(`[${label}] warmup search failed: ${w.text.slice(0, 300)}`);
  }
  const initSt = await ctrl.stats();

  const calls = [['spannercg_status', {}]];
  for (const sym of K8S_SYMBOLS) {
    calls.push(['spannercg_search', { query: sym }]);
    calls.push(['spannercg_node', { symbol: sym, includeCode: true }]);
    calls.push(['spannercg_callers', { symbol: sym }]);
    calls.push(['spannercg_callees', { symbol: sym }]);
    calls.push(['spannercg_impact', { symbol: sym, depth: 2 }]);
    calls.push(['spannercg_explore', { query: sym }]);
  }

  const byTool = new Map();
  let statusText = '';
  let timedOutCalls = 0;
  const tSuite0 = performance.now();
  let activeClient = client;
  try {
    for (const [tool, tArgs] of calls) {
      await ctrl.reset();
      try {
        const r = await activeClient.callTool(tool, tArgs, 120000);
        if (!r.ok) throw new Error(`[${label}] ${tool}(${JSON.stringify(tArgs)}) failed: ${r.text.slice(0, 300)}`);
        if (tool === 'spannercg_status') statusText = r.text;
        const st = await ctrl.stats();
        if (!byTool.has(tool)) byTool.set(tool, []);
        byTool.get(tool).push({ ms: r.ms, rpcs: st.total_rpcs, resp_bytes: st.resp_bytes, out_chars: r.text.length, timed_out: false });
      } catch (err) {
        if (String(err?.message || err).includes('timed out')) {
          timedOutCalls++;
          const st = await ctrl.stats();
          if (!byTool.has(tool)) byTool.set(tool, []);
          byTool.get(tool).push({ ms: 120000, rpcs: st.total_rpcs, resp_bytes: st.resp_bytes, out_chars: 0, timed_out: true });
          console.log(`    [${label}] TIMEOUT (>120s) on ${tool}(${JSON.stringify(tArgs)}) after ${st.total_rpcs} RPCs`);
          // Respawn server cleanly so subsequent tools still get measured!
          activeClient.close();
          activeClient = new McpClient(cmd, args, cwd, env);
          await activeClient.init(waitAfterMs);
        } else {
          throw err;
        }
      }
    }
  } finally {
    activeClient.close();
  }
  const suiteMs = performance.now() - tSuite0;

  const tools = {};
  let totalRpcs = 0;
  for (const [tool, samples] of byTool.entries()) {
    const lats = samples.map((s) => s.ms);
    const rpcs = samples.map((s) => s.rpcs);
    const timeouts = samples.filter((s) => s.timed_out).length;
    totalRpcs += rpcs.reduce((a, b) => a + b, 0);
    tools[tool] = {
      n: samples.length,
      timeouts,
      median_ms: Number(median(lats).toFixed(1)),
      mean_ms: Number(mean(lats).toFixed(1)),
      max_ms: Number(Math.max(...lats).toFixed(1)),
      mean_rpcs: Number(mean(rpcs).toFixed(2)),
      total_rpcs: rpcs.reduce((a, b) => a + b, 0),
      mean_resp_bytes: Math.round(mean(samples.map((s) => s.resp_bytes))),
      mean_out_chars: Math.round(mean(samples.map((s) => s.out_chars))),
    };
  }
  console.log(
    `  [LARGE S3 ${label} @ ${rttMs}ms] attach=${openMs.toFixed(0)}ms (init_rpcs=${initSt.total_rpcs}) rss=${Math.max(client.peakRssMb, activeClient.peakRssMb).toFixed(1)}MB | ` +
    `suite=${(suiteMs / 1000).toFixed(2)}s (${totalRpcs} RPCs, timeouts=${timedOutCalls}) | ` +
    `search=${tools.spannercg_search.median_ms}ms | node=${tools.spannercg_node.median_ms}ms | ` +
    `callers=${tools.spannercg_callers.median_ms}ms | impact=${tools.spannercg_impact.median_ms}ms | ` +
    `explore=${tools.spannercg_explore.median_ms}ms (${tools.spannercg_explore.mean_rpcs} RPCs, ${(tools.spannercg_explore.mean_out_chars / 1024).toFixed(1)} KB)` +
    (statusText ? ` | ${statusText}` : ''),
  );
  return {
    label,
    rtt_ms: rttMs,
    open_plus_warmup_ms: Number(openMs.toFixed(1)),
    init_rpcs: initSt.total_rpcs,
    peak_rss_mb: Number(Math.max(client.peakRssMb, activeClient.peakRssMb).toFixed(1)),
    suite_total_ms: Number(suiteMs.toFixed(1)),
    suite_total_rpcs: totalRpcs,
    timed_out_calls: timedOutCalls,
    status_text: statusText.slice(0, 200),
    tools,
  };
}

async function main() {
  const args = parseArgs(process.argv);
  const { emu, proxy, proxyPort, ctrl } = await startStack();
  const workTmp = fs.mkdtempSync(path.join(os.tmpdir(), 'spannercg-large-s3-'));
  try {
    const corpusCopy = path.join(workTmp, 'k8s_pkg');
    console.log(`[Setup] Copying ${args.corpus} and populating shared Spanner DB via unmodified spannercg-orig...`);
    fs.cpSync(args.corpus, corpusCopy, {
      recursive: true,
      filter: (s) => !['.git', '.spannercg', '.spannercg-blood'].includes(path.basename(s)),
    });

    const sharedDb = 'k8s_pkg_shared';
    await ctrl.setRtt(0);
    await ctrl.reset();
    const envPush = spannerEnv(proxyPort, sharedDb, { storeSource: true, noShim: true, homeDir: path.join(workTmp, 'home_push') });
    const tPush0 = performance.now();
    const p = spawnSync('node', [ORIG_CLI, 'index', '--store-source', corpusCopy], {
      env: envPush,
      encoding: 'utf8',
      timeout: 900000,
      maxBuffer: 64 * 1024 * 1024,
    });
    const pushMs = performance.now() - tPush0;
    if (p.status !== 0) {
      throw new Error(`orig index/push failed rc=${p.status}:\n${(p.stdout || '').slice(-1200)}\n${(p.stderr || '').slice(-1200)}`);
    }
    const pushSt = await ctrl.stats();
    console.log(`  [Setup] Shared DB \`${sharedDb}\` populated by orig in ${(pushMs / 1000).toFixed(1)}s (${pushSt.total_rpcs} RPCs, ${(pushSt.req_bytes / 1048576).toFixed(1)} MB sent)`);

    const results = {
      corpus: args.corpus,
      symbols: K8S_SYMBOLS,
      emulator_version: '1.5.50',
      shared_db: sharedDb,
      populate_orig_ms: Number(pushMs.toFixed(1)),
      populate_orig_rpcs: pushSt.total_rpcs,
      populate_orig_req_bytes: pushSt.req_bytes,
      s3_large: {},
    };

    for (const rttMs of args.rtts) {
      console.log(`[LARGE S3] Warm attached live Spanner MCP on \`${sharedDb}\` at ${rttMs} ms WAN RTT...`);
      const attBlood = path.join(workTmp, `att_b_${rttMs}`);
      const attOrigPure = path.join(workTmp, `att_op_${rttMs}`);
      const attOrigShim = path.join(workTmp, `att_os_${rttMs}`);
      fs.mkdirSync(attBlood, { recursive: true });
      fs.mkdirSync(attOrigPure, { recursive: true });
      fs.mkdirSync(attOrigShim, { recursive: true });
      fs.writeFileSync(path.join(attOrigPure, 'spannercg.json'), JSON.stringify({ repoId: `k8s-pkg-pure-${rttMs}` }));
      fs.writeFileSync(path.join(attOrigShim, 'spannercg.json'), JSON.stringify({ repoId: `k8s-pkg-shim-${rttMs}` }));

      const rBloodPure = await benchMcpMode(
        'blood_pure_spanner', BLOOD_BIN, ['mcp', '--remote'], attBlood,
        spannerEnv(proxyPort, sharedDb, { noShim: true, homeDir: path.join(workTmp, `hb_${rttMs}`) }), ctrl, rttMs,
      );
      const rBloodCsr = await benchMcpMode(
        'blood_remote_csr', BLOOD_BIN, ['mcp', '--remote', '--cache'], attBlood,
        spannerEnv(proxyPort, sharedDb, { noShim: true, homeDir: path.join(workTmp, `hbc_${rttMs}`) }), ctrl, rttMs,
      );
      let rOrigShim = null;
      let rOrigPure = null;
      if (args.bloodOnly && fs.existsSync(args.outJson)) {
        const prev = JSON.parse(fs.readFileSync(args.outJson, 'utf8'));
        const prevRtt = prev?.s3_large?.[`${rttMs}ms`];
        if (prevRtt?.orig_pure_spanner && prevRtt?.orig_default_shim) {
          rOrigPure = prevRtt.orig_pure_spanner;
          rOrigShim = prevRtt.orig_default_shim;
          console.log(`  [LARGE S3] Reusing recorded orig baselines at ${rttMs}ms from ${args.outJson} (same orig-populated ${sharedDb})`);
        }
      }
      if (!rOrigShim || !rOrigPure) {
        rOrigShim = await benchMcpMode(
          'orig_default_shim', 'node', [ORIG_CLI, 'serve', '--mcp', '--no-watch'], attOrigShim,
          spannerEnv(proxyPort, sharedDb, { noShim: false, homeDir: path.join(workTmp, `hos_${rttMs}`) }), ctrl, rttMs, rttMs === 0 ? 6000 : 12000,
        );
        rOrigPure = await benchMcpMode(
          'orig_pure_spanner', 'node', [ORIG_CLI, 'serve', '--mcp', '--no-watch'], attOrigPure,
          spannerEnv(proxyPort, sharedDb, { noShim: true, homeDir: path.join(workTmp, `hop_${rttMs}`) }), ctrl, rttMs, rttMs === 0 ? 1000 : 2500,
        );
      }

      results.s3_large[`${rttMs}ms`] = {
        blood_pure_spanner: rBloodPure,
        blood_remote_csr: rBloodCsr,
        orig_pure_spanner: rOrigPure,
        orig_default_shim: rOrigShim,
      };
    }

    fs.mkdirSync(path.dirname(args.outJson), { recursive: true });
    fs.writeFileSync(args.outJson, JSON.stringify(results, null, 2) + '\n');
    console.log(`\nSPANNER_LARGE_S3_PASS -> ${args.outJson}`);
  } finally {
    try { proxy.kill('SIGTERM'); } catch {}
    try { emu.kill('SIGTERM'); } catch {}
    fs.rmSync(workTmp, { recursive: true, force: true });
  }
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
