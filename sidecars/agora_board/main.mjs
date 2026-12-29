/**
 * Agora Hive & Swarm Board sidecar backend.
 *
 * Serves static UI files (Swarm-parity monochrome pane + pixel bees) and
 * bridges /api/agora + /api/agora/action to ../../server/sidecar_api.py.
 * Zero npm dependencies; imports SidecarApp/Response from AGY's sidecar_sdk.
 */
import { spawn } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SidecarApp, Response } from 'sidecar_sdk';

const __dirname = dirname(fileURLToPath(import.meta.url));

const STATIC = {
  '/styles.css': ['styles.css', 'text/css; charset=utf-8'],
  '/hive.css': ['hive.css', 'text/css; charset=utf-8'],
  '/hive.js': ['hive.js', 'application/javascript; charset=utf-8'],
  '/mcp_bridge.js': ['mcp_bridge.js', 'application/javascript; charset=utf-8'],
  '/app.js': ['app.js', 'application/javascript; charset=utf-8'],
};

const BRIDGE_TIMEOUT_MS = 30_000;

function resolvePythonBin() {
  const custom = (process.env.AGORA_PYTHON || '').trim();
  if (custom) return custom;
  return process.platform === 'win32' ? 'python' : 'python3';
}

function resolveSidecarApiPath() {
  const candidates = [
    resolve(__dirname, '..', '..', 'server', 'sidecar_api.py'),
  ];
  const pluginRoot = (process.env.AGORA_PLUGIN_ROOT || '').trim();
  if (pluginRoot) {
    candidates.push(resolve(pluginRoot, 'server', 'sidecar_api.py'));
  }
  for (const cand of candidates) {
    if (existsSync(cand)) return cand;
  }
  return candidates[0];
}

function resolveDataDir() {
  return (
    (process.env.AGORA_DATA_DIR || '').trim() ||
    (process.env.PLUGIN_DATA || '').trim() ||
    ''
  );
}

function runBridge(cliArgs, stdinPayload = null) {
  const pyBin = resolvePythonBin();
  const scriptPath = resolveSidecarApiPath();
  if (!existsSync(scriptPath)) {
    return Promise.reject(new Error(`Agora sidecar_api.py not found at ${scriptPath}`));
  }

  return new Promise((resolvePromise, rejectPromise) => {
    const child = spawn(pyBin, ['-B', scriptPath, ...cliArgs], {
      cwd: dirname(dirname(scriptPath)),
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
      },
    });

    const stdoutChunks = [];
    const stderrChunks = [];
    let settled = false;

    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      try { child.kill(); } catch {}
      rejectPromise(new Error(`sidecar_api.py timed out after ${BRIDGE_TIMEOUT_MS}ms`));
    }, BRIDGE_TIMEOUT_MS);

    child.stdout.on('data', (chunk) => stdoutChunks.push(chunk));
    child.stderr.on('data', (chunk) => stderrChunks.push(chunk));

    child.on('error', (err) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      rejectPromise(new Error(`Failed to spawn ${pyBin}: ${err.message}`));
    });

    child.on('close', (code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      const stdout = Buffer.concat(stdoutChunks).toString('utf-8').trim();
      const stderr = Buffer.concat(stderrChunks).toString('utf-8').trim();
      if (stdout) {
        try {
          const parsed = JSON.parse(stdout);
          resolvePromise(parsed);
          return;
        } catch (parseErr) {
          rejectPromise(new Error(`Invalid JSON from sidecar_api.py (exit ${code}): ${parseErr.message}`));
          return;
        }
      }
      rejectPromise(
        new Error(stderr || `sidecar_api.py exited with code ${code} without output`),
      );
    });

    if (stdinPayload !== null) {
      child.stdin.write(JSON.stringify(stdinPayload));
    }
    child.stdin.end();
  });
}

const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

for (const [route, [file, contentType]] of Object.entries(STATIC)) {
  app.api(
    route,
    () => new Response(readFileSync(join(__dirname, file), 'utf-8'), { contentType }),
    'GET',
  );
}

app.api(
  '/api/agora',
  async (data) => {
    const conv = String(data.conversationId || data.conversation_id || app.config.conversationId || '').trim();
    const sessionId = String(data.sessionId || data.session_id || '').trim();
    const sinceEventSeq = Number.parseInt(String(data.sinceEventSeq || data.since_event_seq || '0'), 10) || 0;
    const refreshProviders = data.refreshProviders === '1' || data.refreshProviders === 'true' || data.refreshProviders === true;
    const reqEtag = String(data.etag || '').trim();
    const dataDir = resolveDataDir();

    const args = ['snapshot'];
    if (sessionId) args.push('--session-id', sessionId);
    if (conv) args.push('--conversation-id', conv);
    if (sinceEventSeq > 0) args.push('--since-event-seq', String(sinceEventSeq));
    if (refreshProviders) args.push('--refresh-providers');
    if (dataDir) args.push('--data-dir', dataDir);

    const snap = await runBridge(args);
    if (reqEtag && snap && typeof snap.etag === 'string' && snap.etag === reqEtag) {
      return {
        unchanged: true,
        etag: snap.etag,
        conversation_id: snap.conversation_id || conv,
      };
    }
    return snap;
  },
  'GET',
);

app.api(
  '/api/agora/action',
  async (data) => {
    const tool = String(data.tool || '').trim();
    if (!tool) {
      return new Response(
        JSON.stringify({ ok: false, isError: true, summary: 'Missing required tool name.', data: {} }),
        { contentType: 'application/json', status: 400 },
      );
    }
    const toolArgs = data.args && typeof data.args === 'object' && !Array.isArray(data.args) ? data.args : {};
    const conv = String(data.conversation_id || data.conversationId || app.config.conversationId || '').trim();
    const dataDir = resolveDataDir();

    const cliArgs = ['action'];
    if (dataDir) cliArgs.push('--data-dir', dataDir);

    return runBridge(cliArgs, { tool, args: toolArgs, conversation_id: conv });
  },
  'POST',
);

app.run();
