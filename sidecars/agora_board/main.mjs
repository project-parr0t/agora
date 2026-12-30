/**
 * Agora Hive & Swarm Board Sidecar server.
 *
 * Uses a persistent Python JSON-line bridge (`server/sidecar_api.py serve`)
 * so background polling never spawns cold Python processes per tick.
 */
import { createHash } from 'node:crypto';
import { execFileSync, spawn } from 'node:child_process';
import { accessSync, constants, existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { delimiter, dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';

const __dirname = dirname(fileURLToPath(import.meta.url));
const BRIDGE_TIMEOUT_MS = 25000;

function redactSecrets(text) {
  let out = String(text || '');
  out = out.replace(/Bearer\s+[A-Za-z0-9._~+/=-]{8,}/gi, 'Bearer [REDACTED]');
  out = out.replace(/\bsk-[A-Za-z0-9_-]{8,}\b/g, 'sk-[REDACTED]');
  out = out.replace(/((?:api[_-]?key|token|secret|password)\s*[:=]\s*["']?)[^\s"',;]+/gi, '$1[REDACTED]');
  out = out.replace(/[A-Za-z]:\\Users\\[^\\/\s]+/g, '[USER_HOME]');
  out = out.replace(/\/(?:Users|home)\/[^/\s]+/g, '[USER_HOME]');
  return out;
}

const STATIC = {
  '/styles.css': ['styles.css', 'text/css; charset=utf-8'],
  '/hive.css': ['hive.css', 'text/css; charset=utf-8'],
  '/hive.js': ['hive.js', 'text/javascript; charset=utf-8'],
  '/mcp_bridge.js': ['mcp_bridge.js', 'text/javascript; charset=utf-8'],
  '/app.js': ['app.js', 'text/javascript; charset=utf-8'],
};

function resolveSidecarApiPath() {
  const candidates = [
    resolve(__dirname, '..', '..', 'server', 'sidecar_api.py'),
    process.env.PLUGIN_ROOT ? resolve(process.env.PLUGIN_ROOT, 'server', 'sidecar_api.py') : '',
  ].filter(Boolean);
  return candidates.find((p) => existsSync(p)) || candidates[0];
}

let cachedPythonBin = '';
function _isUsablePythonFile(filePath) {
  if (!filePath) return false;
  if (process.platform === 'win32' && /\\microsoft\\windowsapps\\/i.test(filePath)) return false;
  try {
    const st = statSync(filePath);
    if (!st.isFile() || st.size === 0) return false;
    if (process.platform !== 'win32') accessSync(filePath, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function _findPythonOnPath(cand) {
  if (isAbsolute(cand) || cand.includes('/') || cand.includes('\\')) {
    return _isUsablePythonFile(cand) ? cand : '';
  }
  const pathEnv = process.env.PATH || process.env.Path || '';
  if (!pathEnv) return '';
  const dirs = pathEnv.split(delimiter).filter(Boolean);
  const hasExt = process.platform === 'win32' && /\.[A-Za-z0-9]+$/.test(cand);
  const exts = process.platform === 'win32'
    ? (process.env.PATHEXT || '.COM;.EXE;.BAT;.CMD').split(';').filter(Boolean)
    : [''];
  for (const rawDir of dirs) {
    const dirClean = rawDir.replace(/^"+|"+$/g, '');
    if (!dirClean) continue;
    if (process.platform === 'win32' && /\\microsoft\\windowsapps(?:\\|$)/i.test(dirClean)) continue;
    const names = hasExt ? [cand] : exts.map((ext) => cand + ext);
    for (const name of names) {
      const full = join(dirClean, name);
      if (_isUsablePythonFile(full)) return full;
    }
  }
  return '';
}

function resolvePythonBin() {
  if (cachedPythonBin) return cachedPythonBin;
  const candidates = [
    (process.env.AGORA_PYTHON || '').trim(),
    (process.env.PYTHON || '').trim(),
    ...(process.platform === 'win32'
      ? ['python', 'py', 'python3']
      : ['python3', 'python']),
  ].filter(Boolean);
  // Fast non-spawning PATH scan first (avoids ~80ms blocking execFileSync('--version')).
  for (const cand of candidates) {
    const found = _findPythonOnPath(cand);
    if (found) {
      cachedPythonBin = found;
      return found;
    }
  }
  for (const cand of candidates) {
    try {
      execFileSync(cand, ['--version'], { stdio: 'ignore', timeout: 3000, windowsHide: true });
      cachedPythonBin = cand;
      return cand;
    } catch {
      // Try next candidate when PATH points to a broken/missing Python executable.
    }
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

function resolveDataDir() {
  const fromEnv =
    (process.env.AGORA_DATA_DIR || '').trim() ||
    (process.env.PLUGIN_DATA || '').trim();
  if (fromEnv) return fromEnv;
  const agyRoot = join(homedir(), '.gemini', 'antigravity');
  if (existsSync(agyRoot)) {
    return join(agyRoot, 'plugin_data', 'agora');
  }
  return '';
}

const BUILD_ID_TTL_MS = 1500;
const NO_CACHE_HEADERS = { 'Cache-Control': 'no-store, max-age=0' };

let cachedBuildId = '';
let cachedBuildIdAt = 0;

function collectBuildEntries(rootDir, subDir, exts, out) {
  const base = join(rootDir, subDir);
  if (!existsSync(base)) return;
  const walk = (dir) => {
    let entries;
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const ent of entries) {
      const full = join(dir, ent.name);
      if (ent.isDirectory()) {
        if (ent.name === '__pycache__' || ent.name === 'node_modules' || ent.name.startsWith('.')) continue;
        walk(full);
      } else if (ent.isFile() && exts.some((e) => ent.name.endsWith(e))) {
        try {
          const st = statSync(full);
          const rel = full.slice(rootDir.length + 1).replace(/\\/g, '/');
          out.push(`${rel}:${st.size}:${Math.trunc(st.mtimeMs * 1000)}`);
        } catch {
          // Ignore transient race during atomic write.
        }
      }
    }
  };
  walk(base);
}

function computeBuildId(force = false) {
  const now = Date.now();
  if (!force && cachedBuildId && now - cachedBuildIdAt < BUILD_ID_TTL_MS) {
    return cachedBuildId;
  }
  const scriptPath = resolveSidecarApiPath();
  const pluginRoot = dirname(dirname(scriptPath));
  const entries = [];
  collectBuildEntries(pluginRoot, 'server', ['.py'], entries);
  collectBuildEntries(pluginRoot, join('sidecars', 'agora_board'), ['.html', '.js', '.css', '.mjs'], entries);
  entries.sort();
  const digest = createHash('sha256').update(entries.join('\n')).digest('hex').slice(0, 12);
  cachedBuildId = digest;
  cachedBuildIdAt = now;
  return digest;
}

class PersistentBridge {
  constructor() {
    this.child = null;
    this.dataDir = '';
    this.workerBuildId = '';
    this.nextId = 1;
    this.pending = new Map();
    this.closed = false;
  }

  _spawn(dataDir, buildId) {
    const pyBin = resolvePythonBin();
    const scriptPath = resolveSidecarApiPath();
    if (!existsSync(scriptPath)) {
      throw new Error(`Agora sidecar_api.py not found at ${scriptPath}`);
    }
    const args = ['-B', scriptPath, 'serve'];
    if (dataDir) args.push('--data-dir', dataDir);

    const child = spawn(pyBin, args, {
      cwd: dirname(dirname(scriptPath)),
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
        PYTHONUNBUFFERED: '1',
      },
    });
    this.child = child;
    this.dataDir = dataDir;
    this.workerBuildId = buildId;
    let buf = '';
    let stderrTail = '';
    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');

    child.stdout.on('data', (chunk) => {
      buf += chunk;
      let nl;
      while ((nl = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        let msg;
        try {
          msg = JSON.parse(line);
        } catch {
          continue;
        }
        const entry = this.pending.get(msg.id);
        if (!entry || entry.child !== child) continue;
        this.pending.delete(msg.id);
        clearTimeout(entry.timer);
        if (msg.ok) entry.resolve(msg.result);
        else entry.reject(new Error(msg.error || msg.result?.summary || 'Bridge error'));
      }
    });

    child.stderr.on('data', (chunk) => {
      stderrTail += chunk;
      if (stderrTail.length > 1500) {
        stderrTail = stderrTail.slice(-1500);
      }
    });

    let exited = false;
    const onExit = (reason) => {
      if (exited) return;
      exited = true;
      if (this.child === child) this.child = null;
      const tail = redactSecrets(stderrTail.trim());
      const fullReason = redactSecrets(tail ? `${reason}: ${tail}` : reason);
      for (const [id, entry] of this.pending.entries()) {
        if (entry.child !== child) continue;
        clearTimeout(entry.timer);
        this.pending.delete(id);
        entry.reject(new Error(fullReason));
      }
    };
    child.stdin.on('error', (err) => onExit(`sidecar_api.py bridge stdin error: ${err?.message || err}`));
    child.on('error', (err) => onExit(`Failed to spawn ${pyBin}: ${err.message}`));
    child.on('close', (code) => onExit(`sidecar_api.py bridge exited (${code})`));
  }

  _ensure(dataDir) {
    if (this.closed) throw new Error('Bridge closed');
    const curBuildId = computeBuildId();
    const alive = this.child && this.child.exitCode === null && !this.child.killed;
    if (alive && this.dataDir === dataDir) {
      if (this.workerBuildId === curBuildId || this.pending.size > 0) {
        return curBuildId;
      }
      // Code changed on disk while idle: recycle Python bridge cleanly.
    }
    if (this.child) {
      try { this.child.kill(); } catch {}
      this.child = null;
    }
    this._spawn(dataDir, curBuildId);
    return curBuildId;
  }

  request(cmd, params, dataDir = '') {
    try {
      this._ensure(dataDir);
    } catch (err) {
      return Promise.reject(err);
    }
    const id = this.nextId++;
    const child = this.child;
    return new Promise((resolvePromise, rejectPromise) => {
      const timer = setTimeout(() => {
        const cur = this.pending.get(id);
        if (!cur || cur.child !== child) return;
        this.pending.delete(id);
        rejectPromise(new Error(`sidecar_api.py '${cmd}' timed out after ${BRIDGE_TIMEOUT_MS}ms`));
      }, BRIDGE_TIMEOUT_MS);
      this.pending.set(id, { child, resolve: resolvePromise, reject: rejectPromise, timer });
      try {
        child.stdin.write(JSON.stringify({ id, cmd, params }) + '\n', 'utf8', (err) => {
          if (!err) return;
          const cur = this.pending.get(id);
          if (!cur || cur.child !== child) return;
          this.pending.delete(id);
          clearTimeout(cur.timer);
          rejectPromise(err);
        });
      } catch (err) {
        this.pending.delete(id);
        clearTimeout(timer);
        rejectPromise(err);
      }
    });
  }

  shutdown() {
    this.closed = true;
    if (this.child) {
      try { this.child.kill(); } catch {}
      this.child = null;
    }
  }
}

const bridge = new PersistentBridge();
process.on('exit', () => bridge.shutdown());
process.on('SIGINT', () => { bridge.shutdown(); process.exit(0); });
process.on('SIGTERM', () => { bridge.shutdown(); process.exit(0); });

const app = new SidecarApp();

app.page(
  '/',
  () => new Response(readFileSync(join(__dirname, 'index.html'), 'utf-8'), {
    contentType: 'text/html; charset=utf-8',
    headers: NO_CACHE_HEADERS,
  }),
);

for (const [route, [file, contentType]] of Object.entries(STATIC)) {
  app.api(
    route,
    () => new Response(readFileSync(join(__dirname, file), 'utf-8'), {
      contentType,
      headers: NO_CACHE_HEADERS,
    }),
    'GET',
  );
}

function resolveConversationId(data) {
  const hostConv = String(app.config.conversationId || '').trim();
  const reqConv = String(data.conversation_id || data.conversationId || '').trim();
  if (hostConv && reqConv && hostConv !== reqConv) {
    return { ok: false, hostConv, reqConv };
  }
  return { ok: true, conv: hostConv || reqConv };
}

app.api(
  '/api/agora',
  async (data) => {
    try {
      const convCheck = resolveConversationId(data);
      if (!convCheck.ok) {
        return new Response(
          JSON.stringify({
            ok: false,
            isError: true,
            code: 'CONVERSATION_MISMATCH',
            summary: `PERMISSION_DENIED: conversation_id mismatch (${convCheck.reqConv} != host ${convCheck.hostConv}).`,
            data: { error: 'CONVERSATION_MISMATCH' },
          }),
          { contentType: 'application/json', status: 403, headers: NO_CACHE_HEADERS },
        );
      }
      const conv = convCheck.conv;
      const sessionId = String(data.sessionId || data.session_id || '').trim();
      const sinceEventSeq = Number.parseInt(String(data.sinceEventSeq || data.since_event_seq || '0'), 10) || 0;
      const refreshProviders = data.refreshProviders === '1' || data.refreshProviders === 'true' || data.refreshProviders === true;
      const reqEtag = String(data.etag || '').trim();
      const viewAs = String(data.viewAs || data.view_as_agent_id || '').trim();
      const dataDir = resolveDataDir();
      const buildId = computeBuildId();

      const out = await bridge.request(
        'snapshot',
        {
          session_id: sessionId,
          conversation_id: conv,
          since_event_seq: sinceEventSeq,
          refresh_providers: refreshProviders,
          etag: reqEtag,
          view_as_agent_id: viewAs,
        },
        dataDir,
      );
      if (out && typeof out === 'object' && !Array.isArray(out)) {
        return { ...out, build_id: buildId };
      }
      return out;
    } catch (err) {
      const msg = redactSecrets(err?.message || err);
      const reqId = `br_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
      return new Response(
        JSON.stringify({ ok: false, isError: true, code: 'AGORA_BRIDGE_FAILED', requestId: reqId, error: msg, summary: msg }),
        { contentType: 'application/json', status: 500, headers: NO_CACHE_HEADERS },
      );
    }
  },
  'GET',
);

app.api(
  '/api/agora/action',
  async (data) => {
    try {
      const tool = String(data.tool || '').trim();
      if (!tool) {
        return new Response(
          JSON.stringify({ ok: false, isError: true, summary: 'Missing required tool name.', data: {} }),
          { contentType: 'application/json', status: 400, headers: NO_CACHE_HEADERS },
        );
      }
      const convCheck = resolveConversationId(data);
      if (!convCheck.ok) {
        return new Response(
          JSON.stringify({
            ok: false,
            isError: true,
            code: 'CONVERSATION_MISMATCH',
            summary: `PERMISSION_DENIED: conversation_id mismatch (${convCheck.reqConv} != host ${convCheck.hostConv}).`,
            data: { error: 'CONVERSATION_MISMATCH' },
          }),
          { contentType: 'application/json', status: 403, headers: NO_CACHE_HEADERS },
        );
      }
      const toolArgs = data.args && typeof data.args === 'object' && !Array.isArray(data.args) ? data.args : {};
      const conv = convCheck.conv;
      const dataDir = resolveDataDir();
      return await bridge.request('action', { tool, args: toolArgs, conversation_id: conv }, dataDir);
    } catch (err) {
      const msg = redactSecrets(err?.message || err);
      const reqId = `br_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
      return new Response(
        JSON.stringify({ ok: false, isError: true, code: 'AGORA_BRIDGE_FAILED', requestId: reqId, error: msg, summary: msg, data: {} }),
        { contentType: 'application/json', status: 500, headers: NO_CACHE_HEADERS },
      );
    }
  },
  'POST',
);

app.run();
