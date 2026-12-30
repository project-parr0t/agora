/**
 * Zero-dependency SEP-1865 MCP Apps JSON-RPC 2.0 postMessage bridge.
 *
 * Implements protocolVersion "2026-01-26": ui/initialize, ui/notifications/initialized,
 * ping, ui/resource-teardown, ui/notifications/tool-result, ui/notifications/tool-input,
 * ui/notifications/host-context-changed, tools/call, ui/message, and size-changed.
 */
(() => {
  const PROTOCOL_VERSION = '2026-01-26';
  const TOKEN_MAP = [
    ['--color-background-primary', '--background'],
    ['--color-background-secondary', '--card'],
    ['--color-background-tertiary', '--secondary'],
    ['--color-background-ghost', '--muted'],
    ['--color-text-primary', '--foreground'],
    ['--color-text-secondary', '--secondary-foreground'],
    ['--color-text-tertiary', '--muted-foreground'],
    ['--color-text-disabled', '--placeholder'],
    ['--color-border-primary', '--border'],
    ['--color-border-secondary', '--card-border'],
    ['--color-ring-primary', '--primary'],
    ['--color-text-inverse', '--primary-foreground'],
    ['--color-text-danger', '--error'],
    ['--font-sans', '--font-family'],
    ['--font-mono', '--editor-font-family'],
  ];

  let nextId = 1, connected = false, tornDown = false, hostCaps = null, hostContext = null, ro = null;
  const pending = new Map();
  const listeners = { toolResult: [], toolInput: [], hostContext: [], teardown: [] };

  function teardown() {
    if (tornDown) return;
    tornDown = true;
    connected = false;
    if (ro) {
      try { ro.disconnect(); } catch {}
      ro = null;
    }
    window.removeEventListener('message', onMessage);
    for (const [id, slot] of pending.entries()) {
      clearTimeout(slot.timer);
      pending.delete(id);
      slot.reject(new Error('MCP App resource torn down'));
    }
  }

  const post = (msg) => {
    if (window.parent && window.parent !== window) window.parent.postMessage(msg, '*');
  };

  function applyHostContext(ctx) {
    if (!ctx || typeof ctx !== 'object') return;
    hostContext = { ...(hostContext || {}), ...ctx };
    const root = document.documentElement;
    if (ctx.theme === 'dark' || ctx.theme === 'light') {
      root.dataset.theme = ctx.theme;
      root.style.colorScheme = ctx.theme;
    }
    const vars = ctx.styles?.variables;
    if (vars && typeof vars === 'object') {
      for (const [k, v] of Object.entries(vars)) {
        if (typeof k === 'string' && k.startsWith('--') && typeof v === 'string') {
          root.style.setProperty(k, v);
        }
      }
      for (const [src, dst] of TOKEN_MAP) {
        if (typeof vars[src] === 'string' && !vars[dst]) root.style.setProperty(dst, vars[src]);
      }
    }
    if (typeof ctx.styles?.css?.fonts === 'string' && !document.getElementById('__mcp-host-fonts')) {
      const style = document.createElement('style');
      style.id = '__mcp-host-fonts';
      style.textContent = ctx.styles.css.fonts;
      document.head.appendChild(style);
    }
  }

  function request(method, params = {}, timeoutMs = 15000) {
    const id = nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error(`MCP App request timeout: ${method}`));
      }, timeoutMs);
      pending.set(id, { resolve, reject, timer });
      post({ jsonrpc: '2.0', id, method, params });
    });
  }

  function notify(method, params = {}) {
    post({ jsonrpc: '2.0', method, params });
  }

  function onMessage(ev) {
    if (window.parent && window.parent !== window && ev.source !== window.parent) return;
    const d = ev.data;
    if (!d || d.jsonrpc !== '2.0') return;
    if (d.id !== undefined && ('result' in d || 'error' in d)) {
      const slot = pending.get(d.id);
      if (!slot) return;
      pending.delete(d.id);
      clearTimeout(slot.timer);
      if (d.error) slot.reject(new Error(d.error.message || `JSON-RPC error ${d.error.code}`));
      else slot.resolve(d.result);
      return;
    }
    if (d.id !== undefined && typeof d.method === 'string') {
      if (d.method === 'ping') { post({ jsonrpc: '2.0', id: d.id, result: {} }); return; }
      if (d.method === 'ui/resource-teardown') {
        if (!tornDown) {
          listeners.teardown.forEach((fn) => { try { fn(d.params); } catch {} });
        }
        post({ jsonrpc: '2.0', id: d.id, result: {} });
        teardown();
        return;
      }
      post({ jsonrpc: '2.0', id: d.id, error: { code: -32601, message: `Method not found: ${d.method}` } });
      return;
    }
    if (d.method === 'ui/notifications/tool-result') {
      listeners.toolResult.forEach((fn) => fn(d.params));
    } else if (d.method === 'ui/notifications/tool-input') {
      listeners.toolInput.forEach((fn) => fn(d.params));
    } else if (d.method === 'ui/notifications/host-context-changed') {
      applyHostContext(d.params);
      listeners.hostContext.forEach((fn) => fn(hostContext));
    }
  }

  window.addEventListener('message', onMessage);

  function startAutoResize() {
    if (ro || typeof ResizeObserver !== 'function') return;
    let raf = 0, lastW = 0, lastH = 0;
    const send = () => {
      if (raf) return;
      raf = requestAnimationFrame(() => {
        raf = 0;
        const w = Math.ceil(window.innerWidth);
        const h = Math.ceil(document.documentElement.scrollHeight);
        if (w !== lastW || h !== lastH) {
          lastW = w; lastH = h;
          notify('ui/notifications/size-changed', { width: w, height: h });
        }
      });
    };
    ro = new ResizeObserver(send);
    ro.observe(document.documentElement);
    if (document.body) ro.observe(document.body);
    send();
  }

  window.AgoraMcpBridge = {
    protocolVersion: PROTOCOL_VERSION,
    on(event, fn) { if (listeners[event] && typeof fn === 'function') listeners[event].push(fn); },
    isConnected: () => connected,
    getHostCapabilities: () => hostCaps,
    getHostContext: () => hostContext,
    applyHostContext,
    async connect({ name = 'Agora', version = '0.1.0', timeoutMs = 4000 } = {}) {
      const res = await request('ui/initialize', {
        appInfo: { name, version },
        appCapabilities: {},
        protocolVersion: PROTOCOL_VERSION,
      }, timeoutMs);
      hostCaps = res?.hostCapabilities || {};
      applyHostContext(res?.hostContext);
      notify('ui/notifications/initialized', {});
      connected = true;
      startAutoResize();
      return res;
    },
    callTool: (name, args = {}) => request('tools/call', { name, arguments: args }),
    sendMessage: (text) => hostCaps?.message
      ? request('ui/message', { role: 'user', content: [{ type: 'text', text: String(text) }] })
      : Promise.resolve(null),
  };
})();
