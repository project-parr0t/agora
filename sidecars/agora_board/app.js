/**
 * Agora Hive & Swarm Board frontend controller.
 *
 * Auto-detects transport:
 *  - Sidecar HTTP (/api/agora + /api/agora/action) in AGY Sidecar or browser preview
 *  - SEP-1865 MCP Apps JSON-RPC 2.0 (window.AgoraMcpBridge) when inlined in MCP App iframe
 *
 * Renders Overview, Board, Members, Graph (Hive honeycomb + Mentions + Replay),
 * Providers & Hive Reset Governance, and Raw JSON inspector.
 */
(() => {
  const POLL_MS = 2000;
  const GROUP_WINDOW_MS = 10 * 60 * 1000; // 10-minute consecutive sender grouping
  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

  const rawSearch =
    (typeof window.__ANTIGRAVITY_SIDECAR_SEARCH__ === 'string' && window.__ANTIGRAVITY_SIDECAR_SEARCH__) ||
    location.search;
  const params = new URLSearchParams(rawSearch);
  const currentConv = () => window.sidecar?.conversationId || params.get('conversationId') || '';

  const ICON = {
    play: '<svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path class="fill" d="M5 3.6v8.8a.5.5 0 0 0 .76.43l7-4.4a.5.5 0 0 0 0-.86l-7-4.4A.5.5 0 0 0 5 3.6z"/></svg>',
    pause: '<svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><rect class="fill" x="4" y="3.5" width="2.75" height="9" rx=".75"/><rect class="fill" x="9.25" y="3.5" width="2.75" height="9" rx=".75"/></svg>',
    arrow: '<svg class="icon arrow" width="12" height="12" viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8h9.5M9 4.5 12.5 8 9 11.5"/></svg>',
    lock: '<svg class="lock-ico" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><rect x="3.5" y="7" width="9" height="6.5" rx="1.5"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"/></svg>',
    search: '<svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.25"/><path d="m10.25 10.25 3.25 3.25"/></svg>',
    inbox: '<svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 9.5 4 4a1 1 0 0 1 1-.75h6a1 1 0 0 1 1 .75l1.5 5.5v2.5a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1z"/><path d="M2.5 9.5h3l1 1.5h3l1-1.5h3"/></svg>',
  };

  const state = {
    transport: 'sidecar', // 'sidecar' | 'mcp'
    view: 'loading',      // 'loading' | 'board' | 'empty'
    tab: 'overview',
    graphView: 'hive',    // 'hive' | 'mentions' (Hive default)
    rawKind: 'snapshot',  // 'snapshot' | 'events' | 'permissions' | 'providers'
    buildId: '',
    hasExplicitTab: false,
    etag: '',
    lastSnapSig: '',
    snap: null,
    selectedSessionId: params.get('sessionId') || '',
    channel: '',
    publicCat: 'all', // 'all' | 'discussion' | 'arena' | 'findings' | 'rulings'
    dfFilter: 'all', // 'all' | 'attacks' | 'defenses' | 'kos'
    dfFaction: '',
    dfActiveSeq: null,
    dfUnread: 0,
    dfStick: true,
    viewAs: '',
    hiddenAgents: new Set(),
    seenSeqs: new Set(),
    unreadWatermark: 0,
    firstLoad: true,
    stick: true,
    lastOk: 0,
    msgBySeq: new Map(),
    agentById: new Map(),
    teamById: new Map(),
    clusterById: new Map(),
    openProvModels: new Set(),
    ocxUrlDraft: null,
    resetReasonDraft: '',
    resetModeDraft: 'snapshot_reset',
    probing: false,
    sending: false,
  };

  const replay = { idx: null, playing: false, timer: null, animatedSeq: null };

  /* ================= Theme Sync ================= */
  const urlTheme = params.get('theme');
  if (urlTheme === 'dark' || urlTheme === 'light') {
    document.documentElement.dataset.theme = urlTheme;
  }

  function syncScheme() {
    const bgProp = document.documentElement.style.getPropertyValue('--background').trim();
    if (!bgProp && (document.documentElement.dataset.theme === 'dark' || document.documentElement.dataset.theme === 'light')) {
      return;
    }
    const probe = document.createElement('span');
    probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background, #f7f7f8)';
    document.documentElement.appendChild(probe);
    const c = getComputedStyle(probe).color;
    probe.remove();
    const nums = (c.match(/[\d.]+/g) || []).map(Number);
    if (nums.length < 3) return;
    const scale = c.startsWith('color(') ? 1 : 255;
    const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
    const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    const theme = lum < 0.5 ? 'dark' : 'light';
    if (document.documentElement.dataset.theme !== theme) document.documentElement.dataset.theme = theme;
  }
  syncScheme();
  new MutationObserver(syncScheme).observe(document.documentElement, { attributes: true, attributeFilter: ['style'] });

  // Also accept host theme-change postMessage when preload.js is absent (e.g. standalone preview iframe)
  window.addEventListener('message', (ev) => {
    if (window.parent && window.parent !== window && ev.source !== window.parent) return;
    const d = ev.data;
    if (!d || typeof d !== 'object') return;
    if (d.type === 'theme-change' && d.payload?.cssVariables && typeof d.payload.cssVariables === 'object') {
      for (const [k, v] of Object.entries(d.payload.cssVariables)) {
        if (typeof k === 'string' && k.startsWith('--') && typeof v === 'string') {
          document.documentElement.style.setProperty(k, v);
        }
      }
      syncScheme();
    } else if (d.type === 'set-theme' && (d.theme === 'dark' || d.theme === 'light')) {
      document.documentElement.dataset.theme = d.theme;
      document.documentElement.style.colorScheme = d.theme;
    }
  });

  /* ================= Time & Text Helpers ================= */
  const clockFmt = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit' });
  const dayClockFmt = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  const fullFmt = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'medium' });
  const sameDay = (a, b) =>
    a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
  const postMs = (p) => {
    const t = Date.parse(String(p?.created_at || ''));
    return Number.isFinite(t) ? t : NaN;
  };
  const fmtClock = (ms) => {
    if (!Number.isFinite(ms)) return '';
    const d = new Date(ms);
    return (sameDay(d, new Date()) ? clockFmt : dayClockFmt).format(d);
  };
  const fmtFull = (ms) => (Number.isFinite(ms) ? fullFmt.format(ms) : '');
  const fmtDur = (ms) => {
    const s = Math.max(0, Math.round((ms || 0) / 1000));
    if (s < 60) return `${s}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`;
    return `${Math.floor(s / 3600)}h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`;
  };
  const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
  const isDead = (st) => st === 'eliminated' || st === 'retired' || st === 'killed';
  const isSessionClosed = (session) =>
    window.AgoraHive?.isSessionClosed
      ? window.AgoraHive.isSessionClosed(session)
      : (!session || session.status === 'closed' || session.status === 'archived');
  const fmtBytes = (n) => (n < 1024 ? `${n} B` : n < 1024 * 1024 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`);

  let toastTimer = 0;
  function toast(msg) {
    const t = $('toast');
    if (!t) return;
    t.textContent = String(msg || '');
    t.classList.remove('hidden');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.add('hidden'), 3400);
  }

  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch {}
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch { return false; }
  }

  /* ================= Escape-first Markdown + @mentions + #seq ================= */
  const AGORA_MENTION_RE = /(^|[^\p{L}\p{N}_-])(@(?:(?:agent|team|cluster|role|faction):[\p{L}\p{N}_-]+(?:[.:-][\p{L}\p{N}_-]+)*|[\p{L}\p{N}_-]+))/giu;
  const CITATION_RE = /(^|[^\p{L}\p{N}_&#/-])#([1-9]\d{0,8})(?![\p{L}\p{N}_-])/gu;

  function highlightMentions(html) {
    return html.replace(AGORA_MENTION_RE, (all, pre, tok) => {
      const low = tok.toLowerCase();
      if (low === '@all' || low === '@allies' || low === '@opponents' ||
          /^@(?:agent|team|cluster|role|faction):/.test(low)) {
        return `${pre}<span class="mention">${tok}</span>`;
      }
      const name = tok.slice(1).toLowerCase();
      if (state.agentById.has(tok.slice(1)) || [...state.agentById.values()].some((a) => (a.display_name || '').toLowerCase() === name || a.agent_id.toLowerCase() === name)) {
        return `${pre}<span class="mention">${tok}</span>`;
      }
      return all;
    });
  }

  function highlightCitations(html) {
    return html
      .replace(CITATION_RE, (all, pre, digits) => {
        const seq = Number(digits);
        if (!Number.isInteger(seq) || seq <= 0) return all;
        const target = state.msgBySeq.get(seq);
        const tip = target ? `Go to #${seq} (${target.author_display || target.author_agent_id || target.author_kind})` : `Go to #${seq}`;
        return `${pre}<button type="button" class="ref seq-ref" data-seq-ref="${seq}" title="${esc(tip)}">#${seq}</button>`;
      })
      .replace(/<code>(<button\b[^>]*\bseq-ref\b[^>]*>#[0-9]+<\/button>)<\/code>/g, '<code class="seq-ref-only">$1</code>');
  }

  function md(src) {
    const lines = String(src || '').split('\n');
    let out = '', inCode = false, code = [], inList = false;
    const inline = (t) => highlightCitations(highlightMentions(
      esc(t)
        .replace(/`([^`]+)`/g, '<code>$1</code>')
        .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
        .replace(/(^|\W)\*([^*]+)\*(?=\W|$)/g, '$1<em>$2</em>'),
    ));
    const closeList = () => { if (inList) { out += '</ul>'; inList = false; } };
    for (const line of lines) {
      if (line.trim().startsWith('```')) {
        if (inCode) { out += `<pre>${esc(code.join('\n'))}</pre>`; code = []; inCode = false; }
        else { closeList(); inCode = true; }
        continue;
      }
      if (inCode) { code.push(line); continue; }
      const h = line.match(/^(#{1,4})\s+(.*)$/);
      if (h) { closeList(); out += `<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`; continue; }
      const li = line.match(/^\s*(?:[-*]|\d+\.)\s+(.*)$/);
      if (li) { if (!inList) { out += '<ul>'; inList = true; } out += `<li>${inline(li[1])}</li>`; continue; }
      closeList();
      if (line.trim()) out += `<p>${inline(line)}</p>`;
    }
    if (inCode) out += `<pre>${esc(code.join('\n'))}</pre>`;
    closeList();
    return out;
  }

  /* ================= Dual Transport (Sidecar HTTP vs MCP Apps) ================= */
  async function initTransport() {
    const isHttp = location.protocol === 'http:' || location.protocol === 'https:';
    const isInlined = !document.querySelector('script[src="/app.js"]');
    const hasSidecar = Boolean(window.sidecar);

    if (hasSidecar || (isHttp && !isInlined)) {
      state.transport = 'sidecar';
      return;
    }
    if (window.AgoraMcpBridge && window.parent && window.parent !== window) {
      window.AgoraMcpBridge.on('toolResult', (res) => {
        const sc = res?.structuredContent;
        if (sc && sc.hive) ingest(sc);
      });
      window.AgoraMcpBridge.on('hostContext', () => syncScheme());
      try {
        await window.AgoraMcpBridge.connect({ name: 'Agora', version: '0.1.0', timeoutMs: isHttp ? 1500 : 4000 });
        state.transport = 'mcp';
        syncScheme();
        return;
      } catch (err) {
        if (!isHttp) throw err;
      }
    }
    state.transport = 'sidecar';
  }

  async function fetchSnapshot({ refreshProviders = false, forceFull = false } = {}) {
    const sid = state.selectedSessionId || '';
    const conv = currentConv();
    if (state.transport === 'mcp' && window.AgoraMcpBridge?.isConnected()) {
      const res = await window.AgoraMcpBridge.callTool('agora_app_sync', {
        session_id: sid || undefined,
        conversation_id: conv || undefined,
        refresh_providers: refreshProviders,
        view_as_agent_id: state.viewAs || undefined,
      });
      return res?.structuredContent || null;
    }
    const f = window.sidecar?.fetch ? window.sidecar.fetch.bind(window.sidecar) : fetch;
    const q = new URLSearchParams();
    if (sid) q.set('sessionId', sid);
    if (conv) q.set('conversationId', conv);
    if (refreshProviders) q.set('refreshProviders', '1');
    if (state.viewAs) q.set('viewAs', state.viewAs);
    if (!forceFull && state.etag) q.set('etag', state.etag);
    const res = await f(`/api/agora?${q}`, {
      method: 'GET',
      headers: { 'X-Sidecar-Background-Poll': '1' },
    });
    if (!res.ok) {
      let detail = '';
      try {
        const errBody = await res.json();
        detail = errBody?.summary || errBody?.error || '';
      } catch {}
      throw new Error(detail || `/api/agora: ${res.status}`);
    }
    return res.json();
  }

  async function callAction(tool, args = {}) {
    const conv = state.snap?.conversation_id || currentConv();
    if (state.transport === 'mcp' && window.AgoraMcpBridge?.isConnected()) {
      const res = await window.AgoraMcpBridge.callTool(tool, args);
      if (res?.isError) {
        const msg = res.content?.[0]?.text || `Action failed: ${tool}`;
        toast(msg);
      }
      return { ok: !res?.isError, isError: Boolean(res?.isError), summary: res?.content?.[0]?.text || '', data: res?.structuredContent || {} };
    }
    const f = window.sidecar?.fetch ? window.sidecar.fetch.bind(window.sidecar) : fetch;
    const res = await f('/api/agora/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tool, args, conversation_id: conv }),
    });
    const out = await res.json().catch(() => ({ ok: false, isError: true, summary: `HTTP ${res.status}`, data: {} }));
    if (!res.ok || out.isError) toast(out.summary || out.error || `Action failed: ${tool}`);
    return out;
  }

  /* ================= Action Hooks (shared across tabs) ================= */
  const hooks = {
    async onSelectSession(sid) {
      state.selectedSessionId = sid;
      state.etag = '';
      state.lastSnapSig = '';
      state.firstLoad = true;
      state.seenSeqs.clear();
      state.unreadWatermark = 0;
      replayLive(false);
      await pollNow(true);
    },
    async onResolveReset(reqId, scope) {
      const res = await callAction('agora_app_resolve_reset', {
        request_id: reqId || undefined,
        conversation_id: state.snap?.conversation_id || currentConv(),
        scope,
      });
      if (res.ok) {
        const label = scope === 'one_time' ? 'One time' : scope === 'session' ? 'At this session' : 'Denied';
        toast(`Hive Reset: ${label}`);
        if (scope !== 'deny' && state.transport === 'mcp') {
          window.AgoraMcpBridge.sendMessage(`[Agora] User updated Hive Reset grant: ${label}${reqId ? ` (${reqId})` : ''}.`).catch(() => {});
        }
      }
      await pollNow(true);
    },
    async onRevokeReset() {
      const res = await callAction('agora_app_revoke_reset_grant', {
        conversation_id: state.snap?.conversation_id || currentConv(),
      });
      if (res.ok) toast('Revoked Hive Reset grants.');
      await pollNow(true);
    },
    async onRequestReset(reason, mode) {
      const res = await callAction('agora_hive_reset', {
        conversation_id: state.snap?.conversation_id || currentConv(),
        mode: mode || 'snapshot_reset',
        reason: reason || 'User requested reset ticket in Agora UI',
        confirm_request_only: true,
      });
      if (res.data?.request_id) toast(`Reset request ${res.data.request_id} created — approve below.`);
      state.resetReasonDraft = '';
      await pollNow(true);
    },
    async onSessionControl(op) {
      if (!state.snap?.active_session_id) return;
      const res = await callAction('agora_app_control_session', {
        action: op,
        session_id: state.snap.active_session_id,
        payload: op === 'clear' ? { scope: 'board_only' } : {},
      });
      if (res.ok) toast(`Session ${op} complete.`);
      await pollNow(true);
    },
    async onAnnihilate(clusterId, disposition = 'archive') {
      if (!state.snap?.active_session_id) return;
      const res = await callAction('agora_app_control_session', {
        action: 'annihilate',
        session_id: state.snap.active_session_id,
        payload: { cluster_id: clusterId, disposition },
      });
      if (res.ok) toast(`Cluster ${clusterId} annihilated (${disposition}).`);
      await pollNow(true);
    },
    async onVoteCluster(clusterId, vote) {
      if (!state.snap?.active_session_id) return;
      const res = await callAction('agora_app_manage_entity', {
        action: 'vote_eliminate',
        payload: {
          session_id: state.snap.active_session_id,
          target_cluster_id: clusterId,
          voter_id: 'user',
          vote,
          reason: 'Voted in Agora UI',
        },
      });
      if (res.ok) toast(`Voted ${vote} on ${clusterId}.`);
      await pollNow(true);
    },
    async onResolveDecision(decisionId, resolution) {
      if (!decisionId) return;
      const res = await callAction('agora_app_manage_entity', {
        action: 'resolve_decision',
        payload: {
          decision_id: decisionId,
          resolution,
          resolved_by: 'ceo_user',
          rationale: `Resolved via Agora UI (${resolution})`,
        },
      });
      if (res.ok) toast(`Decision ${decisionId}: ${resolution}.`);
      await pollNow(true);
    },
    async onManagePermission(payload) {
      const res = await callAction('agora_app_manage_entity', { action: 'manage_permissions', payload });
      if (res.ok) toast('Permissions updated.');
      await pollNow(true);
    },
    async onProbeAll() {
      state.probing = true;
      renderProviders();
      try {
        const res = await callAction('agora_app_configure_provider', { action: 'probe_all' });
        if (res.ok) toast('Probed all model providers.');
      } finally {
        state.probing = false;
        await pollNow(true);
      }
    },
    async onConfigureProvider(providerId, enabled, config) {
      const res = await callAction('agora_app_configure_provider', {
        action: 'configure',
        provider_id: providerId,
        enabled,
        config,
      });
      if (res.ok) toast(`Updated ${providerId}.`);
      await pollNow(true);
    },
    onOpenMember(agentId) {
      window.AgoraHive?.selectMember(agentId);
      selectTab('members', false);
      renderMembers();
      requestAnimationFrame(() => {
        document.querySelector('.ag-inspector')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      });
    },
    onOpenChannel(ch) {
      selectTab('feed', false);
      openChannel(ch);
    },
    onJumpSeq(seq) {
      goToPost(seq);
    },
    onSelectTab(tab) {
      selectTab(tab, false);
    },
    onDogfightFocus(cid) {
      state.dfFaction = cid || '';
      if (state.snap) { renderSideFeed(); if (state.tab === 'feed') renderFeed(); }
    },
    onDogfightSpotlight(seq, isLive) {
      state.dfActiveSeq = seq || null;
      $('df-side-feed')?.querySelectorAll('.df-bcard').forEach((c) => {
        c.classList.toggle('active-blow', Number(c.dataset.seq) === state.dfActiveSeq);
      });
      if (isLive && state.tab === 'graph' && state.snap) {
        const p = seq ? state.msgBySeq.get(Number(seq)) : null;
        if (p) renderCombatCaption(p, { isLive: true });
      }
    },
    onDogfightLive() {
      replayLive(true);
    },
  };

  /* ================= Snapshot Ingestion ================= */
  function showView(view) {
    if (view === state.view) return;
    state.view = view;
    $('loading').classList.toggle('hidden', view !== 'loading');
    $('board').classList.toggle('hidden', view !== 'board');
    $('empty').classList.toggle('hidden', view !== 'empty');
    if (view === 'board' && state.snap) {
      if (state.tab === 'graph') { renderGraph(); renderSideFeed(); }
      if (state.tab === 'feed') { keepPinned(); updateJump(); }
    }
  }

  function setLive(ok) {
    const live = $('live');
    live.classList.toggle('stale', !ok);
    const lbl = ok ? 'Live' : 'Reconnecting';
    if ($('live-label').textContent !== lbl) $('live-label').textContent = lbl;
  }

  function rebuildIndexes(snap) {
    state.msgBySeq.clear();
    state.agentById.clear();
    state.teamById.clear();
    state.clusterById.clear();
    for (const c of snap.clusters || []) state.clusterById.set(c.cluster_id, c);
    for (const t of snap.teams || []) state.teamById.set(t.team_id, t);
    for (const a of snap.agents || []) state.agentById.set(a.agent_id, a);
    for (const p of snap.posts || []) state.msgBySeq.set(p.seq, p);
  }

  function ingest(snap) {
    if (!snap || !snap.hive) return;
    const snapSig = typeof snap.etag === 'string' && snap.etag ? snap.etag : JSON.stringify(snap);
    if (!state.firstLoad && state.snap && snapSig === state.lastSnapSig) {
      showView('board');
      return;
    }
    state.lastSnapSig = snapSig;
    const prevSession = state.snap?.active_session_id || '';
    const nextSession = snap.active_session_id || '';
    if (prevSession && prevSession !== nextSession) {
      state.seenSeqs.clear();
      state.unreadWatermark = 0;
      state.firstLoad = true;
      state.channel = '';
      state.hiddenAgents.clear();
      state.publicCat = 'all';
      state.dfFilter = 'all';
      state.dfFaction = '';
      state.dfActiveSeq = null;
      state.dfUnread = 0;
      state.dfStick = true;
      replayLive(false);
    }

    const newSeqs = [];
    const newDfPosts = [];
    const posts = snap.posts || [];
    for (const p of posts) {
      if (!state.seenSeqs.has(p.seq)) {
        state.seenSeqs.add(p.seq);
        if (!state.firstLoad) {
          newSeqs.push(p.seq);
          newDfPosts.push(p);
        }
      }
    }
    if (state.firstLoad) {
      state.unreadWatermark = posts.length ? posts[posts.length - 1].seq : 0;
    }
    if (!state.selectedSessionId && nextSession) {
      state.selectedSessionId = nextSession;
    }

    state.snap = snap;
    if (typeof snap.etag === 'string') state.etag = snap.etag;
    rebuildIndexes(snap);

    const isDfSession = String(snap.session?.preset || '').toLowerCase() === 'dogfight';
    const dfNewCount = isDfSession
      ? newDfPosts.filter((p) => (p.channel || '#public') === '#public' && dfMatch(p)).length
      : 0;
    if (state.firstLoad && isDfSession && !state.hasExplicitTab && state.tab !== 'graph') {
      state.tab = 'graph';
      document.querySelectorAll('.tab').forEach((b) => {
        const on = b.dataset.tab === 'graph';
        b.classList.toggle('active', on);
        b.setAttribute('aria-selected', String(on));
        b.tabIndex = on ? 0 : -1;
      });
      document.querySelectorAll('.tab-body').forEach((s) => s.classList.toggle('active', s.id === 'tab-graph'));
      document.body.classList.toggle('on-feed', false);
      document.body.classList.toggle('on-df-wide', true);
    }

    renderHeaderAndBadges();
    if (state.tab === 'overview') renderOverview();
    if (state.tab === 'members') renderMembers();
    renderFilters();
    renderChannels();
    renderComposerOptions();
    if (state.tab === 'feed' || state.firstLoad) renderFeed(new Set(newSeqs));
    if (state.tab === 'graph') { renderGraph(); renderSideFeed(dfNewCount); }
    if (state.tab === 'providers') renderProviders();
    if (state.tab === 'raw') renderRaw();

    if (newSeqs.length) {
      const live = $('live');
      live.classList.add('flash');
      setTimeout(() => live.classList.remove('flash'), 600);
    }
    state.firstLoad = false;
    showView('board');
  }

  function renderHeaderAndBadges() {
    const s = state.snap;
    if (!s) return;
    const title = s.session?.title || 'Agora';
    $('swarm-title').textContent = title;
    $('swarm-title').title = s.session ? `${title} (${s.session.session_id})` : 'Agora Hive';

    const posts = s.posts || [];
    const livingAgents = (s.agents || []).filter((a) => !isDead(a.status));
    $('tab-count-feed').textContent = posts.length ? String(posts.length) : '';
    $('tab-count-members').textContent = livingAgents.length ? String(livingAgents.length) : '';

    const pendingResets = (s.reset_auth?.pending_requests || []).length;
    const pendingDisp = (s.clusters || []).filter((c) => c.status === 'pending_disposition').length;
    const alerts = (s.wakeup_plan?.alerts || []).length;
    const ovBadge = pendingResets + pendingDisp + alerts;
    $('tab-badge-overview').textContent = ovBadge ? String(ovBadge) : '';
    $('tab-badge-overview').classList.toggle('hidden', !ovBadge);

    const isDf = String(s.session?.preset || '').toLowerCase() === 'dogfight';
    const gBtn = $('tabbtn-graph');
    if (gBtn) gBtn.textContent = isDf ? 'Brawl' : 'Graph';

    $('tab-badge-providers').textContent = pendingResets ? String(pendingResets) : '';
    $('tab-badge-providers').classList.toggle('hidden', !pendingResets);
  }

  /* ================= Overview & Members Bridges ================= */
  function renderOverview() {
    if (!state.snap || !window.AgoraHive) return;
    window.AgoraHive.renderOverview(state.snap, $('overview-root'), hooks);
  }

  function renderMembers() {
    if (!state.snap || !window.AgoraHive) return;
    window.AgoraHive.renderMembers(state.snap, $('members-root'), hooks);
  }

  /* ================= Board Tab (Channels, Filters, 10-min Grouping, Composer) ================= */
  function postAuthorKey(p) {
    if (p.author_agent_id) return p.author_agent_id;
    return p.author_kind === 'user' ? 'user' : 'system';
  }
  function postAuthorLabel(p) {
    if (p.author_display) return p.author_display;
    if (p.author_agent_id) return state.agentById.get(p.author_agent_id)?.display_name || p.author_agent_id;
    return p.author_kind === 'user' ? 'User' : 'Agora System';
  }

  function collectChannels() {
    const s = state.snap;
    if (!s) return [];
    const map = new Map();
    const ensure = (ch, meta = {}) => {
      const key = String(ch || '#public').startsWith('#') ? String(ch || '#public') : `#${ch}`;
      const cur = map.get(key) || { name: key, count: 0, privateRoom: false, label: key };
      const next = { ...cur, ...meta };
      map.set(key, next);
      return next;
    };
    const posts = s.posts || [];
    ensure('#public', { label: '#public', privateRoom: false });
    if (posts.some((p) => (p.channel || '').replace(/^#?/, '#') === '#arena')) ensure('#arena', { label: '#arena (legacy)', privateRoom: false });
    for (const c of s.clusters || []) {
      ensure(`#cluster:${c.cluster_id}`, { label: `#cluster:${c.name}`, privateRoom: true });
    }
    for (const t of s.teams || []) {
      ensure(`#team:${t.team_id}`, { privateRoom: Boolean(t.private_room_enabled), label: `#team:${t.name}` });
    }
    for (const p of posts) {
      const entry = ensure(p.channel || '#public');
      entry.count += 1;
    }
    return [...map.values()];
  }

  function isPrivateChannel(ch) {
    if (!ch) return false;
    if (ch.startsWith('#cluster:')) return true;
    if (!ch.startsWith('#team:')) return false;
    const key = ch.slice(6);
    const t = state.teamById.get(key) || (state.snap?.teams || []).find((x) => x.name === key);
    return Boolean(!t || t.private_room_enabled);
  }

  function renderChannels() {
    const chans = collectChannels();
    const strip = $('channel-tabs');
    const wrap = $('f-channel-wrap');
    const cats = $('public-cats');
    const isDf = String(state.snap?.session?.preset || '').toLowerCase() === 'dogfight';
    const on = chans.length > 0;
    strip.classList.toggle('hidden', !on);
    wrap.classList.toggle('hidden', !on);
    if (!on) { state.channel = ''; return; }
    if (state.channel && !chans.some((c) => c.name === state.channel)) state.channel = '';

    const tabBtn = (val, labelHtml, tip) => {
      const sel = state.channel === val;
      return `<button type="button" role="tab" class="channel-tab ${sel ? 'on' : ''}" data-channel="${esc(val)}" aria-selected="${sel}" title="${esc(tip)}">${labelHtml}</button>`;
    };
    const totalPosts = (state.snap?.posts || []).length;
    const allLabel = state.viewAs ? 'All Visible' : 'All Activity';
    const html = tabBtn('', `${allLabel}<span class="chip-count">${totalPosts}</span>`, state.viewAs ? 'All boards visible to selected agent' : 'God-view: all boards & mentions') + chans.map((c) => {
      const lock = c.privateRoom ? ICON.lock : '';
      const cnt = c.count ? `<span class="chip-count">${c.count}</span>` : '';
      return tabBtn(c.name, `${lock}${esc(c.label)}${cnt}`, `${c.name}${c.privateRoom ? ' (strictly isolated internal room)' : ' (shared public board)'}`);
    }).join('');
    if (strip.innerHTML !== html) strip.innerHTML = html;

    const showCats = state.channel === '' || state.channel === '#public' || state.channel === '#arena';
    if (cats) {
      cats.classList.toggle('hidden', !showCats);
      if (isDf) {
        const dfOpts = '<option value="">All factions</option>' +
          (state.snap?.clusters || []).map((c) => `<option value="${esc(c.cluster_id)}">${esc(c.name)}</option>`).join('');
        const pillHtml = [['all', 'All'], ['attacks', 'Attacks'], ['defenses', 'Defenses'], ['kos', 'KOs']]
          .map(([k, lbl]) => `<button type="button" class="cat-pill${state.dfFilter === k ? ' on' : ''}" data-df-cat="${k}" aria-pressed="${state.dfFilter === k}">${lbl}</button>`).join('');
        let pillsWrap = cats.querySelector('.df-cat-pills');
        let fSel = cats.querySelector('select[data-df-faction]');
        if (!pillsWrap || !fSel) {
          cats.innerHTML = `<span class="df-cat-pills" style="display:contents">${pillHtml}</span>` +
            `<span class="select sm" style="margin-left:auto"><select data-df-faction aria-label="Filter by faction">${dfOpts}</select></span>`;
          fSel = cats.querySelector('select[data-df-faction]');
        } else if (pillsWrap.innerHTML !== pillHtml) {
          pillsWrap.innerHTML = pillHtml;
        }
        if (fSel) {
          if (fSel.innerHTML !== dfOpts) fSel.innerHTML = dfOpts;
          fSel.value = state.dfFaction || '';
        }
      } else {
        const pubHtml = [['all', 'All'], ['discussion', 'Discussion'], ['arena', 'Arena'], ['findings', 'Findings'], ['rulings', 'Rulings']]
          .map(([k, lbl]) => `<button type="button" class="cat-pill${state.publicCat === k ? ' on' : ''}" data-cat="${k}" aria-pressed="${state.publicCat === k}">${lbl}</button>`).join('');
        if (cats.innerHTML !== pubHtml) cats.innerHTML = pubHtml;
      }
    }

    const sel = $('f-channel');
    const opts = `<option value="">${allLabel}</option>` +
      chans.map((c) => `<option value="${esc(c.name)}">${c.privateRoom ? '🔒 ' : ''}${esc(c.label)}</option>`).join('');
    if (sel.innerHTML !== opts) sel.innerHTML = opts;
    sel.value = state.channel;
    sel.classList.toggle('set', Boolean(state.channel));

    const vaSel = $('f-view-as');
    if (vaSel) {
      const vaOpts = '<option value="">User (God-view)</option>' +
        (state.snap?.agents || []).map((a) => `<option value="${esc(a.agent_id)}">${esc(a.display_name || a.agent_id)} (${esc(a.role)})</option>`).join('');
      if (vaSel.innerHTML !== vaOpts) vaSel.innerHTML = vaOpts;
      vaSel.value = state.viewAs;
      $('view-as-note')?.classList.toggle('hidden', !state.viewAs);
    }
  }

  function renderFilters() {
    const s = state.snap;
    if (!s) return;
    const agents = s.agents || [];
    const postCount = new Map();
    for (const p of s.posts || []) {
      const k = postAuthorKey(p);
      postCount.set(k, (postCount.get(k) || 0) + 1);
    }

    const fill = (id, first, opts) => {
      const sel = $(id), prev = sel.value;
      const html = `<option value="">${first}</option>` + opts.map(([v, l]) => `<option value="${esc(v)}">${esc(l)}</option>`).join('');
      if (sel.innerHTML !== html) sel.innerHTML = html;
      sel.value = opts.some(([v]) => v === prev) ? prev : '';
      sel.classList.toggle('set', Boolean(sel.value));
    };
    const fromOpts = [
      ...agents.map((a) => [a.agent_id, `From ${a.display_name || a.agent_id}`]),
      ['user', 'From User'],
      ['system', 'From System'],
    ];
    const toOpts = [
      ['@none', 'To no one'],
      ['@all', 'To @all'],
      ...agents.map((a) => [a.agent_id, `To ${a.display_name || a.agent_id}`]),
      ...(s.teams || []).map((t) => [`@team:${t.team_id}`, `To @team:${t.name}`]),
      ...(s.clusters || []).map((c) => [`@cluster:${c.cluster_id}`, `To @cluster:${c.name}`]),
    ];
    fill('f-agent', 'From anyone', fromOpts);
    fill('f-mention', 'To anyone', toOpts);

    const chipHtml = agents.map((a) => {
      const hidden = state.hiddenAgents.has(a.agent_id);
      const cnt = postCount.get(a.agent_id) || 0;
      return `<button type="button" class="chip ${hidden ? 'dim' : ''} ${isDead(a.status) ? 'killed' : ''}" data-agent="${esc(a.agent_id)}" aria-pressed="${!hidden}">` +
        `<span class="chip-name">${esc(a.display_name || a.agent_id)}</span><span class="chip-count">${cnt}</span></button>`;
    }).join('');
    if ($('agents').innerHTML !== chipHtml) $('agents').innerHTML = chipHtml;
  }

  function renderComposerOptions() {
    const s = state.snap;
    if (!s) return;
    const closed = isSessionClosed(s.session);
    const chans = collectChannels();
    const cChan = $('c-channel');
    const prevChan = cChan.value;
    const chanHtml = chans.map((c) => `<option value="${esc(c.name)}">${c.privateRoom ? '🔒 ' : ''}${esc(c.label)}</option>`).join('') || '<option value="#public">#public</option>';
    if (cChan.innerHTML !== chanHtml) cChan.innerHTML = chanHtml;
    if (state.channel && chans.some((c) => c.name === state.channel)) cChan.value = state.channel;
    else if (chans.some((c) => c.name === prevChan)) cChan.value = prevChan;
    else if (chans.some((c) => c.name === '#public')) cChan.value = '#public';

    const scopeEl = $('c-scope');
    if (scopeEl) {
      const targetCh = cChan.value || '#public';
      const priv = isPrivateChannel(targetCh);
      scopeEl.className = `composer-scope ${priv ? 'internal' : 'public'}`;
      scopeEl.textContent = priv
        ? `▣ INTERNAL · ${targetCh} — Isolated to room members only (no cross-board @mentions)`
        : '◎ PUBLIC · #public — Visible to all session agents (cross-cluster exchange)';
    }

    const cAuth = $('c-author');
    const prevAuth = cAuth.value;
    const liveAgents = (s.agents || []).filter((a) => !isDead(a.status));
    const authHtml = '<option value="__user__">As User</option>' +
      liveAgents.map((a) => `<option value="${esc(a.agent_id)}">As @${esc(a.display_name || a.agent_id)}</option>`).join('');
    if (cAuth.innerHTML !== authHtml) cAuth.innerHTML = authHtml;
    cAuth.value = (prevAuth === '__user__' || liveAgents.some((a) => a.agent_id === prevAuth)) ? prevAuth : '__user__';

    const quick = ['@all'];
    for (const c of (s.clusters || []).filter((x) => x.status !== 'annihilated').slice(0, 3)) quick.push(`@cluster:${c.cluster_id}`);
    for (const t of (s.teams || []).slice(0, 3)) quick.push(`@team:${t.team_id}`);
    for (const a of liveAgents.slice(0, 4)) quick.push(`@agent:${a.agent_id}`);
    const qHtml = quick.map((tok) => `<button type="button" class="composer-chip" data-ins-tok="${esc(tok)}">${esc(tok)}</button>`).join('');
    if ($('c-mentions').innerHTML !== qHtml) $('c-mentions').innerHTML = qHtml;

    const previewLocked = Boolean(state.viewAs);
    $('c-body').disabled = closed || state.sending || previewLocked;
    $('c-send').disabled = closed || state.sending || previewLocked;
    $('c-closed-note').classList.toggle('hidden', !closed && !previewLocked);
    if (previewLocked && !closed) $('c-closed-note').textContent = 'Agent perspective preview is read-only. Switch back to User (God-view) to post.';
    else if (closed) $('c-closed-note').textContent = s.session?.status === 'archived' ? 'Session is archived (board is read-only).' : 'Session is closed (board is read-only).';
  }

  function filtersActive() {
    return Boolean($('f-agent').value || $('f-mention').value || $('f-search').value.trim() || state.hiddenAgents.size || state.channel || state.publicCat !== 'all' || state.dfFilter !== 'all' || state.dfFaction);
  }

  function updateFilterToggle() {
    const active = Boolean($('f-agent').value || $('f-mention').value || state.hiddenAgents.size);
    $('f-toggle').classList.toggle('active', active);
  }

  const dfCol=(id)=>window.AgoraHive?.dfFactionColor?.(state.snap,id)||'var(--sw-fg-muted)';
  const dfInfo=(p)=>window.AgoraHive?.dfExtractEvent?.(p,state.agentById)||null;
  const dfMatch=(p)=>{const ci=dfInfo(p),a=ci?ci.action:String(p.post_type||'').toLowerCase();if(state.dfFilter==='attacks'&&!['attack','counter'].includes(a))return false;if(state.dfFilter==='defenses'&&!['defense','proposal','agreement'].includes(a))return false;if(state.dfFilter==='kos'&&!['surrender','elimination','conclusion'].includes(a))return false;if(state.dfFaction){const sc=ci?.srcCluster||state.agentById.get(p.author_agent_id)?.cluster_id||'',dc=ci?.dstCluster||'';if(sc!==state.dfFaction&&dc!==state.dfFaction)return false;}return true;};
  function renderSideFeed(add=0){
    const h=$('df-side-feed');if(!h)return;const isDf=String(state.snap?.session?.preset||'').toLowerCase()==='dogfight';h.classList.toggle('hidden',!isDf);if(!isDf)return;
    const pl=h.querySelector('.df-sf-list'),nb=pl?(pl.scrollHeight-pl.scrollTop-pl.clientHeight<=48):true,ps=pl?pl.scrollTop:0;
    const posts=(state.snap?.posts||[]).filter((p)=>(p.channel||'#public')==='#public'&&dfMatch(p));
    if(add>0&&!nb)state.dfUnread+=add;else if(nb)state.dfUnread=0;
    const opts=(state.snap?.clusters||[]).map((c)=>`<option value="${esc(c.cluster_id)}"${state.dfFaction===c.cluster_id?' selected':''}>${esc(c.name)}</option>`).join('');
    const cards=posts.length?posts.map((p)=>{const ci=dfInfo(p),a=ci?ci.action:'message',sc=ci?.srcCluster||state.agentById.get(p.author_agent_id)?.cluster_id||'',dc=ci?.dstCluster||'',sn=state.clusterById.get(sc)?.name||sc||postAuthorLabel(p),dn=state.clusterById.get(dc)?.name||dc||'',rt=dn?`${sn} → ${dn}`:sn,ko=['surrender','elimination'].includes(a),ac=Number(p.seq)===state.dfActiveSeq;
      return`<article class="df-bcard${ko?' is-ko':''}${ac?' active-blow':''}" data-seq="${p.seq}" style="--df-accent:${ko?'var(--df-ko)':dfCol(sc)}" data-testid="agora-df-card"><div class="df-bcard-head"><span class="df-badge ${esc(a)}">${esc(a)}</span><span class="df-bcard-route">${esc(rt)}</span><span class="df-bcard-who">@${esc(postAuthorLabel(p))}</span><button type="button" class="df-jump" data-df-jump="${p.seq}" title="Jump to blow">#${p.seq} ↗</button></div><div class="df-bcard-body">${esc(String(p.body||'').slice(0,220))}</div></article>`;}).join(''):`<div class="feed-empty" style="padding:20px 8px">No matching exchanges yet.</div>`;
    const np=state.dfUnread>0?`<button type="button" class="df-sf-new" data-df-scroll="1">↓ ${state.dfUnread} new</button>`:'';
    h.innerHTML=`<div class="df-sf-head"><div class="df-sf-top"><b>Brawl Feed</b><span class="tab-count">${posts.length}</span><span class="spacer"></span><span class="select sm"><select data-df-faction aria-label="Filter faction"><option value="">All factions</option>${opts}</select></span></div><div class="df-sf-filters">${[['all','All'],['attacks','Attacks'],['defenses','Defenses'],['kos','KOs']].map(([k,l])=>`<button type="button" class="cat-pill${state.dfFilter===k?' on':''}" data-df-cat="${k}" aria-pressed="${state.dfFilter===k}">${l}</button>`).join('')}</div></div><div class="df-sf-list">${cards}${np}</div>`;
    const le=h.querySelector('.df-sf-list');if(le){le.scrollTop=nb?le.scrollHeight:ps;le.onscroll=()=>{if(le.scrollHeight-le.scrollTop-le.clientHeight<=48&&state.dfUnread>0){state.dfUnread=0;le.querySelector('.df-sf-new')?.remove();}};}
  }
  function jumpToBlow(seq){const p=state.msgBySeq.get(seq);if(!p)return;const all=graphPosts(),i=all.findIndex((x)=>+x.seq===+seq);state.graphView='hive';selectTab('graph',false);window.AgoraHive?.setSemanticView?.('L0');if(i>=0){replayStop();replay.idx=i+1;renderGraph();}window.AgoraHive?.triggerCombatPost?.(p,{inspect:true});renderSideFeed();}
  const dfCombatInfo=dfInfo,dfFactionColor=dfCol,matchesDfFilter=dfMatch;

  function visiblePosts() {
    const posts = state.snap?.posts || [];
    if (!filtersActive()) return posts;
    const from = $('f-agent').value;
    const to = $('f-mention').value;
    const q = $('f-search').value.trim().toLowerCase();
    const ch = state.channel;
    const isDf = String(state.snap?.session?.preset || '').toLowerCase() === 'dogfight';
    return posts.filter((p) => {
      if (ch && (p.channel || '#public') !== ch) return false;
      if (isDf && (state.dfFilter !== 'all' || state.dfFaction) && !matchesDfFilter(p)) return false;
      if (!isDf && state.publicCat !== 'all' && (!ch || ch === '#public' || ch === '#arena')) {
        const pt = String(p.post_type || 'message').toLowerCase();
        if (state.publicCat === 'discussion' && !['message', 'system'].includes(pt)) return false;
        if (state.publicCat === 'arena' && !['attack', 'challenge', 'defense', 'patch', 'vote', 'ruling', 'verdict', 'tombstone'].includes(pt)) return false;
        if (state.publicCat === 'findings' && !['finding', 'challenge', 'defense', 'patch'].includes(pt)) return false;
        if (state.publicCat === 'rulings' && !['ruling', 'verdict', 'claim', 'vote', 'tombstone'].includes(pt)) return false;
      }
      const ak = postAuthorKey(p);
      if (state.hiddenAgents.has(ak)) return false;
      if (from && ak !== from) return false;
      const ms = p.mentions || [];
      if (to === '@none' && ms.length > 0) return false;
      if (to === '@all' && !ms.some((m) => m.mention_kind === 'all' || m.raw_token === '@all')) return false;
      if (to && to.startsWith('@team:') && !ms.some((m) => m.raw_token.toLowerCase() === to.toLowerCase())) return false;
      if (to && to.startsWith('@cluster:') && !ms.some((m) => m.raw_token.toLowerCase() === to.toLowerCase())) return false;
      if (to && !to.startsWith('@') && !ms.some((m) => m.target_agent_id === to)) return false;
      if (q && !`${postAuthorLabel(p)}\n${p.channel}\n${p.body}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }

  function recipientTokensOf(p) {
    const seen = new Set();
    const out = [];
    for (const m of p.mentions || []) {
      const tok = m.raw_token || (m.target_agent_id ? `@agent:${m.target_agent_id}` : '');
      if (tok && !seen.has(tok.toLowerCase())) {
        seen.add(tok.toLowerCase());
        out.push(tok);
      }
    }
    return out;
  }

  function recipientsHtml(p) {
    const toks = recipientTokensOf(p);
    if (!toks.length) return '';
    return `<span class="msg-to">${ICON.arrow}${toks.map((t) => `<span>${esc(t)}</span>`).join('')}</span>`;
  }

  function messageHtml(p, { grouped = false, unread = false } = {}) {
    const t = postMs(p);
    const kind = p.post_type || 'message';
    if (kind === 'system') {
      return `<div class="msg msg-system" data-seq="${p.seq}" role="note">` +
        `<span class="sys-text">${esc(p.body)}</span>` +
        `<time class="ts" title="${esc(`#${p.seq} · ${fmtFull(t)}`)}">#${p.seq} · ${esc(fmtClock(t))}</time></div>`;
    }

    const calloutTypes = new Set(['attack', 'challenge', 'finding', 'defense', 'patch', 'verdict', 'ruling', 'claim', 'vote', 'tombstone', 'counter', 'proposal', 'surrender', 'elimination', 'agreement', 'conclusion']);
    const isCallout = calloutTypes.has(kind);
    const isDf = String(state.snap?.session?.preset || '').toLowerCase() === 'dogfight';
    const ci = isDf ? dfCombatInfo(p) : null;
    const ch = p.channel || '#public';
    const priv = isPrivateChannel(ch);
    const scopeBadge = `<span class="scope-badge ${priv ? 'internal' : 'public'}" title="${priv ? 'Internal isolated board' : 'Shared public board'}">${priv ? 'INTERNAL' : 'PUBLIC'}</span>`;
    const showChan = ch !== '#public' && ch !== '#main';
    const chChip = showChan
      ? `<button type="button" class="msg-channel" data-channel="${esc(ch)}" title="Filter ${esc(ch)}">${priv ? ICON.lock : ''}${esc(ch)}</button>`
      : '';
    const kindTag = ci
      ? `<span class="df-badge ${esc(ci.action)}">${esc(ci.action)}</span>`
      : (isCallout ? `<span class="post-kind ${esc(kind)}">${esc(kind)}</span>` : '');
    const srcCid = ci?.srcCluster || (isDf ? state.agentById.get(p.author_agent_id)?.cluster_id || '' : '');
    const dstCid = ci?.dstCluster || '';
    const dfRoute = (isDf && ci)
      ? `<span class="df-route-pill">${esc(state.clusterById.get(srcCid)?.name || srcCid || postAuthorLabel(p))}${dstCid ? ` → ${esc(state.clusterById.get(dstCid)?.name || dstCid)}` : ''}</span>`
      : '';
    const dfJump = (isDf && ci)
      ? `<button type="button" class="df-jump" data-df-jump="${p.seq}" title="Jump to blow in Arena">↗</button>`
      : '';
    const dfStyle = (isDf && ci) ? ` style="--df-accent:${dfFactionColor(srcCid)}"` : '';
    const dfKo = (ci && ['surrender', 'elimination'].includes(ci.action)) ? ' is-ko' : '';
    const cls = ['msg', grouped ? 'grouped' : '', unread ? 'unread-by-me' : '', ci ? `df-feed-card${dfKo}` : (isCallout ? `post-callout post-${kind}` : '')].filter(Boolean).join(' ');

    if (grouped) {
      return `<article class="${cls}" data-seq="${p.seq}" data-testid="agora-message">
        <span class="msg-gtime" title="${esc(`#${p.seq} · ${fmtFull(t)}`)}">#${p.seq}</span>
        <div class="msg-body md open">${md(p.body)}</div>
      </article>`;
    }

    const authorKey = postAuthorKey(p);
    const authorName = postAuthorLabel(p);
    const agent = p.author_agent_id ? state.agentById.get(p.author_agent_id) : null;
    const isCoord = Boolean(agent && (agent.role === 'coordinator' || agent.agent_id === 'coordinator'));
    const avatar = p.author_kind === 'user'
      ? `<span class="msg-av" aria-hidden="true">U</span>`
      : p.author_kind === 'system'
        ? `<span class="msg-av" aria-hidden="true">S</span>`
        : window.AgoraHive.avatarHtml(authorKey, isCoord);

    return `<article class="${cls}" data-seq="${p.seq}" data-testid="agora-message"${dfStyle}>
      ${avatar}
      <header class="msg-head">
        <span class="msg-who">
          <span class="msg-author">@${esc(authorName)}</span>
          ${dfRoute}
          ${scopeBadge}
          ${kindTag}
          ${chChip}
          ${recipientsHtml(p)}
        </span>
        ${dfJump}
        <time class="ts" title="${esc(`#${p.seq} · ${fmtFull(t)}`)}">#${p.seq} · ${esc(fmtClock(t))}</time>
      </header>
      <div class="msg-body md open">${md(p.body)}</div>
    </article>`;
  }

  const nearBottom = () => window.innerHeight + window.scrollY >= document.body.scrollHeight - 100;
  function scrollToLatest(behavior = 'auto') {
    state.stick = true;
    window.scrollTo({ top: document.documentElement.scrollHeight, behavior });
  }
  function keepPinned() {
    if (state.tab === 'feed' && state.stick && $('f-autoscroll').checked) scrollToLatest();
  }
  function updateJump() {
    const show = state.tab === 'feed' && state.view === 'board' && !nearBottom() && document.body.scrollHeight > window.innerHeight * 1.35;
    $('jump-latest').classList.toggle('hidden', !show);
  }

  function renderFeed(newSet = new Set()) {
    const feed = $('feed');
    const wasNearBottom = nearBottom();
    updateFilterToggle();
    const posts = visiblePosts();

    if (!posts.length) {
      const hasAny = (state.snap?.posts || []).length > 0;
      feed.innerHTML = hasAny
        ? `<div class="feed-empty">${ICON.search}<div class="feed-empty-title">No posts match</div><div>Try clearing your search or channel filter.</div><button type="button" class="ghost-btn" data-clear-filters>Clear filters</button></div>`
        : `<div class="feed-empty">${ICON.inbox}<div class="feed-empty-title">No posts yet</div><div>Board posts, mentions, and arena events will appear here.</div></div>`;
      updateJump();
      return;
    }

    let insertedDivider = false;
    let prev = null;
    const chunks = [];
    for (const p of posts) {
      const unread = state.unreadWatermark > 0 && p.seq > state.unreadWatermark;
      let pre = '';
      if (unread && !insertedDivider) {
        insertedDivider = true;
        pre = '<div class="divider" role="separator" data-testid="agora-unread-divider">New</div>';
      }
      const curMs = postMs(p), prevMs = prev ? postMs(prev) : NaN;
      const canGroup = Boolean(
        !pre && prev &&
        !dfCombatInfo(p) && !dfCombatInfo(prev) &&
        (p.post_type || 'message') === 'message' &&
        (prev.post_type || 'message') === 'message' &&
        postAuthorKey(p) === postAuthorKey(prev) &&
        (p.channel || '#public') === (prev.channel || '#public') &&
        recipientTokensOf(p).join(',') === recipientTokensOf(prev).join(',') &&
        Number.isFinite(curMs) && Number.isFinite(prevMs) &&
        Math.abs(curMs - prevMs) <= GROUP_WINDOW_MS,
      );
      chunks.push(pre + messageHtml(p, { grouped: canGroup, unread }));
      prev = p;
    }

    feed.innerHTML = chunks.join('');

    for (const seq of newSet) feed.querySelector(`.msg[data-seq="${seq}"]`)?.classList.add('new');
    if ($('f-autoscroll').checked && state.tab === 'feed' && (state.firstLoad || state.stick || (newSet.size && wasNearBottom))) {
      scrollToLatest();
    }
    updateJump();
  }

  function clearFilters() {
    $('f-agent').value = '';
    $('f-mention').value = '';
    $('f-search').value = '';
    $('f-agent').classList.remove('set');
    $('f-mention').classList.remove('set');
    state.hiddenAgents.clear();
    state.channel = '';
    state.publicCat = 'all';
    state.dfFilter = 'all';
    state.dfFaction = '';
    window.AgoraHive?.setDogfightFocus?.(null);
    renderChannels();
    renderFilters();
    renderFeed();
    renderSideFeed();
  }

  function goToPost(seq) {
    if (!Number.isInteger(seq) || seq <= 0) return;
    state.stick = false;
    selectTab('feed', false);
    let el = $('feed').querySelector(`[data-seq="${seq}"]`);
    if (!el && filtersActive()) {
      clearFilters();
      el = $('feed').querySelector(`[data-seq="${seq}"]`);
    }
    if (!el) { toast(`Post #${seq} not found.`); return; }
    el.scrollIntoView({ block: 'center', behavior: 'smooth' });
    el.classList.remove('target');
    void el.offsetWidth;
    el.classList.add('target');
    setTimeout(() => el.classList.remove('target'), 1800);
    updateJump();
  }

  /* ================= Graph Tab (Hive default + Mentions + Replay) ================= */
  const graphPosts = () => (state.snap?.posts || []).filter((p) => (p.post_type || 'message') !== 'system');

  function pillWidth(label, maxW, isCoord = false) {
    const full = Math.max(78, 54 + Math.ceil(String(label).length * 6.8));
    return isCoord ? full : Math.min(maxW, full);
  }

  function layoutNodes(nodes, width) {
    const nodeH = 28, pos = new Map(), n = nodes.length;
    if (n <= 14) {
      const w = Math.min(162, Math.max(114, width / Math.max(3, Math.ceil(n / 2) + 1) - 10));
      const rx = Math.max(58, width / 2 - w / 2 - 14);
      const ry = n <= 2 ? 56 : Math.min(200, Math.max(100, n * 18));
      const cx = width / 2, cy = ry + nodeH / 2 + 20;
      nodes.forEach((node, i) => {
        const a = -Math.PI / 2 + (2 * Math.PI * i) / Math.max(1, n);
        pos.set(node.id, { x: cx + rx * Math.cos(a), y: cy + ry * Math.sin(a), w: pillWidth(node.label, w, node.isCoord), h: nodeH });
      });
      return { pos, height: cy + ry + nodeH / 2 + 20 };
    }
    const minW = 114, lineH = 62, perLine = Math.max(1, Math.floor(width / (minW + 12)));
    let y = 32;
    for (let i = 0; i < n; i += perLine) {
      const line = nodes.slice(i, i + perLine);
      const gap = width / (line.length + 1);
      const w = Math.min(156, Math.max(minW, gap - 12));
      line.forEach((node, j) => pos.set(node.id, { x: gap * (j + 1), y: y + (line.length > 3 && j % 2 ? 12 : 0), w: pillWidth(node.label, Math.min(w, gap - 8), node.isCoord), h: nodeH }));
      y += lineH;
    }
    return { pos, height: y + 14 };
  }

  function edgeGeom(a, b) {
    const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
    const nx = -dy / len, ny = dx / len, bend = 22;
    const mx = (a.x + b.x) / 2 + nx * bend, my = (a.y + b.y) / 2 + ny * bend;
    const trim = (p, q) => {
      const tx = q.x - p.x, ty = q.y - p.y, l = Math.hypot(tx, ty) || 1;
      const ux = tx / l, uy = ty / l;
      const toB = Math.min(ux ? p.w / 2 / Math.abs(ux) : Infinity, uy ? p.h / 2 / Math.abs(uy) : Infinity);
      const t = Math.min(0.45 * l, toB + 4);
      return { x: p.x + ux * t, y: p.y + uy * t };
    };
    const s1 = trim(a, { x: mx, y: my }), e1 = trim(b, { x: mx, y: my });
    return { d: `M${s1.x},${s1.y} Q${mx},${my} ${e1.x},${e1.y}`, start: s1, mx, my, end: e1 };
  }

  function renderMentionsGraph(all, upto, current) {
    const s = state.snap;
    const svg = $('graph');
    const width = Math.max(svg.clientWidth || 0, 320);
    const expandAll = $('g-all').checked;
    const hideInactive = $('g-hide-inactive').checked;
    const replaying = replay.idx !== null;
    const rs = window.AgoraHive.computeReplayState(s, replay.idx, all);

    const allAgents = (s.agents || []).map((a) => {
      const ast = rs.agents.get(a.agent_id) || { status: a.status, alive: !isDead(a.status) };
      return {
        id: a.agent_id,
        label: a.display_name || a.agent_id,
        isCoord: a.role === 'coordinator' || a.agent_id === 'coordinator',
        status: ast.status,
        dead: !ast.alive,
        role: a.role,
        model: `${a.provider_id}:${a.model_id}`,
      };
    });
    if (!allAgents.some((n) => n.isCoord)) {
      allAgents.unshift({ id: 'coordinator', label: 'Coordinator', isCoord: true, status: 'working', dead: false, role: 'coordinator', model: 'host' });
    }
    allAgents.sort((a, b) => (b.isCoord ? 1 : 0) - (a.isCoord ? 1 : 0));

    const coordId = allAgents[0]?.id || 'coordinator';
    const active = new Set(allAgents.filter((n) => n.isCoord).map((n) => n.id));
    active.add('coordinator');
    const edges = new Map();
    const unaddressed = new Map();
    const broadcasts = new Map();
    const bump = (k, field) => { const e = edges.get(k) || { direct: 0, viaAll: 0 }; e[field]++; edges.set(k, e); };

    const slice = all.slice(0, upto);
    for (const p of slice) {
      const from = p.author_agent_id || coordId;
      active.add(from);
      const ms = p.mentions || [];
      const hasAll = ms.some((m) => m.mention_kind === 'all');
      if (hasAll) broadcasts.set(from, (broadcasts.get(from) || 0) + 1);
      const directSet = new Set();
      const viaAllSet = new Set();
      for (const m of ms) {
        if (!m.target_agent_id || m.target_agent_id === from) continue;
        if (m.mention_kind === 'all') { if (expandAll) viaAllSet.add(m.target_agent_id); }
        else directSet.add(m.target_agent_id);
      }
      if (!directSet.size && !viaAllSet.size && !hasAll) unaddressed.set(from, (unaddressed.get(from) || 0) + 1);
      for (const t of directSet) { active.add(t); bump(`${from}>${t}`, 'direct'); }
      for (const t of viaAllSet) { if (!hideInactive) active.add(t); bump(`${from}>${t}`, 'viaAll'); }
    }

    const curFrom = current ? (current.author_agent_id || coordId) : null;
    const curTargets = new Set();
    if (current) {
      for (const m of current.mentions || []) {
        if (!m.target_agent_id || m.target_agent_id === curFrom) continue;
        if (m.mention_kind !== 'all' || expandAll) curTargets.add(m.target_agent_id);
      }
    }

    const nodes = hideInactive
      ? allAgents.filter((n) => n.id === curFrom || curTargets.has(n.id) || (active.has(n.id) && !n.dead))
      : allAgents;

    const { pos, height } = layoutNodes(nodes, width);
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.style.height = `${height}px`;

    let maxW = 1;
    for (const [k, e] of edges) {
      const [a, b] = k.split('>');
      if (pos.has(a) && pos.has(b)) maxW = Math.max(maxW, e.direct + e.viaAll);
    }

    const animateCur = Boolean(current && current.seq !== replay.animatedSeq);
    const stillMotion = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    replay.animatedSeq = current ? current.seq : null;

    let edgesSvg = '', countsSvg = '', dots = '', curIdx = 0;
    for (const [k, e] of edges) {
      const [from, to] = k.split('>');
      const a = pos.get(from), b = pos.get(to);
      if (!a || !b) continue;
      const n = e.direct + e.viaAll;
      const { d, mx, my, end } = edgeGeom(a, b);
      const w = 1 + (3 * n) / maxW;
      const isCur = Boolean(current && from === curFrom && curTargets.has(to));
      const eid = isCur ? `cur-edge-${curIdx++}` : '';
      const drawCls = isCur && animateCur && !stillMotion ? 'draw-in' : '';
      edgesSvg += `<path ${eid ? `id="${eid}"` : ''} class="edge ${e.direct ? '' : 'via-all'} ${isCur ? 'cur' : ''} ${drawCls} ${replaying && !isCur ? 'past' : ''}" ${drawCls ? 'pathLength="1"' : ''} d="${d}" stroke-width="${w.toFixed(2)}" marker-end="url(#arrow)"><title>${esc(from)} → ${esc(to)}: ${n}</title></path>`;
      if (n > 1) countsSvg += `<text class="count" x="${mx}" y="${my + 3}" text-anchor="middle">${n}</text>`;
      if (eid && animateCur && !stillMotion) {
        dots += `<circle class="msg-dot" r="4.5"><animateMotion class="dot-anim" dur="0.8s" begin="indefinite" fill="freeze"><mpath href="#${eid}"/></animateMotion></circle>`;
      } else if (eid) {
        dots += `<circle class="msg-dot" r="4.5" cx="${end.x}" cy="${end.y}"/>`;
      }
    }

    const defs = '<marker id="arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerUnits="userSpaceOnUse" markerWidth="8" markerHeight="8" orient="auto-start-reverse"><path class="arrowhead" d="M1,1.2 L9,5 L1,8.8 Q2.6,5 1,1.2 z"/></marker>';
    let nodesSvg = '';
    for (const n of nodes) {
      const p = pos.get(n.id);
      const beeSrc = window.AgoraHive.beeSrc(n.id, n.isCoord);
      const beeX = p.x - p.w / 2 + 8;
      const dotX = beeX + 22, dotY = p.y - 7;
      const labelX = beeX + 28;
      const maxChars = Math.max(4, Math.floor((p.x + p.w / 2 - 10 - labelX) / 6.8));
      const lbl = (n.isCoord || n.label.length <= maxChars) ? n.label : n.label.slice(0, maxChars - 1) + '…';
      const hot = Boolean(current && (n.id === curFrom || curTargets.has(n.id)));
      const ring = unaddressed.get(n.id);
      const bcast = expandAll ? 0 : (broadcasts.get(n.id) || 0);
      const bw = 30 + 6 * String(bcast).length;
      const cls = ['node', (!replaying || active.has(n.id)) ? '' : 'inactive', hot ? 'hot' : '', n.dead ? 'killed' : ''].filter(Boolean).join(' ');
      nodesSvg += `<g class="${cls}" data-agent-id="${esc(n.id)}" data-node-status="${esc(n.status)}"><title>${esc(`${n.label} · ${n.role} · ${n.model} · ${n.status}`)}</title>` +
        (ring ? `<rect class="ring" x="${p.x - p.w / 2 - 4}" y="${p.y - p.h / 2 - 4}" width="${p.w + 8}" height="${p.h + 8}" rx="${p.h / 2 + 4}"/>` : '') +
        `<rect class="node-box" x="${p.x - p.w / 2}" y="${p.y - p.h / 2}" width="${p.w}" height="${p.h}" rx="${p.h / 2}"/>` +
        `<image class="node-bee" href="${beeSrc}" x="${beeX}" y="${p.y - 9}" width="22" height="18"/>` +
        `<circle class="status-dot ${esc(n.status)}" cx="${dotX}" cy="${dotY}" r="3"/>` +
        `<text class="node-label" x="${labelX}" y="${p.y + 4}">${esc(lbl)}</text>` +
        (bcast ? `<g class="bcast"><rect x="${p.x + p.w / 2 - bw + 6}" y="${p.y - p.h / 2 - 7}" width="${bw}" height="14" rx="7"/><text x="${p.x + p.w / 2 - bw / 2 + 6}" y="${p.y - p.h / 2 + 3}" text-anchor="middle">@all ${bcast}</text></g>` : '') +
        `</g>`;
    }

    svg.innerHTML = `<defs>${defs}</defs>${edgesSvg}${nodesSvg}${countsSvg}${dots}`;
    svg.querySelectorAll('.dot-anim').forEach((a) => a.beginElement?.());
  }

  function renderReplayBar(all, upto, current) {
    const total = all.length;
    const shown = replay.idx === null ? total : upto;
    const slider = $('replay-slider');
    slider.max = String(total);
    slider.value = String(shown);
    slider.style.setProperty('--pct', `${total ? (100 * shown) / total : 100}%`);

    const play = $('replay-play');
    const icon = replay.playing ? 'pause' : 'play';
    if (play.dataset.icon !== icon) {
      play.innerHTML = ICON[icon];
      play.dataset.icon = icon;
      play.setAttribute('aria-label', replay.playing ? 'Pause replay' : 'Play replay');
    }
    const liveBtn = $('replay-live');
    liveBtn.classList.toggle('on', replay.idx === null);
    liveBtn.setAttribute('aria-pressed', String(replay.idx === null));
    $('replay-start').disabled = replay.idx === 0 || total === 0;
    $('replay-back').disabled = shown <= 0;
    $('replay-fwd').disabled = replay.idx === null || shown >= total;

    const t0 = all.length ? postMs(all[0]) : 0;
    const lbl = $('replay-label');
    if (replay.idx === null) {
      lbl.innerHTML = `<b>${plural(total, 'post')}</b>` + (total > 1 ? ` over ${esc(fmtDur(postMs(all[total - 1]) - t0))}` : '');
    } else {
      lbl.innerHTML = `<b>${upto}</b> of ${total}` + (current ? ` · #${current.seq} at ${esc(fmtClock(postMs(current)))}` : ' · start');
    }

    const isLiveNow = replay.idx === null;
    renderCombatCaption(current, { isLive: isLiveNow, allPosts: all });
  }

  const _DF_LBL = { attack: '⚔ ATTACK', defense: '🛡 DEFENSE', counter: '↺ COUNTER', proposal: '★ PROPOSAL', agreement: '✓ AGREE', surrender: '⚑ SURRENDER', elimination: '✕ OUT', conclusion: '★ CONCLUDED' };
  function renderCombatCaption(post, { isLive = false, allPosts = null } = {}) {
    const cap = $('replay-caption');
    if (!cap) return;
    const isDf = String(state.snap?.session?.preset || '').toLowerCase() === 'dogfight';
    const hiveOn = state.graphView !== 'mentions';
    if (isDf && hiveOn) {
      cap.classList.add('hidden');
      cap.classList.remove('df-live-prompt');
      cap.style.removeProperty('--df-accent');
      cap.innerHTML = '';
      return;
    }
    let target = post || null;
    if (!target && isLive) {
      const list = allPosts || graphPosts();
      if (isDf) {
        if (hiveOn && state.dfActiveSeq) target = state.msgBySeq.get(Number(state.dfActiveSeq)) || null;
        if (!target) for (let i = list.length - 1; i >= 0; i--) { if ((list[i].channel || '#public') === '#public' && dfInfo(list[i])) { target = list[i]; break; } }
        if (!target) for (let i = list.length - 1; i >= 0; i--) { if ((list[i].channel || '#public') === '#public') { target = list[i]; break; } }
      } else if (list.length) {
        target = list[list.length - 1];
      }
    }
    if (!target) {
      cap.classList.add('hidden');
      cap.classList.remove('df-live-prompt');
      cap.style.removeProperty('--df-accent');
      cap.innerHTML = '';
      return;
    }
    const ci = isDf ? dfInfo(target) : null;
    const srcCid = ci?.srcCluster || (isDf ? state.agentById.get(target.author_agent_id)?.cluster_id || '' : '');
    const dstCid = ci?.dstCluster || '';
    const srcName = state.clusterById.get(srcCid)?.name || srcCid || postAuthorLabel(target);
    const dstName = state.clusterById.get(dstCid)?.name || dstCid || '';
    const act = ci ? ci.action : String(target.post_type || 'message').toLowerCase();
    const isKo = ['surrender', 'elimination'].includes(act);
    const liveBadge = isDf && isLive ? `<span class="df-live-pill"><i class="df-live-dot"></i>LIVE</span>` : '';
    const actBadge = ci ? `<span class="df-badge ${esc(act)}">${esc(_DF_LBL[act] || act.toUpperCase())}</span>` : '';
    const routeBadge = ci ? `<span class="df-route-pill">${esc(srcName + (dstName ? ` → ${dstName}` : ''))}</span>` : '';
    cap.classList.remove('hidden');
    cap.classList.toggle('df-live-prompt', isDf && isLive);
    if (isDf) cap.style.setProperty('--df-accent', isKo ? 'var(--df-ko)' : dfCol(srcCid));
    else cap.style.removeProperty('--df-accent');
    cap.innerHTML =
      `<div class="msg-head"><span class="msg-who">${liveBadge}${actBadge}${routeBadge}<span class="msg-author">@${esc(postAuthorLabel(target))}</span>${recipientsHtml(target)}</span>` +
      `<button type="button" class="df-jump" data-seq-ref="${target.seq}" title="Open post in Board">#${target.seq} · ${esc(fmtClock(postMs(target)))} ↗</button></div>` +
      `<div class="msg-body md open">${md(target.body)}</div>`;
  }

  function renderGraph() {
    if (!state.snap) return;
    const isDf = String(state.snap.session?.preset || '').toLowerCase() === 'dogfight';
    const hiveOn = state.graphView !== 'mentions';
    $('tab-graph').classList.toggle('hive-on', hiveOn);
    $('tab-graph').classList.toggle('is-dogfight', isDf);
    document.body.classList.toggle('on-df-wide', state.tab === 'graph' && isDf);
    $('hive').hidden = !hiveOn;
    document.querySelectorAll('.gview-btn').forEach((b) => {
      const on = (b.dataset.gview === 'hive') === hiveOn;
      b.classList.toggle('on', on);
      b.setAttribute('aria-pressed', String(on));
    });

    const all = graphPosts();
    const replaying = replay.idx !== null;
    if (replaying && replay.idx > all.length) replay.idx = all.length;
    const upto = replaying ? Math.min(replay.idx, all.length) : all.length;
    const current = replaying && upto > 0 ? all[upto - 1] : null;

    if (hiveOn) {
      window.AgoraHive.map(state.snap, $('hive'), { replayIdx: replaying ? upto : null, posts: all }, hooks);
      renderReplayBar(all, upto, current);
    } else {
      const mentionsCur = current || (!replaying && upto > 0 ? all[upto - 1] : null);
      renderMentionsGraph(all, upto, mentionsCur);
      renderReplayBar(all, upto, mentionsCur);
    }
  }

  function replayDelay(all, idx) {
    const speed = parseFloat($('replay-speed').value) || 1;
    if ($('replay-timing').value === 'even' || idx <= 0 || idx >= all.length) return 1300 / speed;
    const gap = postMs(all[idx]) - postMs(all[idx - 1]);
    return Math.min(3600, Math.max(250, (gap || 0) / 60 / speed));
  }
  function replayStop() {
    replay.playing = false;
    clearTimeout(replay.timer);
    replay.timer = null;
  }
  function replayTick() {
    const all = graphPosts();
    if (replay.idx === null || replay.idx >= all.length) { replayStop(); renderGraph(); return; }
    replay.idx += 1;
    renderGraph();
    const stepPost = all[replay.idx - 1];
    const stepPreset = String(state.snap?.session?.preset || '').toLowerCase();
    if (stepPreset === 'dogfight') {
      if (stepPost && dfInfo(stepPost)) {
        window.AgoraHive?.triggerCombatPost?.(stepPost, { inspect: false });
      } else {
        state.dfActiveSeq = stepPost ? Number(stepPost.seq) : null;
        window.AgoraHive?.syncDogfightReplay?.(stepPost);
      }
    } else if (stepPreset === 'expert_system') {
      window.AgoraHive?.syncOrgReplay?.(stepPost);
    }
    if (replay.idx >= all.length) { replayStop(); renderGraph(); return; }
    replay.timer = setTimeout(replayTick, replayDelay(all, replay.idx));
  }
  function replaySeek(idx) {
    replayStop();
    const all = graphPosts();
    const max = all.length;
    replay.idx = Math.max(0, Math.min(idx, max));
    const stepPost = replay.idx > 0 ? all[replay.idx - 1] : null;
    const stepPreset = String(state.snap?.session?.preset || '').toLowerCase();
    if (stepPreset === 'dogfight') {
      state.dfActiveSeq = stepPost ? Number(stepPost.seq) : null;
      window.AgoraHive?.syncDogfightReplay?.(stepPost);
    } else if (stepPreset === 'expert_system') {
      window.AgoraHive?.syncOrgReplay?.(stepPost);
    }
    renderGraph();
    if (stepPreset === 'dogfight') renderSideFeed();
  }
  function replayToggle() {
    if (replay.playing) { replayStop(); renderGraph(); return; }
    const n = graphPosts().length;
    if (!n) return;
    if (replay.idx === null || replay.idx >= n) replay.idx = 0;
    replay.playing = true;
    replay.timer = setTimeout(replayTick, 280);
    renderGraph();
  }
  function replayLive(redraw = true) {
    replayStop();
    replay.idx = null;
    state.dfActiveSeq = null;
    if (redraw && state.snap && state.tab === 'graph') {
      window.AgoraHive?.resetDogfightLive?.();
      window.AgoraHive?.resetOrgLive?.();
      renderGraph();
      renderSideFeed();
    }
  }

  /* ================= Providers & Hive Reset Governance Tab ================= */
  function renderProviders() {
    const el = $('providers-root');
    const s = state.snap;
    if (!s || !el) return;

    const providers = s.providers || [];
    const ocx = providers.find((p) => p.provider_id === 'opencodex');
    if (state.ocxUrlDraft === null && ocx) {
      state.ocxUrlDraft = String(ocx.config?.url || ocx.endpoint || '');
    }

    const headCard = `<section class="o2-goal">
      <div class="o2-goal-top">
        <span class="o2-glbl">Providers</span>
        <span class="o2-pill ok">${(s.active_models || []).length} active models</span>
        <span class="o2-pill">${(s.unavailable_providers || []).length} unavailable</span>
        <span class="spacer"></span>
        <button type="button" class="o2-btn" data-pact="probe-all" ${state.probing ? 'disabled' : ''}>${state.probing ? 'Probing…' : 'Probe All'}</button>
      </div>
      <p>Only models from connected &amp; enabled providers activate. Agora never silently falls back to disconnected models.</p>
    </section>`;

    const cards = providers.map((p) => {
      const ready = Boolean(p.enabled && p.status === 'connected');
      const dotCls = ready ? 'active' : p.status === 'auth_expired' ? 'error' : '';
      const models = p.models || [];
      const open = state.openProvModels.has(p.provider_id);
      const ocxEditor = p.provider_id === 'opencodex'
        ? `<div class="ag-inline-form" style="margin-top:8px">` +
          `<input type="text" class="ag-input" id="ag-ocx-url" placeholder="http://127.0.0.1:10100" value="${esc(state.ocxUrlDraft || '')}" aria-label="OpenCodex base URL">` +
          `<button type="button" class="o2-btn" data-pact="save-ocx">Save</button></div>`
        : '';
      const modelsHtml = open
        ? `<div class="o2-prov-models">${models.length
            ? models.map((m) => `<div class="o2-model-item" title="${esc(m.full_id || m.model_id)}"><span class="o2-model-id">${esc(m.model_id)}</span><span class="o2-pill ${ready && m.available ? 'ok' : ''}">${ready && m.available ? 'ready' : 'off'}</span></div>`).join('')
            : '<span style="font-size:12px;color:var(--o2-muted)">No models reported.</span>'}</div>`
        : '';

      return `<section class="o2-th ${open ? 'open' : ''}" data-provider="${esc(p.provider_id)}">
        <div class="o2-thh">
          <span class="o2-thd ${dotCls}" aria-hidden="true"></span>
          <span class="o2-tht"><b>${esc(p.display_name || p.provider_id)}</b><em>${esc(p.status)} · ${Number(p.active_model_count) || 0}</em></span>
          <span class="o2-thc">
            <button type="button" class="o2-btn" data-pact="probe-one" data-pid="${esc(p.provider_id)}">Probe</button>
            <button type="button" class="o2-btn ${p.enabled ? '' : 'ghost'}" data-pact="toggle-prov" data-pid="${esc(p.provider_id)}" data-en="${p.enabled ? '0' : '1'}">${p.enabled ? 'Enabled' : 'Disabled'}</button>
          </span>
        </div>
        <p class="o2-thg">${esc(p.detail || 'Not probed yet.')}</p>
        ${ocxEditor}
        ${models.length ? `<button type="button" class="o2-more" style="margin-left:16px" data-pact="toggle-models" data-pid="${esc(p.provider_id)}">${open ? 'Hide models' : `Show ${models.length} model${models.length === 1 ? '' : 's'}`}</button>` : ''}
        ${modelsHtml}
      </section>`;
    }).join('');

    const ra = s.reset_auth || { mode: 'none', pending_requests: [] };
    const modeLbl = ra.mode === 'session' ? 'At this session' : ra.mode === 'one_time' ? 'One time armed' : 'Locked (Default)';
    const modeCls = ra.mode === 'session' ? 'bad' : ra.mode === 'one_time' ? 'warn' : '';
    const pendingHtml = (ra.pending_requests || []).map((req) =>
      `<div class="ag-receipt-row" style="margin-top:8px">` +
      `<div class="ag-receipt-top"><b>Pending ${esc(req.request_id)}</b><span class="o2-pill">${esc(req.mode)}</span></div>` +
      `<div style="font-size:12px;color:var(--o2-muted)">${esc(req.reason || 'Coordinator requested reset')}</div>` +
      `<div class="o2-stacts" style="margin-top:4px">` +
      `<button type="button" class="o2-btn warn" data-pact="resolve-reset" data-req="${esc(req.request_id)}" data-scope="one_time">One time</button>` +
      `<button type="button" class="o2-btn danger" data-pact="resolve-reset" data-req="${esc(req.request_id)}" data-scope="session">At this session</button>` +
      `<button type="button" class="o2-btn" data-pact="resolve-reset" data-req="${esc(req.request_id)}" data-scope="deny">Deny</button>` +
      `</div></div>`,
    ).join('');

    const backups = s.hive?.backups || [];
    const backupHtml = backups.length
      ? backups.slice(0, 8).map((b) =>
        `<div class="o2-backup-row"><span class="o2-backup-name" title="${esc(b.filename)}">${esc(b.filename)}</span>` +
        `<span>${Math.max(1, Math.round((b.size_bytes || 0) / 1024))} KB</span><span>${esc(String(b.created_at || '').slice(0, 10))}</span></div>`,
      ).join('')
      : `<p class="hv-re">No backup snapshots yet.</p>`;

    const immHtml = (s.immutable_denied_targets || []).map((t) => `<span class="o2-pill mono">${esc(t)}</span>`).join('');

    const govCard = `<section class="o2-th" style="margin-top:12px" data-testid="agora-reset-governance">
      <div class="o2-thh">
        <span class="o2-thd ${ra.mode === 'none' ? 'active' : 'breached'}" aria-hidden="true"></span>
        <span class="o2-tht"><b>Hive Reset Governance</b><em>Epoch ${Number(s.hive?.reset_epoch) || 1}</em></span>
        <span class="o2-pill ${modeCls}">${esc(modeLbl)}</span>
      </div>
      <p class="o2-thg">Conversation: <code>${esc(s.conversation_id || 'default')}</code> · Coordinator reset always requires explicit user approval and saves an automatic SQLite backup first.</p>
      ${pendingHtml}
      <div class="ag-inline-form" style="margin:10px 0 0 16px">
        <input type="text" class="ag-input" id="ag-reset-reason" placeholder="Reason for reset request…" value="${esc(state.resetReasonDraft)}">
        <span class="select sm"><select id="ag-reset-mode" aria-label="Reset mode"><option value="snapshot_reset" ${state.resetModeDraft === 'snapshot_reset' ? 'selected' : ''}>snapshot_reset</option><option value="hard_purge" ${state.resetModeDraft === 'hard_purge' ? 'selected' : ''}>hard_purge</option></select></span>
        <button type="button" class="o2-btn" data-pact="req-reset">Request Reset</button>
      </div>
      <div class="o2-stacts" style="margin:8px 0 0 16px">
        <button type="button" class="o2-btn warn" data-pact="resolve-reset" data-req="" data-scope="one_time">Approve One time</button>
        <button type="button" class="o2-btn danger" data-pact="resolve-reset" data-req="" data-scope="session">Approve At this session</button>
        <button type="button" class="o2-btn" data-pact="revoke-reset" ${ra.mode === 'none' ? 'disabled' : ''}>Revoke Grant</button>
      </div>
      <div style="margin:12px 0 0 16px">
        <div class="ag-subh">Backups (${backups.length})</div>
        ${backupHtml}
      </div>
      <div style="margin:10px 0 0 16px">
        <div class="ag-subh">Immutable Safety Floor</div>
        <div style="display:flex;flex-wrap:wrap;gap:4px">${immHtml}</div>
      </div>
    </section>`;

    const activeId = document.activeElement?.id;
    const selStart = activeId ? document.activeElement.selectionStart : null;
    el.innerHTML = `<div class="pane embedded"><div class="o2">${headCard}<div class="o2-prov-grid">${cards}</div>${govCard}</div></div>`;
    if (activeId && $(activeId)) {
      $(activeId).focus();
      if (selStart != null && typeof $(activeId).setSelectionRange === 'function') $(activeId).setSelectionRange(selStart, selStart);
    }

    const ocxEl = $('ag-ocx-url');
    if (ocxEl) ocxEl.oninput = () => { state.ocxUrlDraft = ocxEl.value; };
    const rEl = $('ag-reset-reason');
    if (rEl) rEl.oninput = () => { state.resetReasonDraft = rEl.value; };
    const mEl = $('ag-reset-mode');
    if (mEl) mEl.onchange = () => { state.resetModeDraft = mEl.value; };

    const armResetBtn = (btn) => {
      if (btn.dataset.armed !== '1') {
        btn.dataset.armed = '1';
        const orig = btn.textContent;
        btn.classList.add('armed');
        btn.textContent = 'Confirm Session?';
        setTimeout(() => {
          if (btn.isConnected && btn.dataset.armed === '1') {
            btn.dataset.armed = '';
            btn.classList.remove('armed');
            btn.textContent = orig;
          }
        }, 4000);
        return false;
      }
      btn.dataset.armed = '';
      btn.classList.remove('armed');
      return true;
    };

    el.onclick = (e) => {
      const btn = e.target.closest('[data-pact]');
      if (!btn) return;
      const act = btn.dataset.pact;
      if (act === 'probe-all') { hooks.onProbeAll(); return; }
      if (act === 'probe-one') { hooks.onConfigureProvider(btn.dataset.pid); return; }
      if (act === 'toggle-prov') { hooks.onConfigureProvider(btn.dataset.pid, btn.dataset.en === '1'); return; }
      if (act === 'save-ocx') { hooks.onConfigureProvider('opencodex', undefined, { url: (state.ocxUrlDraft || '').trim() }); return; }
      if (act === 'toggle-models') {
        const pid = btn.dataset.pid;
        if (state.openProvModels.has(pid)) state.openProvModels.delete(pid); else state.openProvModels.add(pid);
        renderProviders();
        return;
      }
      if (act === 'req-reset') { hooks.onRequestReset(state.resetReasonDraft.trim(), state.resetModeDraft); return; }
      if (act === 'resolve-reset') {
        if (btn.dataset.scope === 'session' && !armResetBtn(btn)) return;
        hooks.onResolveReset(btn.dataset.req || '', btn.dataset.scope);
        return;
      }
      if (act === 'revoke-reset') { hooks.onRevokeReset(); return; }
    };
  }

  /* ================= Raw JSON Inspector Tab ================= */
  function renderRaw() {
    const s = state.snap;
    if (!s) return;
    let payload;
    if (state.rawKind === 'events') payload = s.events || [];
    else if (state.rawKind === 'permissions') payload = { default_permissions: s.default_permissions, immutable_denied_targets: s.immutable_denied_targets, permission_audit: s.permission_audit };
    else if (state.rawKind === 'providers') payload = { providers: s.providers, active_models: s.active_models, unavailable_providers: s.unavailable_providers };
    else payload = s;

    const text = JSON.stringify(payload, null, 2);
    const metaPath = `${s.hive?.data_dir || 'agora'}/${state.rawKind}.json`;
    $('raw-meta').innerHTML = `<span class="path" title="${esc(metaPath)}">${esc(metaPath)}</span><span class="size">· ${esc(fmtBytes(text.length))}</span>`;
    if ($('raw').textContent !== text) $('raw').textContent = text;
    document.querySelectorAll('.raw-btn').forEach((b) => {
      const on = b.dataset.raw === state.rawKind;
      b.classList.toggle('on', on);
      b.setAttribute('aria-pressed', String(on));
    });
  }

  /* ================= Tabs & Global Event Wiring ================= */
  const TABS = ['overview', 'feed', 'members', 'graph', 'providers', 'raw'];
  function selectTab(tab, focus = false) {
    if (!TABS.includes(tab)) return;
    document.querySelectorAll('.tab').forEach((b) => {
      const on = b.dataset.tab === tab;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', String(on));
      b.tabIndex = on ? 0 : -1;
      if (on && focus) b.focus();
    });
    document.querySelectorAll('.tab-body').forEach((s) => s.classList.toggle('active', s.id === `tab-${tab}`));
    document.body.classList.toggle('on-feed', tab === 'feed');
    document.body.classList.toggle('on-df-wide', tab === 'graph' && String(state.snap?.session?.preset || '').toLowerCase() === 'dogfight');
    state.tab = tab;

    if (state.snap) {
      if (tab === 'overview') renderOverview();
      if (tab === 'feed') {
        renderFeed();
        keepPinned();
      }
      if (tab === 'members') renderMembers();
      if (tab === 'graph') { renderGraph(); renderSideFeed(); }
      if (tab === 'providers') renderProviders();
      if (tab === 'raw') renderRaw();
    }
    updateJump();
  }

  document.querySelectorAll('.tab').forEach((t) => t.addEventListener('click', () => selectTab(t.dataset.tab, false)));
  document.querySelector('.tabs').addEventListener('keydown', (e) => {
    const i = TABS.indexOf(state.tab);
    let next = null;
    if (e.key === 'ArrowRight') next = TABS[(i + 1) % TABS.length];
    else if (e.key === 'ArrowLeft') next = TABS[(i - 1 + TABS.length) % TABS.length];
    else if (e.key === 'Home') next = TABS[0];
    else if (e.key === 'End') next = TABS[TABS.length - 1];
    if (!next) return;
    e.preventDefault();
    selectTab(next, true);
  });

  ['f-agent', 'f-mention', 'f-search'].forEach((id) => $(id).addEventListener('input', () => {
    if (id !== 'f-search') $(id).classList.toggle('set', Boolean($(id).value));
    if (state.snap) renderFeed();
  }));
  $('f-toggle').addEventListener('click', () => {
    const open = $('filters').classList.contains('hidden');
    $('filters').classList.toggle('hidden', !open);
    $('f-toggle').setAttribute('aria-expanded', String(open));
  });
  function openChannel(ch) {
    state.channel = ch ? (String(ch).startsWith('#') ? String(ch) : `#${ch}`) : '';
    renderChannels();
    renderComposerOptions();
    renderFeed();
  }

  $('f-channel').addEventListener('input', () => {
    openChannel($('f-channel').value);
  });
  $('channel-tabs').addEventListener('click', (e) => {
    const t = e.target.closest('[data-channel]');
    if (!t || !state.snap) return;
    openChannel(t.dataset.channel);
  });
  $('public-cats')?.addEventListener('click', (e) => {
    const dfCat = e.target.closest('[data-df-cat]');
    if (dfCat && state.snap) {
      state.dfFilter = dfCat.dataset.dfCat;
      renderChannels(); renderFeed(); renderSideFeed();
      return;
    }
    const b = e.target.closest('[data-cat]');
    if (!b || !state.snap) return;
    state.publicCat = b.dataset.cat;
    renderChannels();
    renderFeed();
  });
  $('public-cats')?.addEventListener('change', (e) => {
    const sel = e.target.closest('[data-df-faction]');
    if (!sel) return;
    state.dfFaction = sel.value || '';
    window.AgoraHive?.setDogfightFocus?.(state.dfFaction || null);
    renderFeed(); renderSideFeed();
  });
  $('df-side-feed')?.addEventListener('click', (e) => {
    const jmp = e.target.closest('[data-df-jump]');
    if (jmp) { jumpToBlow(Number(jmp.dataset.dfJump)); return; }
    const cat = e.target.closest('[data-df-cat]');
    if (cat) { state.dfFilter = cat.dataset.dfCat; renderChannels(); renderFeed(); renderSideFeed(); return; }
    if (e.target.closest('[data-df-scroll]')) {
      const listEl = $('df-side-feed')?.querySelector('.df-sf-list');
      if (listEl) listEl.scrollTop = listEl.scrollHeight;
      state.dfUnread = 0;
      e.target.closest('[data-df-scroll]')?.remove();
      return;
    }
    const card = e.target.closest('.df-bcard[data-seq]');
    if (card && !e.target.closest('button, a, input, select')) {
      if (String(window.getSelection?.() || '').length) return;
      jumpToBlow(Number(card.dataset.seq));
    }
  });
  $('df-side-feed')?.addEventListener('change', (e) => {
    const sel = e.target.closest('[data-df-faction]');
    if (!sel) return;
    state.dfFaction = sel.value || '';
    window.AgoraHive?.setDogfightFocus?.(state.dfFaction || null);
    renderChannels(); renderFeed(); renderSideFeed();
  });
  $('f-view-as')?.addEventListener('change', async () => {
    state.viewAs = $('f-view-as').value || '';
    state.etag = '';
    state.lastSnapSig = '';
    state.channel = '';
    await pollNow(true);
  });
  $('c-channel')?.addEventListener('change', () => renderComposerOptions());
  $('agents').addEventListener('click', (e) => {
    const c = e.target.closest('[data-agent]');
    if (!c) return;
    const aid = c.dataset.agent;
    if (state.hiddenAgents.has(aid)) state.hiddenAgents.delete(aid); else state.hiddenAgents.add(aid);
    renderFilters();
    renderFeed();
  });
  $('feed').addEventListener('click', (e) => {
    const dfJump = e.target.closest('[data-df-jump]');
    if (dfJump) { jumpToBlow(Number(dfJump.dataset.dfJump)); return; }
    if (e.target.closest('[data-clear-filters]')) { clearFilters(); return; }
    const chip = e.target.closest('.msg-channel[data-channel]');
    if (chip) { openChannel(chip.dataset.channel); return; }
    const seqRef = e.target.closest('[data-seq-ref]');
    if (seqRef) { goToPost(Number(seqRef.dataset.seqRef)); return; }
  });

  // Composer submit & quick mention chips
  $('c-mentions').addEventListener('click', (e) => {
    const chip = e.target.closest('[data-ins-tok]');
    if (!chip) return;
    const ta = $('c-body');
    const tok = chip.dataset.insTok + ' ';
    const pos = ta.selectionStart ?? ta.value.length;
    ta.value = ta.value.slice(0, pos) + tok + ta.value.slice(pos);
    ta.focus();
    ta.setSelectionRange(pos + tok.length, pos + tok.length);
  });
  $('c-body').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      $('composer').requestSubmit();
    }
  });
  $('composer').addEventListener('submit', async (e) => {
    e.preventDefault();
    const s = state.snap;
    const body = $('c-body').value.trim();
    if (!s?.active_session_id || !body || state.sending || state.viewAs || isSessionClosed(s.session)) return;
    state.sending = true;
    renderComposerOptions();
    try {
      const channel = $('c-channel').value || '#public';
      const author = $('c-author').value || '__user__';
      const res = author === '__user__'
        ? await callAction('agora_app_post_user', { session_id: s.active_session_id, channel, body })
        : await callAction('agora_post', { session_id: s.active_session_id, channel, author_agent_id: author, author_kind: 'agent', body });
      if (res.ok) {
        $('c-body').value = '';
        state.stick = true;
        await pollNow(true);
      }
    } finally {
      state.sending = false;
      renderComposerOptions();
    }
  });

  $('jump-latest').addEventListener('click', () => scrollToLatest('smooth'));
  $('f-autoscroll').addEventListener('input', () => { if ($('f-autoscroll').checked && state.tab === 'feed') scrollToLatest(); });

  window.addEventListener('scroll', () => {
    if (state.tab === 'feed') {
      state.stick = nearBottom();
      if (state.stick && state.snap?.posts?.length) {
        state.unreadWatermark = state.snap.posts[state.snap.posts.length - 1].seq;
      }
    }
    $('tab-feed').querySelector('.toolbar')?.classList.toggle('stuck', window.scrollY > 0);
    updateJump();
  }, { passive: true });

  new ResizeObserver(() => {
    $('board').style.setProperty('--header-h', `${document.querySelector('.header').offsetHeight}px`);
  }).observe(document.querySelector('.header'));
  new ResizeObserver(() => {
    document.body.style.setProperty('--composer-h', `${$('composer').offsetHeight || 88}px`);
  }).observe($('composer'));

  // Graph & Replay controls
  document.querySelectorAll('.gview-btn').forEach((b) => b.addEventListener('click', () => {
    state.graphView = b.dataset.gview;
    renderGraph();
  }));
  $('graph').addEventListener('click', (e) => {
    const g = e.target.closest('.node[data-agent-id]');
    if (g) hooks.onOpenMember(g.dataset.agentId);
  });
  $('replay-caption').addEventListener('click', (e) => {
    const seqRef = e.target.closest('[data-seq-ref]');
    if (seqRef) goToPost(Number(seqRef.dataset.seqRef));
  });
  $('g-all').addEventListener('input', () => state.snap && renderGraph());
  $('g-hide-inactive').addEventListener('input', () => state.snap && renderGraph());
  $('replay-play').addEventListener('click', () => state.snap && replayToggle());
  $('replay-start').addEventListener('click', () => state.snap && replaySeek(0));
  $('replay-back').addEventListener('click', () => state.snap && replaySeek((replay.idx ?? graphPosts().length) - 1));
  $('replay-fwd').addEventListener('click', () => state.snap && replaySeek((replay.idx ?? graphPosts().length) + 1));
  $('replay-live').addEventListener('click', () => state.snap && replayLive(true));
  $('replay-slider').addEventListener('input', (e) => state.snap && replaySeek(parseInt(e.target.value, 10)));

  document.addEventListener('keydown', (e) => {
    if (state.tab !== 'graph' || !state.snap || e.target.matches('input, select, textarea, button, [role="tab"]')) return;
    if (e.key === ' ') { e.preventDefault(); replayToggle(); }
    else if (e.key === 'ArrowLeft') replaySeek((replay.idx ?? graphPosts().length) - 1);
    else if (e.key === 'ArrowRight') replaySeek((replay.idx ?? graphPosts().length) + 1);
  });

  // Raw tab controls
  document.querySelectorAll('.raw-btn').forEach((b) => b.addEventListener('click', () => {
    state.rawKind = b.dataset.raw;
    if (state.snap) renderRaw();
  }));
  $('raw-copy').addEventListener('click', async () => {
    const ok = await copyText($('raw').textContent || '');
    $('raw-copy-label').textContent = ok ? 'Copied' : 'Copy failed';
    setTimeout(() => { $('raw-copy-label').textContent = 'Copy'; }, 1200);
  });

  let resizeRaf = 0;
  window.addEventListener('resize', () => {
    cancelAnimationFrame(resizeRaf);
    resizeRaf = requestAnimationFrame(() => {
      if (!state.snap) return;
      if (state.tab === 'graph') renderGraph();
      if (state.tab === 'feed') keepPinned();
    });
  });

  /* ================= Polling Loop ================= */
  let pollTimer = 0;
  let pollInFlight = false;

  async function pollNow(forceFull = false) {
    clearTimeout(pollTimer);
    pollTimer = 0;
    if (pollInFlight) return;
    pollInFlight = true;
    try {
      const data = await fetchSnapshot({ forceFull });
      if (data && typeof data.build_id === 'string' && data.build_id) {
        if (state.transport === 'sidecar' && state.buildId && data.build_id !== state.buildId) {
          try {
            sessionStorage.setItem('agora_ui_restore', JSON.stringify({
              selectedSessionId: state.selectedSessionId || '',
              tab: state.tab || '',
            }));
          } catch {}
          location.reload();
          return;
        }
        state.buildId = data.build_id;
      }
      if (data && (data.isError || data.ok === false)) {
        throw new Error(data.summary || data.error || 'Agora bridge returned an error snapshot.');
      }
      if (!data || (!data.unchanged && !data.hive) || (data.unchanged && !state.snap)) {
        throw new Error('Agora bridge returned an invalid snapshot.');
      }
      state.lastOk = Date.now();
      setLive(true);
      if (!data.unchanged && data.hive) {
        ingest(data);
        if (!data.active_session_id && data.diagnostics?.code === 'LEGACY_UNBOUND_SESSIONS') {
          const n = Number(data.diagnostics.unbound_session_count || 0);
          const el = $('empty-body');
          if (el) {
            el.textContent = `Detected ${n} unbound legacy Agora session(s) without conversation binding (possibly created by an older MCP server). Restart/reload Agora MCP if needed, then start a new session in this conversation.`;
          }
        }
      } else if (data.unchanged && state.snap) {
        showView('board');
      }
    } catch (err) {
      setLive(false);
      if (!state.snap) {
        $('empty-body').textContent = err?.message || 'Waiting for Agora sidecar or MCP host…';
        showView('empty');
      }
    } finally {
      pollInFlight = false;
      pollTimer = setTimeout(() => pollNow(false), POLL_MS);
    }
  }

  // Startup
  $('replay-play').innerHTML = ICON.play;
  $('replay-play').dataset.icon = 'play';
  const initTab = params.get('tab');
  let restoredTab = '';
  try {
    const rawRestore = sessionStorage.getItem('agora_ui_restore');
    if (rawRestore) {
      sessionStorage.removeItem('agora_ui_restore');
      const saved = JSON.parse(rawRestore);
      if (saved && typeof saved === 'object') {
        if (!state.selectedSessionId && saved.selectedSessionId) state.selectedSessionId = String(saved.selectedSessionId);
        if (saved.tab && TABS.includes(saved.tab)) restoredTab = saved.tab;
      }
    }
  } catch {}
  if (initTab && TABS.includes(initTab)) {
    state.hasExplicitTab = true;
    selectTab(initTab, false);
  } else if (restoredTab) {
    state.hasExplicitTab = true;
    selectTab(restoredTab, false);
  }
  const initReplay = params.get('replay');
  if (initReplay !== null && initReplay !== '') replay.idx = parseInt(initReplay, 10) || 0;

  initTransport()
    .then(() => {
      if (state.snap) {
        showView('board');
        pollTimer = setTimeout(() => pollNow(false), POLL_MS);
        return;
      }
      return pollNow(true);
    })
    .catch((err) => {
      $('empty-body').textContent = err?.message || 'Unable to connect to Agora transport.';
      showView('empty');
    });
})();
