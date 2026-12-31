#!/usr/bin/env node
/**
 * Transparent HTTP/2 (h2c) gRPC WAN-RTT & Telemetry Proxy for Cloud Spanner Emulator.
 *
 * Sits between unmodified `spannercg-orig` / `spannercg-blood` clients and `emulator_main`:
 *  - Answers `/grpc.health.v1.Health/Check` with `SERVING` (`0x08 0x01`) so `spannercg-orig`'s
 *    Omni preflight passes unmodified against `emulator_main`.
 *  - Forwards every `google.spanner.*` HTTP/2 stream (unary + server-streaming) transparently
 *    over a pooled `node:http2` client session to `emulator_main`.
 *  - Injects symmetric WAN latency (`rtt_ms / 2` on request headers, `rtt_ms / 2` on response
 *    headers/completion) so both engines experience realistic Cloud Spanner WAN RTT (e.g. 220 ms).
 *  - Records exact RPC counts by gRPC method path, request/response wire bytes, and stream count,
 *    exposed via a local HTTP/1.1 control port (`GET /stats`, `POST /reset`, `POST /rtt?ms=220`).
 */

import http2 from 'node:http2';
import http from 'node:http';

function parseArgs(argv) {
  const out = { listenPort: 0, targetHost: '127.0.0.1', targetPort: 9010, controlPort: 0, rttMs: 0 };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--listen-port') out.listenPort = Number(argv[++i]);
    else if (a === '--target-host') out.targetHost = argv[++i];
    else if (a === '--target-port') out.targetPort = Number(argv[++i]);
    else if (a === '--control-port') out.controlPort = Number(argv[++i]);
    else if (a === '--rtt-ms') out.rttMs = Number(argv[++i]);
  }
  return out;
}

const cfg = parseArgs(process.argv);
let currentRttMs = cfg.rttMs;

function emptyStats() {
  return {
    rtt_ms: currentRttMs,
    total_rpcs: 0,
    health_rpcs: 0,
    req_bytes: 0,
    resp_bytes: 0,
    by_method: {},
    errors_by_status: {},
  };
}

let stats = emptyStats();

function bumpMethod(method) {
  stats.total_rpcs++;
  stats.by_method[method] = (stats.by_method[method] || 0) + 1;
}

let upstream = null;
function getUpstream() {
  if (upstream && !upstream.closed && !upstream.destroyed) return upstream;
  upstream = http2.connect(`http://${cfg.targetHost}:${cfg.targetPort}`, {
    maxSessionMemory: 128,
    settings: { maxConcurrentStreams: 256, initialWindowSize: 4 * 1024 * 1024 },
  });
  upstream.on('error', () => {
    upstream = null;
  });
  upstream.on('close', () => {
    upstream = null;
  });
  return upstream;
}

const delay = (ms) => (ms > 0 ? new Promise((r) => setTimeout(r, ms)) : Promise.resolve());

// gRPC-framed HealthCheckResponse { ServingStatus status = 1 (SERVING); }
const HEALTH_SERVING_FRAME = Buffer.from([0x00, 0x00, 0x00, 0x00, 0x02, 0x08, 0x01]);

const h2Server = http2.createServer({
  maxSessionMemory: 128,
  settings: { maxConcurrentStreams: 256, initialWindowSize: 4 * 1024 * 1024 },
});

