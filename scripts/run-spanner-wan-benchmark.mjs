#!/usr/bin/env node
/**
 * True Apples-to-Apples Cloud Spanner WAN-RTT Benchmark (spannercg-orig vs spannercg-blood).
 *
 * Zero-dependency Node ESM script (no Python). Runs BOTH unmodified `spannercg-orig`
 * and `spannercg-blood` against the EXACT SAME live Cloud Spanner Emulator (`v1.5.50`,
 * full 16-statement `schema.spanner.sql` with `SEARCH INDEX nodes_search`,
 * `PROPERTY GRAPH cg_graph`, and `file_contents`) behind `scripts/spanner-wan-proxy.mjs`
 * at BOTH 0 ms local and 220 ms symmetric WAN RTT.
 *
 * Usage:
 *   node scripts/run-spanner-wan-benchmark.mjs [--corpus <path>] [--out-json <path>] [--s0-only]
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
const DEFAULT_CORPUS = '/tmp/spannercg-bench-corpora/spannercg-orig-clean';

const TEST_SYMBOLS = [
  'SpannerStore',
  'BatchingStore',
  'resolveReferences',
  'detectLanguage',
  'validatePathWithinRoot',
];

function parseArgs(argv) {
  const out = {
    corpus: DEFAULT_CORPUS,
    outJson: path.join(ROOT, 'benchmarks', 'spanner-wan-benchmark-results.json'),
    s0Only: false,
  };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--corpus') out.corpus = argv[++i];
    else if (a === '--out-json') out.outJson = argv[++i];
    else if (a === '--s0-only') out.s0Only = true;
    else if (a === '-h' || a === '--help') {
      console.log('Usage: node scripts/run-spanner-wan-benchmark.mjs [--corpus <path>] [--out-json <path>] [--s0-only]');
      process.exit(0);
    }
  }
  return out;
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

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
  constructor(controlPort) {
    this.base = `http://127.0.0.1:${controlPort}`;
  }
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
  if (boot.status !== 0) throw new Error(`emulator default instance bootstrap failed: ${boot.stderr}`);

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

  async init(waitAfterMs = 0) {
    const id = ++this.idSeq;
    const resp = await this.request(id, {
      jsonrpc: '2.0',
      id,
      method: 'initialize',
      params: { protocolVersion: '2024-11-05', capabilities: {}, clientInfo: { name: 'spanner-wan-bench', version: '1.0' } },
    }, 30000);
    if (!resp) throw new Error('empty initialize response');
    this.proc.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized', params: {} }) + '\n');
    if (waitAfterMs > 0) await sleep(waitAfterMs);
  }

  request(id, payload, timeoutMs = 120000) {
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

  async callTool(name, args, timeoutMs = 120000) {
    const id = ++this.idSeq;
    const t0 = performance.now();
    const resp = await this.request(id, {
      jsonrpc: '2.0',
      id,
      method: 'tools/call',
      params: { name, arguments: args },
    }, timeoutMs);
    const ms = performance.now() - t0;
    const res = resp.result || {};
    const isErr = Boolean(res.isError) || ('error' in resp);
    const text = (res.content && res.content[0] && res.content[0].text) || JSON.stringify(resp);
    return { ms, ok: !isErr, text };
  }

  close() {
    try { this.rl.close(); } catch {}
    try { this.proc.stdin.end(); } catch {}
    try { this.proc.kill('SIGTERM'); } catch {}
  }
}

function writeTinyInteropRepo(dir) {
  fs.mkdirSync(path.join(dir, 'src'), { recursive: true });
  fs.writeFileSync(path.join(dir, 'src', 'math.ts'), 'export function computeTax(amount: number): number {\n  return amount * 0.1;\n}\n');
  fs.writeFileSync(path.join(dir, 'src', 'invoice.ts'), "import { computeTax } from './math';\nexport function makeInvoice(amount: number): number {\n  return amount + computeTax(amount);\n}\n");
  fs.writeFileSync(path.join(dir, 'src', 'app.ts'), "import { makeInvoice } from './invoice';\nexport function runBilling(): number {\n  return makeInvoice(42);\n}\n");
}

function runSyncChecked(cmd, args, env, label, timeoutMs = 300000) {
  const t0 = performance.now();
  const r = spawnSync(cmd, args, { env, encoding: 'utf8', timeout: timeoutMs, maxBuffer: 64 * 1024 * 1024 });
  const ms = performance.now() - t0;
  if (r.status !== 0) {
    throw new Error(`${label} failed rc=${r.status}:\nSTDOUT: ${(r.stdout || '').slice(-1000)}\nSTDERR: ${(r.stderr || '').slice(-1000)}`);
  }
  return { ms, stdout: r.stdout || '', stderr: r.stderr || '' };
}

async function runS0Interop(proxyPort, ctrl, workTmp) {
  console.log('[S0] Bidirectional cross-engine schema.spanner.sql interoperability gate...');
  await ctrl.setRtt(0);

  // Direction A: orig writes -> blood mcp --remote reads
  const repoA = path.join(workTmp, 'interop_orig_writer');
  writeTinyInteropRepo(repoA);
  const envA = spannerEnv(proxyPort, 'interop_orig_db', { storeSource: true, noShim: true });
  runSyncChecked('node', [ORIG_CLI, 'index', '--store-source', repoA], envA, 'S0 orig writer', 60000);

  const attA = path.join(workTmp, 'interop_blood_reader');
  fs.mkdirSync(attA, { recursive: true });
  const bc = new McpClient(BLOOD_BIN, ['mcp', '--remote'], attA, envA);
  await bc.init();
  const checksA = {};
  try {
    for (const [tool, args, must] of [
      ['spannercg_status', {}, 'files=3'],
      ['spannercg_search', { query: 'computeTax' }, 'computeTax'],
      ['spannercg_node', { symbol: 'computeTax', includeCode: true }, 'amount * 0.1'],
      ['spannercg_callers', { symbol: 'computeTax' }, 'makeInvoice'],
      ['spannercg_callees', { symbol: 'makeInvoice' }, 'computeTax'],
      ['spannercg_impact', { symbol: 'computeTax', depth: 2 }, 'runBilling'],
      ['spannercg_explore', { query: 'computeTax' }, 'makeInvoice'],
    ]) {
      const r = await bc.callTool(tool, args);
      const ok = r.ok && r.text.includes(must);
      checksA[tool] = { ok, ms: Number(r.ms.toFixed(2)), snippet: r.text.slice(0, 140) };
      if (!ok) throw new Error(`S0 orig->blood ${tool} failed (expected ${must}): ${r.text.slice(0, 300)}`);
    }
  } finally {
    bc.close();
  }

  // Direction B: blood writes -> unmodified orig serve --mcp reads
  const repoB = path.join(workTmp, 'interop_blood_writer');
  writeTinyInteropRepo(repoB);
  const envB = spannerEnv(proxyPort, 'interop_blood_db', { storeSource: true, noShim: true });
  runSyncChecked(BLOOD_BIN, ['index', repoB], envB, 'S0 blood index', 60000);
  runSyncChecked(BLOOD_BIN, ['push-v1', repoB, '--store-source'], envB, 'S0 blood push-v1', 60000);

  const attB = path.join(workTmp, 'interop_orig_reader');
  fs.mkdirSync(attB, { recursive: true });
  fs.writeFileSync(path.join(attB, 'spannercg.json'), JSON.stringify({ repoId: 'interop/blood-writer' }));
  const oc = new McpClient('node', [ORIG_CLI, 'serve', '--mcp', '--no-watch'], attB, envB);
  await oc.init(800);
  const checksB = {};
  try {
    for (const [tool, args, must] of [
      ['spannercg_search', { query: 'computeTax' }, 'computeTax'],
      ['spannercg_node', { symbol: 'computeTax', includeCode: true }, 'amount * 0.1'],
      ['spannercg_callers', { symbol: 'computeTax' }, 'makeInvoice'],
      ['spannercg_callees', { symbol: 'makeInvoice' }, 'computeTax'],
      ['spannercg_impact', { symbol: 'computeTax', depth: 2 }, 'runBilling'],
      ['spannercg_explore', { query: 'computeTax' }, 'makeInvoice'],
    ]) {
      const r = await oc.callTool(tool, args);
      const ok = r.ok && r.text.includes(must);
      checksB[tool] = { ok, ms: Number(r.ms.toFixed(2)), snippet: r.text.slice(0, 140) };
      if (!ok) throw new Error(`S0 blood->orig ${tool} failed (expected ${must}): ${r.text.slice(0, 300)}`);
    }
  } finally {
    oc.close();
  }

  console.log('  [S0] PASS: 100% bidirectional orig <-> blood schema.spanner.sql interoperability!');
  return { pass: true, orig_to_blood: checksA, blood_to_orig: checksB };
}

function copyCorpus(src, dst) {
  const skip = new Set(['.git', '.spannercg', '.spannercg-blood', 'node_modules', 'dist', 'target']);
  fs.cpSync(src, dst, {
    recursive: true,
    filter: (s) => !skip.has(path.basename(s)),
  });
}

function apply28LineShift(repoDir, relPath = 'src/db/spanner-store.ts') {
  const p = path.join(repoDir, relPath);
  const origTxt = fs.readFileSync(p, 'utf8');
  let header = '';
  for (let i = 1; i <= 28; i++) header += `// spanner-wan-bench shift line ${String(i).padStart(2, '0')}\n`;
  fs.writeFileSync(p, header + origTxt);
}

async function runS1S2(proxyPort, ctrl, corpus, workTmp, rttMs) {
  console.log(`[S1+S2] Cold index+push & 1-file +28-line sync+push at ${rttMs} ms WAN RTT...`);
  await ctrl.setRtt(rttMs);
  const res = { rtt_ms: rttMs };

  const origRepo = path.join(workTmp, `s1_orig_${rttMs}`);
  copyCorpus(corpus, origRepo);
  const origDb = `bench_orig_${rttMs}`;
  const envOrig = spannerEnv(proxyPort, origDb, { storeSource: true, noShim: true });
  const initJs = `const { default: CodeGraph } = require(${JSON.stringify(path.join(ORIG_ROOT, 'dist', 'index.js'))});(async()=>{const cg=await CodeGraph.init(${JSON.stringify(origRepo)},{index:false});cg.close();})().catch(e=>{console.error(e);process.exit(1);});`;
  runSyncChecked('node', ['-e', initJs], process.env, 'S1 orig empty workbench init', 30000);

  await ctrl.reset();
  const s1o = runSyncChecked('node', [ORIG_CLI, 'index', '--store-source', origRepo], envOrig, `S1 orig (${rttMs}ms)`);
  const s1oSt = await ctrl.stats();
  res.s1_orig = { total_ms: Number(s1o.ms.toFixed(1)), rpcs: s1oSt.total_rpcs, by_method: s1oSt.by_method, req_bytes: s1oSt.req_bytes, resp_bytes: s1oSt.resp_bytes, db: origDb };
  console.log(`  S1 orig  (${rttMs}ms): ${res.s1_orig.total_ms} ms | ${res.s1_orig.rpcs} RPCs`);

  const bloodRepo = path.join(workTmp, `s1_blood_${rttMs}`);
  copyCorpus(corpus, bloodRepo);
  const bloodDb = `bench_blood_${rttMs}`;
  const envBlood = spannerEnv(proxyPort, bloodDb, { storeSource: true, noShim: true });
  await ctrl.reset();
  const bIdx = runSyncChecked(BLOOD_BIN, ['index', bloodRepo], envBlood, `S1 blood index (${rttMs}ms)`);
  const bPush = runSyncChecked(BLOOD_BIN, ['push-v1', bloodRepo, '--store-source'], envBlood, `S1 blood push-v1 (${rttMs}ms)`);
  const s1bSt = await ctrl.stats();
  const pushStats = JSON.parse(bPush.stdout.trim().split('\n').at(-1));
  res.s1_blood = {
    index_ms: Number(bIdx.ms.toFixed(1)),
    push_ms: Number(bPush.ms.toFixed(1)),
    total_ms: Number((bIdx.ms + bPush.ms).toFixed(1)),
    rpcs: s1bSt.total_rpcs,
    by_method: s1bSt.by_method,
    req_bytes: s1bSt.req_bytes,
    resp_bytes: s1bSt.resp_bytes,
    push_stats: pushStats,
    db: bloodDb,
  };
  console.log(`  S1 blood (${rttMs}ms): ${res.s1_blood.total_ms} ms (idx=${res.s1_blood.index_ms} + push=${res.s1_blood.push_ms}) | ${res.s1_blood.rpcs} RPCs`);

  apply28LineShift(origRepo);
  apply28LineShift(bloodRepo);

  await ctrl.reset();
  const s2o = runSyncChecked('node', [ORIG_CLI, 'sync', origRepo], envOrig, `S2 orig (${rttMs}ms)`);
  const s2oSt = await ctrl.stats();
  res.s2_orig = { total_ms: Number(s2o.ms.toFixed(1)), rpcs: s2oSt.total_rpcs, by_method: s2oSt.by_method, req_bytes: s2oSt.req_bytes, resp_bytes: s2oSt.resp_bytes };
  console.log(`  S2 orig  (${rttMs}ms): ${res.s2_orig.total_ms} ms | ${res.s2_orig.rpcs} RPCs`);

  await ctrl.reset();
  const s2b = runSyncChecked(BLOOD_BIN, ['sync-push-v1', bloodRepo, '--store-source'], envBlood, `S2 blood (${rttMs}ms)`);
  const s2bSt = await ctrl.stats();
  const s2bJson = JSON.parse(s2b.stdout.trim().split('\n').at(-1));
  res.s2_blood = { total_ms: Number(s2b.ms.toFixed(1)), rpcs: s2bSt.total_rpcs, by_method: s2bSt.by_method, req_bytes: s2bSt.req_bytes, resp_bytes: s2bSt.resp_bytes, push_stats: s2bJson };
  console.log(`  S2 blood (${rttMs}ms): ${res.s2_blood.total_ms} ms | ${res.s2_blood.rpcs} RPCs`);

  return res;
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
  const openMs = performance.now() - tOpen0;
  const w = await client.callTool('spannercg_search', { query: 'SpannerStore' });
  if (!w.ok || !w.text.includes('SpannerStore')) {
    client.close();
    throw new Error(`[${label}] warmup search failed: ${w.text.slice(0, 300)}`);
  }
  const initSt = await ctrl.stats();

  const calls = [['spannercg_status', {}]];
  for (const sym of TEST_SYMBOLS) {
    calls.push(['spannercg_search', { query: sym }]);
    calls.push(['spannercg_node', { symbol: sym, includeCode: true }]);
    calls.push(['spannercg_callers', { symbol: sym }]);
    calls.push(['spannercg_callees', { symbol: sym }]);
    calls.push(['spannercg_impact', { symbol: sym, depth: 2 }]);
    calls.push(['spannercg_explore', { query: sym }]);
  }

  const byTool = new Map();
  const tSuite0 = performance.now();
  try {
    for (const [tool, tArgs] of calls) {
      await ctrl.reset();
      const r = await client.callTool(tool, tArgs, 120000);
      if (!r.ok) throw new Error(`[${label}] ${tool} failed: ${r.text.slice(0, 300)}`);
      const st = await ctrl.stats();
      if (!byTool.has(tool)) byTool.set(tool, []);
      byTool.get(tool).push({ ms: r.ms, rpcs: st.total_rpcs, resp_bytes: st.resp_bytes, out_chars: r.text.length });
    }
  } finally {
    client.close();
  }
  const suiteMs = performance.now() - tSuite0;

  const tools = {};
  let totalRpcs = 0;
  for (const [tool, samples] of byTool.entries()) {
    const lats = samples.map((s) => s.ms);
    const rpcs = samples.map((s) => s.rpcs);
    totalRpcs += rpcs.reduce((a, b) => a + b, 0);
    tools[tool] = {
      n: samples.length,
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
    `  [S3 ${label} @ ${rttMs}ms] suite=${suiteMs.toFixed(0)}ms rpcs=${totalRpcs} | ` +
    `search=${tools.spannercg_search.median_ms}ms | node=${tools.spannercg_node.median_ms}ms | ` +
    `callers=${tools.spannercg_callers.median_ms}ms | impact=${tools.spannercg_impact.median_ms}ms | ` +
    `explore=${tools.spannercg_explore.median_ms}ms (${tools.spannercg_explore.mean_rpcs} RPCs)`,
  );
  return {
    label,
    rtt_ms: rttMs,
    open_plus_warmup_ms: Number(openMs.toFixed(1)),
    init_rpcs: initSt.total_rpcs,
    suite_total_ms: Number(suiteMs.toFixed(1)),
    suite_total_rpcs: totalRpcs,
    tools,
  };
}

async function main() {
  const args = parseArgs(process.argv);
  const { emu, proxy, proxyPort, ctrl } = await startStack();
  const workTmp = fs.mkdtempSync(path.join(os.tmpdir(), 'spannercg-wan-bench-'));
  try {
    const results = {
      corpus: args.corpus,
      test_symbols: TEST_SYMBOLS,
      emulator_version: '1.5.50',
      schema: 'spannercg-orig/src/db/schema.spanner.sql (16 DDL statements: SEARCH INDEX nodes_search + PROPERTY GRAPH cg_graph + file_contents)',
      wan_rtt_ms_tested: [0, 220],
      s0_interop: await runS0Interop(proxyPort, ctrl, workTmp),
    };
    if (args.s0Only) {
      console.log('SPANNER_WAN_S0_INTEROP_PASS');
      return;
    }

    results.s1_s2_0ms = await runS1S2(proxyPort, ctrl, args.corpus, workTmp, 0);
    results.s1_s2_220ms = await runS1S2(proxyPort, ctrl, args.corpus, workTmp, 220);

    const sharedDb = results.s1_s2_0ms.s1_orig.db;
    results.s3_mcp = {};
    for (const rttMs of [0, 220]) {
      console.log(`[S3] Warm attached live Spanner MCP serving on SHARED DB \`${sharedDb}\` at ${rttMs} ms WAN RTT...`);
      const attBlood = path.join(workTmp, `s3_blood_${rttMs}`);
      const attOrigPure = path.join(workTmp, `s3_orig_pure_${rttMs}`);
      const attOrigShim = path.join(workTmp, `s3_orig_shim_${rttMs}`);
      fs.mkdirSync(attBlood, { recursive: true });
      fs.mkdirSync(attOrigPure, { recursive: true });
      fs.mkdirSync(attOrigShim, { recursive: true });
      fs.writeFileSync(path.join(attOrigPure, 'spannercg.json'), JSON.stringify({ repoId: `bench/orig-pure-${rttMs}` }));
      fs.writeFileSync(path.join(attOrigShim, 'spannercg.json'), JSON.stringify({ repoId: `bench/orig-shim-${rttMs}` }));

      const rBlood = await benchMcpMode('blood_pure_spanner', BLOOD_BIN, ['mcp', '--remote'], attBlood, spannerEnv(proxyPort, sharedDb, { noShim: true, homeDir: path.join(workTmp, `home_b_${rttMs}`) }), ctrl, rttMs);
      const rBloodCsr = await benchMcpMode('blood_remote_csr', BLOOD_BIN, ['mcp', '--remote', '--cache'], attBlood, spannerEnv(proxyPort, sharedDb, { noShim: true, homeDir: path.join(workTmp, `home_bc_${rttMs}`) }), ctrl, rttMs);
      const rOrigPure = await benchMcpMode('orig_pure_spanner', 'node', [ORIG_CLI, 'serve', '--mcp', '--no-watch'], attOrigPure, spannerEnv(proxyPort, sharedDb, { noShim: true, homeDir: path.join(workTmp, `home_op_${rttMs}`) }), ctrl, rttMs, rttMs === 0 ? 800 : 2000);
      const rOrigShim = await benchMcpMode('orig_default_shim', 'node', [ORIG_CLI, 'serve', '--mcp', '--no-watch'], attOrigShim, spannerEnv(proxyPort, sharedDb, { noShim: false, homeDir: path.join(workTmp, `home_os_${rttMs}`) }), ctrl, rttMs, rttMs === 0 ? 2000 : 4000);

      results.s3_mcp[`${rttMs}ms`] = {
        blood_pure_spanner: rBlood,
        blood_remote_csr: rBloodCsr,
        orig_pure_spanner: rOrigPure,
        orig_default_shim: rOrigShim,
      };
    }

    fs.mkdirSync(path.dirname(args.outJson), { recursive: true });
    fs.writeFileSync(args.outJson, JSON.stringify(results, null, 2) + '\n');
    console.log(`\nSPANNER_WAN_BENCH_PASS -> ${args.outJson}`);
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
