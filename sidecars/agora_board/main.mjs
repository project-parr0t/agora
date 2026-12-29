/**
 * Agora Hive & Swarm Board Sidecar server.
 *
 * Uses a persistent Python JSON-line bridge (`server/sidecar_api.py serve`)
 * so background polling never spawns cold Python processes per tick.
 */
import { execFileSync, spawn } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';

const __dirname = dirname(fileURLToPath(import.meta.url));
const BRIDGE_TIMEOUT_MS = 25000;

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
function resolvePythonBin() {
  if (cachedPythonBin) return cachedPythonBin;
  const candidates = [
    (process.env.AGORA_PYTHON || '').trim(),
    (process.env.PYTHON || '').trim(),
    ...(process.platform === 'win32'
      ? ['python', 'py', 'python3']
      : ['python3', 'python']),
  ].filter(Boolean);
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

class PersistentBridge {
  constructor() {
    this.child = null;
    this.dataDir = '';
    this.nextId = 1;
    this.pending = new Map();
    this.closed = false;
  }

  _spawn(dataDir) {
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
    let buf = '';
    child.stdout.setEncoding('utf8');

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

    child.stderr.on('data', () => {
      // Drain stderr so child never blocks on a full pipe.
    });

    const onExit = (reason) => {
      if (this.child === child) this.child = null;
      for (const [id, entry] of this.pending.entries()) {
        if (entry.child !== child) continue;
        clearTimeout(entry.timer);
        this.pending.delete(id);
        entry.reject(new Error(reason));
      }
    };
    child.on('error', (err) => onExit(`Failed to spawn ${pyBin}: ${err.message}`));
    child.on('close', (code) => onExit(`sidecar_api.py bridge exited (${code})`));
  }

  _ensure(dataDir) {
    if (this.closed) throw new Error('Bridge closed');
    if (this.child && this.child.exitCode === null && !this.child.killed && this.dataDir === dataDir) {
      return;
    }
    if (this.child) {
      try { this.child.kill(); } catch {}
      this.child = null;
    }
    this._spawn(dataDir);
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
        child.stdin.write(JSON.stringify({ id, cmd, params }) + '\n');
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
    const viewAs = String(data.viewAs || data.view_as_agent_id || '').trim();
    const dataDir = resolveDataDir();

    return bridge.request(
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
    return bridge.request('action', { tool, args: toolArgs, conversation_id: conv }, dataDir);
  },
  'POST',
);

app.run();