h2Server.on('stream', (stream, headers) => {
  const methodPath = String(headers[':path'] || '');

  // Answer Omni health preflight directly (emulator_main returns UNIMPLEMENTED)
  if (methodPath === '/grpc.health.v1.Health/Check') {
    stats.health_rpcs++;
    stream.on('data', () => {});
    stream.on('end', () => {
      if (stream.destroyed || stream.closed) return;
      stream.respond({ ':status': 200, 'content-type': 'application/grpc' }, { waitForTrailers: true });
      stream.on('wantTrailers', () => {
        if (!stream.destroyed && !stream.closed) {
          stream.sendTrailers({ 'grpc-status': '0' });
        }
      });
      stream.end(HEALTH_SERVING_FRAME);
    });
    return;
  }

  bumpMethod(methodPath);
  const halfRtt = currentRttMs > 0 ? currentRttMs / 2 : 0;

  // Buffer request chunks cleanly until request end, then apply uplink half-RTT
  const reqChunks = [];
  let reqError = false;
  stream.on('data', (chunk) => {
    stats.req_bytes += chunk.length;
    reqChunks.push(chunk);
  });
  stream.on('error', () => {
    reqError = true;
  });

  const forwardReq = async () => {
    if (halfRtt > 0) await delay(halfRtt);
    if (reqError || stream.destroyed || stream.closed) return;

    const outHeaders = {};
    for (const [k, v] of Object.entries(headers)) {
      if (k === ':authority' || k === 'host' || k === 'connection' || k === 'keep-alive' || k === 'transfer-encoding') continue;
      outHeaders[k] = v;
    }
    outHeaders[':authority'] = `${cfg.targetHost}:${cfg.targetPort}`;

    const client = getUpstream();
    const upStream = client.request(outHeaders);

    let respHeaders = null;
    let respTrailers = null;
    const respChunks = [];
    let finished = false;

    const sendDown = async (errMsg) => {
      if (finished) return;
      finished = true;
      if (halfRtt > 0) await delay(halfRtt);
      if (stream.destroyed || stream.closed) return;
      try {
        if (errMsg) {
          stats.errors_by_status['14'] = (stats.errors_by_status['14'] || 0) + 1;
          stream.respond({ ':status': 200, 'content-type': 'application/grpc', 'grpc-status': '14', 'grpc-message': encodeURIComponent(errMsg) }, { endStream: true });
          return;
        }
        const cleanH = {};
        for (const [k, v] of Object.entries(respHeaders || {})) {
          if (k === 'connection' || k === 'keep-alive' || k === 'transfer-encoding') continue;
          cleanH[k] = v;
        }
        if (!cleanH[':status']) cleanH[':status'] = 200;
        const isTrailersOnly = cleanH['grpc-status'] !== undefined && respChunks.length === 0;
        if (isTrailersOnly) {
          const gs = String(cleanH['grpc-status']);
          if (gs !== '0') stats.errors_by_status[gs] = (stats.errors_by_status[gs] || 0) + 1;
          stream.respond(cleanH, { endStream: true });
          return;
        }
        const cleanTr = {};
        for (const [k, v] of Object.entries(respTrailers || {})) {
          if (k.startsWith(':') || k === 'connection' || k === 'keep-alive' || k === 'transfer-encoding') continue;
          cleanTr[k] = v;
        }
        if (cleanTr['grpc-status'] === undefined) cleanTr['grpc-status'] = '0';
        const gs = String(cleanTr['grpc-status']);
        if (gs !== '0') stats.errors_by_status[gs] = (stats.errors_by_status[gs] || 0) + 1;

        stream.respond(cleanH, { waitForTrailers: true });
        stream.on('wantTrailers', () => {
          if (!stream.destroyed && !stream.closed) {
            try { stream.sendTrailers(cleanTr); } catch { /* ignore */ }
          }
        });
        if (respChunks.length > 0) {
          stream.end(Buffer.concat(respChunks));
        } else {
          stream.end();
        }
      } catch {
        /* client closed */
      }
    };

    upStream.on('response', (rh) => {
      respHeaders = rh;
    });
    upStream.on('data', (chunk) => {
      stats.resp_bytes += chunk.length;
      respChunks.push(chunk);
    });
    upStream.on('trailers', (tr) => {
      respTrailers = tr;
    });
    upStream.on('end', () => {
      void sendDown(null);
    });
    upStream.on('close', () => {
      if (!finished) void sendDown(respHeaders ? null : 'upstream stream closed prematurely');
    });
    upStream.on('error', (err) => {
      void sendDown(String(err?.message || err));
    });

    stream.on('close', () => {
      if (!upStream.destroyed && !upStream.closed) upStream.close();
    });

    if (reqChunks.length > 0) {
      upStream.end(Buffer.concat(reqChunks));
      reqChunks.length = 0;
    } else {
      upStream.end();
    }
  };

  stream.on('end', () => {
    void forwardReq();
  });
});

const ctrlServer = http.createServer((req, res) => {
  const url = new URL(req.url || '/', 'http://127.0.0.1');
  if (url.pathname === '/stats') {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify(stats));
  } else if (url.pathname === '/reset') {
    stats = emptyStats();
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ ok: true, rtt_ms: currentRttMs }));
  } else if (url.pathname === '/rtt') {
    const ms = Number(url.searchParams.get('ms') ?? 0);
    currentRttMs = Number.isFinite(ms) && ms >= 0 ? ms : 0;
    stats = emptyStats();
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ ok: true, rtt_ms: currentRttMs }));
  } else {
    res.writeHead(404);
    res.end();
  }
});

h2Server.listen(cfg.listenPort, '127.0.0.1', () => {
  const gPort = h2Server.address().port;
  ctrlServer.listen(cfg.controlPort, '127.0.0.1', () => {
    const cPort = ctrlServer.address().port;
    process.stdout.write(JSON.stringify({ ready: true, grpc_port: gPort, control_port: cPort, rtt_ms: currentRttMs }) + '\n');
  });
});

process.on('SIGTERM', () => {
  try { upstream?.close(); } catch {}
  try { h2Server.close(); } catch {}
  try { ctrlServer.close(); } catch {}
  process.exit(0);
});
