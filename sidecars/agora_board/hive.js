/**
 * Agora Hive view engine — Swarm-parity pixel bees, Overview, Members (+ Inspector),
 * and Honeycomb Hive Map with strict event-based replay state (zero future leakage).
 *
 * Every untrusted string goes through esc(). Zero external dependencies.
 */
(() => {
  const esc = (s) =>
    String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const BUILTIN_PERMS = [
    'workspace_read', 'workspace_write', 'shell_exec', 'network_access',
    'board_post', 'board_private_read', 'board_mention_team', 'board_mention_cluster',
    'board_mention_all', 'cluster_attack', 'spawn_subworker',
  ];

  const LAYER_LABELS = {
    L0: 'L0 Swarm Core',
    L1: 'L1 Team / Cluster Doctrine',
    L2: 'L2 Role',
    L3: 'L3 Brief',
  };

  const uiState = {
    filterAgent: null,
    progOpen: false,
    openClusters: new Set(),
    memberSearch: '',
    memberGroupBy: 'status', // 'status' | 'cluster'
    retiredOpen: false,
    selectedAgentId: null,
    inspectorTab: 'transcript', // 'transcript' | 'permissions' | 'prompt'
    promptExpandAll: false,
    transcriptFilter: 'all', // 'all' | 'posts' | 'runs' | 'errors'
    transcriptLimit: 10,
    customKey: '',
    customVal: 'true',
  };

  /* ================= Pixel Bees (exact Swarm 22x18 sprites) ================= */
  const HUE = { coordinator: 46 };
  const hash = (s) => [...String(s || '')].reduce((a, c) => ((a * 31) + c.charCodeAt(0)) >>> 0, 7);
  const hueOf = (n) => HUE[n] ?? [12, 150, 262, 330, 196, 228, 96, 28, 290, 175, 350, 60][hash(n) % 12];
  function hsl2hex(h, s, l) {
    h = ((h % 360) + 360) % 360; s /= 100; l /= 100;
    const k = (n) => (n + h / 30) % 12;
    const a = s * Math.min(l, 1 - l);
    const f = (n) => l - a * Math.max(-1, Math.min(k(n) - 3, Math.min(9 - k(n), 1)));
    return '#' + [f(0), f(8), f(4)].map((x) => Math.round(x * 255).toString(16).padStart(2, '0')).join('');
  }
  const shiftHue = (h, target, amt) => {
    const d = ((target - h + 540) % 360) - 180;
    return h + d * amt;
  };
  function ramp(n) {
    const h = hueOf(n);
    return {
      spec: hsl2hex(shiftHue(h, 55, 0.28), 96, 90),
      hi: hsl2hex(shiftHue(h, 55, 0.18), 90, 74),
      mid: hsl2hex(h, 78, 60),
      sh: hsl2hex(shiftHue(h, 265, 0.22), 58, 44),
      ol: hsl2hex(shiftHue(h, 265, 0.35), 42, 19),
      skh: hsl2hex(shiftHue(h, 265, 0.15), 20, 30),
      sk: hsl2hex(shiftHue(h, 265, 0.3), 24, 18),
      skd: hsl2hex(shiftHue(h, 265, 0.45), 32, 10),
    };
  }
  const tcol = (n) => hsl2hex(hueOf(n), 78, 60);
  const HEXD = encodeURIComponent(
    "<svg xmlns='http://www.w3.org/2000/svg' width='28' height='24.25' viewBox='0 0 28 24.25'>" +
    "<path d='M14 0l12.12 7v14l-12.12 7L1.88 21V7z' fill='none' stroke='rgba(255,255,255,0.08)' stroke-width='1.2'/></svg>",
  ).replace(/'/g, '%27');
  const tileTint = (n) => `color-mix(in srgb, ${tcol(n)} 22%, var(--sw-card, #fff))`;
  const hexBG = (n, queen) =>
    (queen || n === 'coordinator') ? `background:#1C1B22 url('data:image/svg+xml,${HEXD}')` : `background:${tileTint(n)}`;

  function drawBee(cv, name, state, frame, isQueen) {
    const W = 22, H = 18;
    cv.width = W; cv.height = H;
    const c = cv.getContext('2d');
    c.imageSmoothingEnabled = false;
    c.clearRect(0, 0, W, H);
    const queen = Boolean(isQueen || name === 'coordinator');
    const R = ramp(queen ? 'coordinator' : name);
    const landed = (state === 'parked' || state === 'landed');
    const asleep = state === 'parked';
    const P = (x, y, col) => { if (x >= 0 && y >= 0 && x < W && y < H) { c.fillStyle = col; c.fillRect(x, y, 1, 1); } };
    const cx = 11, cy = 10.5, rx = 7.3, ry = 4.8;
    const inside = (x, y) => { const nx = (x + 0.5 - cx) / rx, ny = (y + 0.5 - cy) / ry; return nx * nx + ny * ny <= 1; };
    let L = [-0.42, -0.62, 0.66];
    const Ln = Math.hypot(...L);
    L = L.map((v) => v / Ln);
    const N4 = [[1, 0], [-1, 0], [0, 1], [0, -1]];
    const rows = (spec) => { const pts = []; spec.forEach(([y, x0, x1]) => { for (let x = x0; x <= x1; x++) pts.push([x, y]); }); return pts; };
    const drawWing = (pts, glint) => {
      const set = new Set(pts.map((p) => p.join(',')));
      pts.forEach(([x, y]) => {
        const edge = N4.some(([dx, dy]) => !set.has((x + dx) + ',' + (y + dy)));
        P(x, y, edge ? 'rgba(140,160,192,0.9)' : 'rgba(255,255,255,0.72)');
      });
      if (glint) {
        const tl = pts.filter(([x, y]) => !N4.some(([dx, dy]) => !set.has((x + dx) + ',' + (y + dy))))
          .sort((a, b) => (a[1] - b[1]) || (a[0] - b[0]));
        if (tl[0]) P(tl[0][0], tl[0][1], '#FFFFFF');
      }
    };
    let back = null, front;
    if (landed) { front = rows([[5, 14, 17], [6, 13, 18]]); }
    else if (frame === 0) {
      back = rows([[1, 16, 17], [2, 16, 18], [3, 15, 18], [4, 15, 17], [5, 15, 16]]);
      front = rows([[0, 13, 14], [1, 12, 15], [2, 11, 15], [3, 11, 14], [4, 11, 13], [5, 11, 12]]);
    } else {
      back = rows([[3, 16, 18], [4, 15, 19], [5, 16, 18]]);
      front = rows([[3, 13, 16], [4, 12, 17], [5, 12, 17], [6, 13, 15]]);
    }
    if (back) drawWing(back, false);
    const stripe = (x, y) => {
      const ny = (y + 0.5 - cy) / ry;
      const u = x + 0.5 + 1.15 * ny * ny;
      return (u > 10.6 && u < 12.5) || (u > 14.3 && u < 16.1) || (u > 17.9);
    };
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      if (!inside(x, y)) continue;
      const nx = (x + 0.5 - cx) / rx, ny = (y + 0.5 - cy) / ry;
      const rr = Math.min(1, nx * nx + ny * ny), nz = Math.sqrt(1 - rr);
      const I = nx * L[0] + ny * L[1] + nz * L[2];
      P(x, y, stripe(x, y) ? (I > 0.80 ? R.skh : I > 0.30 ? R.sk : R.skd) : (I > 0.965 ? R.spec : I > 0.78 ? R.hi : I > 0.26 ? R.mid : R.sh));
    }
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      if (inside(x, y)) continue;
      const nbs = N4.filter(([dx, dy]) => inside(x + dx, y + dy));
      if (!nbs.length) continue;
      const nx = (x + 0.5 - cx) / rx, ny = (y + 0.5 - cy) / ry, n = Math.hypot(nx, ny);
      const d = (nx / n) * L[0] + (ny / n) * L[1];
      const nextToStripe = nbs.some(([dx, dy]) => stripe(x + dx, y + dy));
      P(x, y, (d > 0.5 && !nextToStripe) ? R.sh : R.ol);
    }
    P(19, 10, R.ol); P(20, 10, R.ol);
    if (asleep) { P(6, 10, R.ol); P(7, 10, R.ol); }
    else { P(6, 9, '#FFFFFF'); P(7, 9, R.skd); P(6, 10, R.skd); P(7, 10, R.skd); }
    P(5, 11, 'rgba(255,128,150,0.55)'); P(4, 11, 'rgba(255,128,150,0.35)');
    if (queen) {
      const g1 = '#F7CE5B', g2 = '#FFE9A6', g3 = '#C98A2B';
      [[5, 5], [6, 5], [7, 5], [8, 5], [9, 5]].forEach(([x, y]) => P(x, y, g1));
      P(5, 4, g2); P(7, 4, g2); P(9, 4, g2); P(7, 3, g2); P(5, 5, g3); P(9, 5, g3); P(7, 5, '#E4566A');
    } else {
      [[7, 5], [6, 4], [5, 3]].forEach(([x, y]) => P(x, y, R.ol));
      P(4, 3, R.sk);
      [[9, 5], [9, 4], [9, 3]].forEach(([x, y]) => P(x, y, R.ol));
      P(8, 2, R.sk);
    }
    drawWing(front, true);
    if (asleep) {
      const z = '#8C90A6';
      [[0, 0], [1, 0], [2, 0], [3, 0], [2, 1], [1, 2], [0, 3], [1, 3], [2, 3], [3, 3]].forEach(([x, y]) => P(x, y, z));
    }
  }

  const spriteCanvases = new Map();
  function beeCanvas(n, st, frame, queen) {
    const k = `${n}\0${st || ''}\0${frame}\0${queen ? 1 : 0}`;
    let cv = spriteCanvases.get(k);
    if (!cv) {
      if (spriteCanvases.size > 1024) spriteCanvases.clear();
      cv = document.createElement('canvas');
      drawBee(cv, n, st, frame, queen);
      spriteCanvases.set(k, cv);
    }
    return cv;
  }
  function blitBee(dst, n, st, frame, queen) {
    const src = beeCanvas(n, st, frame, queen);
    if (dst.width !== src.width) dst.width = src.width;
    if (dst.height !== src.height) dst.height = src.height;
    const c = dst.getContext('2d');
    c.imageSmoothingEnabled = false;
    c.clearRect(0, 0, src.width, src.height);
    c.drawImage(src, 0, 0);
  }
  const spriteTag = (n, state, queen = false) =>
    `<span class="beebox" data-state="${esc(state || 'working')}"><span class="beewrap" data-bee="${esc(n)}" data-state="${esc(state || 'working')}" data-queen="${queen ? '1' : '0'}"><canvas></canvas><canvas></canvas></span><i class="gsh"></i></span>`;
  function paintSprites(el) {
    el.querySelectorAll('.beewrap').forEach((w) => {
      const [a, b] = w.querySelectorAll('canvas');
      if (!a || !b) return;
      const q = w.dataset.queen === '1';
      blitBee(a, w.dataset.bee, w.dataset.state, 0, q);
      blitBee(b, w.dataset.bee, w.dataset.state, 1, q);
    });
  }
  const beeImgs = new Map();
  function beeImg(n, queen = false) {
    const k = `${n}\0${queen ? 1 : 0}`;
    if (!beeImgs.has(k)) beeImgs.set(k, beeCanvas(n, 'landed', 0, queen).toDataURL());
    return beeImgs.get(k);
  }

  function snapBees(root) {
    const dpr = window.devicePixelRatio || 1;
    const boxes = [...root.querySelectorAll('.beebox')];
    const rects = boxes.map((b) => {
      const r = b.getBoundingClientRect();
      const m = /translate\(([-\d.]+)px,\s*([-\d.]+)px\)/.exec(b.style.transform || '');
      return { x: r.left - (m ? +m[1] : 0), y: r.top - (m ? +m[2] : 0) };
    });
    boxes.forEach((b, i) => {
      const fx = (rects[i].x * dpr) % 1, fy = (rects[i].y * dpr) % 1;
      const dx = (fx > 0.5 ? 1 - fx : -fx) / dpr, dy = (fy > 0.5 ? 1 - fy : -fy) / dpr;
      b.style.transform = (Math.abs(dx) > 0.01 || Math.abs(dy) > 0.01) ? `translate(${dx}px,${dy}px)` : '';
    });
  }
  let snapQueued = false;
  const snapAll = () => {
    if (snapQueued) return;
    snapQueued = true;
    requestAnimationFrame(() => {
      snapQueued = false;
      document.querySelectorAll('.pane').forEach(snapBees);
    });
  };
  window.addEventListener('scroll', snapAll, { passive: true, capture: true });
  window.addEventListener('resize', snapAll);

  /* ================= Helpers ================= */
  const SHIMMER_MS = 1925;
  const shimmerHtml = (text) =>
    `<span class="animate-shimmer-text" style="--shimmer-delay:-${Date.now() % SHIMMER_MS}ms"><span class="shimmer-text-mask"><span class="shimmer-text-track"><span class="shimmer-text-content">${esc(text)}</span></span></span></span>`;

  const fmtTokens = (n) => {
    const v = Number(n) || 0;
    if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
    if (v >= 1_000) return `${(v / 1_000).toFixed(1)}k`;
    return String(v);
  };

  const isDeadStatus = (st) => st === 'eliminated' || st === 'retired' || st === 'killed';
  const isSessionClosed = (session) => !session || session.status === 'closed' || session.status === 'archived';
  const isCoordAgent = (a) => Boolean(a && (a.role === 'coordinator' || a.agent_id === 'coordinator'));
  async function copyTextSafe(text) {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch {}
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      const ok = Boolean(document.execCommand?.('copy'));
      ta.remove();
      return ok;
    } catch {
      return false;
    }
  }
  const beeArtState = (status, closed) => {
    if (closed || isDeadStatus(status)) return 'landed';
    if (status === 'working') return 'working';
    if (status === 'waiting') return 'waiting_on';
    return 'parked';
  };

  function findCoordinator(snap) {
    const found = (snap.agents || []).find(isCoordAgent);
    if (found) return found;
    return {
      agent_id: 'coordinator',
      display_name: 'Coordinator',
      role: 'coordinator',
      provider_id: 'agy-native',
      model_id: 'host',
      status: snap.session?.status === 'active' ? 'working' : 'idle',
      brief: snap.session?.goal || 'Orchestrating Agora Hive clusters, teams, and board.',
      tokens_used: 0,
      unread_mentions: 0,
      effective_permissions: snap.default_permissions || {},
      prompt_layers: {},
      prompt_sha256: '',
      topology_kind: 'coordinator',
      _virtual: true,
    };
  }

  function lastPostByAgent(snap) {
    const map = new Map();
    for (const p of snap.posts || []) {
      if (p.author_agent_id) map.set(p.author_agent_id, p);
    }
    return map;
  }

  function workerBadges(agents, closed, max = 3) {
    const vis = agents.slice(0, max);
    const extra = Math.max(0, agents.length - vis.length);
    return `<span class="o2-wchips">${vis.map((a) => {
      const art = closed || isDeadStatus(a.status) ? 'landed' : (a.status === 'working' ? 'working' : 'landed');
      return `<span class="o2-wchip bee" title="@${esc(a.display_name || a.agent_id)} (${esc(a.status)})">${spriteTag(a.agent_id, art, isCoordAgent(a))}<span>${esc(a.display_name || a.agent_id)}</span></span>`;
    }).join('')}${extra > 0 ? `<span class="o2-wchip more">+${extra}</span>` : ''}</span>`;
  }

  function ringSvg(counts) {
    const total = Math.max(1, (counts.done || 0) + (counts.running || 0) + (counts.blocked || 0) + (counts.bad || 0) + (counts.idle || 0));
    const C = 43.98;
    let off = 0;
    const segs = ['done', 'running', 'blocked', 'bad'].map((k) => {
      if (!counts[k]) return '';
      const len = (counts[k] / total) * C;
      const s = `<circle cx="9" cy="9" r="7" fill="none" class="seg ${k}" stroke-width="2.2" stroke-dasharray="${len.toFixed(2)} ${C.toFixed(2)}" stroke-dashoffset="${(-off).toFixed(2)}"/>`;
      off += len;
      return s;
    }).join('');
    return `<svg class="o2-ring" width="18" height="18" viewBox="0 0 18 18" aria-hidden="true"><circle cx="9" cy="9" r="7" fill="none" class="trk" stroke-width="2.2"/>${segs}</svg>`;
  }

  /* ================= Replay State Engine (Checkpointed + Zero HP) ================= */
  const REPLAY_CHECKPOINT_INTERVAL = 25;
  let replayCache = { etag: '', sortedEvents: [], postEvSeq: new Map(), firstPostEvSeq: 0, checkpoints: new Map(), bornKnown: new Set() };

  function _cloneReplayMaps(src) {
    const clusters = new Map();
    const agents = new Map();
    const openFindings = new Map();
    for (const [k, v] of src.clusters) clusters.set(k, { ...v });
    for (const [k, v] of src.agents) agents.set(k, { ...v });
    for (const [k, v] of src.openFindings) openFindings.set(k, { ...v });
    return { clusters, agents, openFindings };
  }

  function _applyReplayEvent(ev, stateObj, snap) {
    const p = ev.payload || {};
    const { clusters, agents, openFindings } = stateObj;
    if (ev.event_type === 'agent_registered' && p.agent_id) {
      const ast = agents.get(p.agent_id);
      if (ast) ast.born = true;
    } else if (ev.event_type === 'finding_submitted' && p.finding_id) {
      openFindings.set(p.finding_id, {
        finding_id: p.finding_id,
        reporter_cluster_id: p.reporter_cluster_id || '',
        target_cluster_id: p.target_cluster_id || '',
        category: p.category || 'defect',
        severity: p.severity || 'major',
        status: 'open',
      });
    } else if (ev.event_type === 'finding_updated' && p.finding_id) {
      const cur = openFindings.get(p.finding_id);
      if (cur) cur.status = p.status || cur.status;
    } else if (ev.event_type === 'finding_adjudicated' && p.finding_id) {
      if (p.verdict === 'dismissed' || p.verdict === 'resolved') openFindings.delete(p.finding_id);
      else {
        const cur = openFindings.get(p.finding_id);
        if (cur) { cur.status = 'confirmed'; cur.severity = p.severity || cur.severity; }
      }
      const cst = p.target_cluster_id && clusters.get(p.target_cluster_id);
      if (cst && p.verification_status) cst.verificationStatus = p.verification_status;
      if (cst && p.cluster_status && cst.status !== 'annihilated') cst.status = p.cluster_status;
      else if (cst && p.pending_disposition && cst.status !== 'annihilated') cst.status = 'pending_disposition';
    } else if (ev.event_type === 'cluster_verification_updated' && p.cluster_id) {
      const cst = clusters.get(p.cluster_id);
      if (cst && p.verification_status) {
        cst.verificationStatus = p.verification_status;
        cst.openFindings = Number(p.open_findings ?? cst.openFindings);
        cst.openCritical = Number(p.open_critical ?? cst.openCritical);
        cst.passedGates = Number(p.passed_gates ?? cst.passedGates);
        cst.totalGates = Number(p.total_gates ?? cst.totalGates);
      }
    } else if (ev.event_type === 'cluster_disposition_updated' && p.cluster_id) {
      const cst = clusters.get(p.cluster_id);
      if (cst && cst.status !== 'annihilated' && p.status) cst.status = p.status;
    } else if (ev.event_type === 'cluster_disposition_pending' && p.cluster_id) {
      const cst = clusters.get(p.cluster_id);
      if (cst && cst.status !== 'annihilated') cst.status = 'pending_disposition';
    } else if (ev.event_type === 'cluster_annihilated') {
      const cid = p.cluster_id;
      const cst = cid && clusters.get(cid);
      if (cst) cst.status = 'annihilated';
      const elimIds = new Set(Array.isArray(p.eliminated_agents) ? p.eliminated_agents : []);
      for (const a of snap.agents || []) {
        if (a.cluster_id === cid || elimIds.has(a.agent_id)) {
          const ast = agents.get(a.agent_id);
          if (ast) { ast.status = 'eliminated'; ast.alive = false; ast.eliminated = true; }
        }
      }
    } else if (ev.event_type === 'dogfight_fighter_conceded' && p.agent_id) {
      const ast = agents.get(p.agent_id);
      if (ast) { ast.status = 'eliminated'; ast.alive = false; ast.eliminated = true; }
    } else if (ev.event_type === 'dogfight_faction_eliminated' && p.cluster_id) {
      const cst = clusters.get(p.cluster_id);
      if (cst) cst.status = 'annihilated';
    } else if (ev.event_type === 'session_closed') {
      for (const ast of agents.values()) {
        if (!ast.eliminated) { ast.status = 'retired'; ast.alive = false; ast.retired = true; }
      }
    }
  }

  function _ensureReplayCache(snap) {
    const key = `${snap.etag || ''}|${snap.active_session_id || ''}|${(snap.events || []).length}`;
    if (replayCache.etag === key) return replayCache;
    const sortedEvents = (snap.events || []).slice().sort((a, b) => (Number(a.event_seq) || 0) - (Number(b.event_seq) || 0));
    const postEvSeq = new Map();
    const bornKnown = new Set();
    let firstPostEvSeq = 0;
    for (const ev of sortedEvents) {
      if (ev.event_type === 'agent_registered' && ev.payload?.agent_id) bornKnown.add(ev.payload.agent_id);
      if (ev.event_type === 'post_created' && ev.payload && ev.payload.seq != null) {
        const ps = Number(ev.payload.seq);
        const es = Number(ev.event_seq) || 0;
        postEvSeq.set(ps, es);
        if (!firstPostEvSeq || es < firstPostEvSeq) firstPostEvSeq = es;
      }
    }
    const baseState = { clusters: new Map(), agents: new Map(), openFindings: new Map() };
    for (const c of snap.clusters || []) {
      baseState.clusters.set(c.cluster_id, {
        status: 'active',
        verificationStatus: 'unverified',
        openFindings: 0,
        openCritical: 0,
        passedGates: 0,
        totalGates: 0,
      });
    }
    for (const a of snap.agents || []) {
      baseState.agents.set(a.agent_id, {
        status: 'idle',
        alive: true,
        eliminated: false,
        retired: false,
        born: !bornKnown.has(a.agent_id),
      });
    }
    const checkpoints = new Map();
    checkpoints.set(0, _cloneReplayMaps(baseState));
    const walk = _cloneReplayMaps(baseState);
    for (let i = 0; i < sortedEvents.length; i++) {
      _applyReplayEvent(sortedEvents[i], walk, snap);
      if ((i + 1) % REPLAY_CHECKPOINT_INTERVAL === 0) {
        checkpoints.set(i + 1, _cloneReplayMaps(walk));
      }
    }
    replayCache = { etag: key, sortedEvents, postEvSeq, firstPostEvSeq, checkpoints, bornKnown };
    return replayCache;
  }

  function computeReplayState(snap, replayIdx, allPosts) {
    const posts = Array.isArray(allPosts) ? allPosts : (snap.posts || []);
    const clusters = new Map();
    const agents = new Map();
    const openFindings = new Map();

    if (replayIdx == null) {
      for (const c of snap.clusters || []) {
        const vs = c.verification_summary || {};
        clusters.set(c.cluster_id, {
          status: c.status || 'active',
          verificationStatus: c.verification_status || vs.verification_status || 'unverified',
          openFindings: Number(vs.open_findings || 0),
          openCritical: Number(vs.open_critical || 0),
          passedGates: Number(vs.passed_gates || 0),
          totalGates: Number(vs.total_gates || 0),
        });
      }
      for (const a of snap.agents || []) {
        const st = a.status || 'idle';
        agents.set(a.agent_id, {
          status: st,
          alive: !isDeadStatus(st),
          eliminated: st === 'eliminated',
          retired: st === 'retired' || st === 'killed',
          born: true,
        });
      }
      for (const f of snap.findings || []) {
        if (['open', 'challenged', 'patch_submitted', 'retesting', 'confirmed'].includes(f.status)) {
          openFindings.set(f.finding_id, {
            finding_id: f.finding_id,
            reporter_cluster_id: f.reporter_cluster_id || '',
            target_cluster_id: f.target_cluster_id || '',
            category: f.category || 'defect',
            severity: f.severity || 'major',
            status: f.status,
          });
        }
      }
      const lp = posts.length ? posts[posts.length - 1] : null;
      return { replaying: false, clusters, agents, openFindings, openAttacks: openFindings, currentPost: lp, cutoffEventSeq: Infinity };
    }

    const rc = _ensureReplayCache(snap);
    const { sortedEvents, postEvSeq, firstPostEvSeq, checkpoints } = rc;
    const clampedIdx = Math.max(0, Math.min(Number(replayIdx) || 0, posts.length));
    const curPost = clampedIdx > 0 ? posts[clampedIdx - 1] : null;
    const nextPost = clampedIdx < posts.length ? posts[clampedIdx] : null;
    const curPostSeq = curPost ? Number(curPost.seq) : 0;

    let cutoffEventSeq = 0;
    let nextEventSeq = Infinity;
    let useTimeFallback = false;
    if (clampedIdx === 0) {
      cutoffEventSeq = firstPostEvSeq > 0 ? firstPostEvSeq - 1 : 0;
      nextEventSeq = firstPostEvSeq > 0 ? firstPostEvSeq : Infinity;
    } else if (curPost && postEvSeq.has(curPostSeq)) {
      cutoffEventSeq = postEvSeq.get(curPostSeq);
      nextEventSeq = (nextPost && postEvSeq.has(Number(nextPost.seq))) ? postEvSeq.get(Number(nextPost.seq)) : Infinity;
    } else {
      useTimeFallback = true;
    }

    let stateObj;
    if (!useTimeFallback) {
      let endCount = 0;
      if (clampedIdx === posts.length && posts.length > 0) {
        // Final post position includes all trailing state-change events so final replay matches live DB.
        endCount = sortedEvents.length;
        cutoffEventSeq = sortedEvents.length ? (Number(sortedEvents[sortedEvents.length - 1].event_seq) || cutoffEventSeq) : cutoffEventSeq;
      } else {
        // Binary search first event strictly greater than cutoffEventSeq.
        let lo = 0, hi = sortedEvents.length;
        while (lo < hi) {
          const mid = (lo + hi) >> 1;
          if ((Number(sortedEvents[mid].event_seq) || 0) <= cutoffEventSeq) lo = mid + 1;
          else hi = mid;
        }
        endCount = lo;
        while (endCount < sortedEvents.length) {
          const ev = sortedEvents[endCount];
          const es = Number(ev.event_seq) || 0;
          if (es >= nextEventSeq) break;
          // Prefer explicit payload.post_seq attribution so state changes from the NEXT
          // operation (emitted before next post_created) NEVER bleed backward into curPost.
          if (ev.payload && ev.payload.post_seq != null) {
            if (Number(ev.payload.post_seq) === curPostSeq) {
              endCount++;
              continue;
            }
            break;
          }
          const paired =
            (ev.event_type === 'finding_submitted' && ['challenge', 'finding', 'attack'].includes(curPost?.post_type)) ||
            (ev.event_type === 'finding_updated' && ['defense', 'patch'].includes(curPost?.post_type)) ||
            (ev.event_type === 'finding_adjudicated' && ['ruling', 'verdict'].includes(curPost?.post_type)) ||
            (ev.event_type === 'cluster_annihilated' && (curPost?.post_type === 'tombstone' || curPost?.post_type === 'ruling' || curPost?.post_type === 'vote')) ||
            (ev.event_type === 'session_closed' && curPost?.post_type === 'system');
          if (clampedIdx > 0 && paired) { endCount++; continue; }
          break;
        }
      }
      const cpIdx = Math.floor(endCount / REPLAY_CHECKPOINT_INTERVAL) * REPLAY_CHECKPOINT_INTERVAL;
      stateObj = _cloneReplayMaps(checkpoints.get(cpIdx) || checkpoints.get(0));
      for (let i = cpIdx; i < endCount; i++) {
        _applyReplayEvent(sortedEvents[i], stateObj, snap);
      }
    } else {
      const curMs = curPost ? Date.parse(curPost.created_at || '') : 0;
      const isFinal = clampedIdx === posts.length && posts.length > 0;
      stateObj = _cloneReplayMaps(checkpoints.get(0));
      if (isFinal) {
        for (const ev of sortedEvents) _applyReplayEvent(ev, stateObj, snap);
        cutoffEventSeq = sortedEvents.length
          ? (Number(sortedEvents[sortedEvents.length - 1].event_seq) || cutoffEventSeq)
          : cutoffEventSeq;
      } else {
        for (const ev of sortedEvents) {
          // Prefer explicit payload.post_seq attribution over timestamps even in fallback mode
          // so future events with the same timestamp NEVER bleed into curPost.
          if (ev.payload && ev.payload.post_seq != null) {
            if (clampedIdx > 0 && Number(ev.payload.post_seq) <= curPostSeq) {
              _applyReplayEvent(ev, stateObj, snap);
            }
            continue;
          }
          const ems = Date.parse(ev.created_at || '');
          if (!Number.isFinite(ems) || !Number.isFinite(curMs)) continue;
          // Ambiguous untagged events at the exact same timestamp must not introduce future state.
          if (ems < curMs) _applyReplayEvent(ev, stateObj, snap);
        }
      }
    }

    if (clampedIdx > 0) {
      const lastAct = new Map();
      const lastIn = new Map();
      for (let k = 0; k < clampedIdx; k++) {
        const post = posts[k];
        if (post.author_agent_id) lastAct.set(post.author_agent_id, k);
        for (const m of post.mentions || []) {
          if (m.target_agent_id) lastIn.set(m.target_agent_id, k);
        }
      }
      for (const [aid, ast] of stateObj.agents.entries()) {
        if (!ast.alive) continue;
        const lp = lastAct.get(aid) ?? -1;
        const li = lastIn.get(aid) ?? -1;
        if (curPost && curPost.author_agent_id === aid) ast.status = 'working';
        else if (li > lp) ast.status = 'working';
        else if (lp >= 0) ast.status = 'waiting';
        else ast.status = 'idle';
      }
    }

    // Dogfight authoritative historical projection via roster_start_seq & conceded_seq.
    if (snap.dogfight && Array.isArray(snap.dogfight.fighters)) {
      const refSeq = curPostSeq;
      const aliveByCluster = new Map();
      const totalByCluster = new Map();
      for (const f of snap.dogfight.fighters) {
        const startOk = (Number(f.roster_start_seq) || 0) <= refSeq || refSeq === 0;
        const notConceded = f.conceded_seq == null || Number(f.conceded_seq) > refSeq;
        const standing = startOk && notConceded;
        const ast = stateObj.agents.get(f.agent_id);
        if (ast) {
          ast.alive = standing;
          ast.eliminated = !standing;
          if (!standing) ast.status = 'eliminated';
          else if (ast.status === 'eliminated') ast.status = 'idle';
        }
        totalByCluster.set(f.cluster_id, (totalByCluster.get(f.cluster_id) || 0) + 1);
        if (standing) aliveByCluster.set(f.cluster_id, (aliveByCluster.get(f.cluster_id) || 0) + 1);
      }
      for (const [cid, tot] of totalByCluster.entries()) {
        const cst = stateObj.clusters.get(cid);
        if (!cst) continue;
        const stCnt = aliveByCluster.get(cid) || 0;
        cst.standing = stCnt;
        cst.rosterSize = tot;
        cst.status = stCnt === 0 ? 'annihilated' : 'active';
      }
    }

    return {
      replaying: true,
      clusters: stateObj.clusters,
      agents: stateObj.agents,
      openFindings: stateObj.openFindings,
      openAttacks: stateObj.openFindings,
      currentPost: curPost,
      cutoffEventSeq,
    };
  }

  /* ================= Overview Tab ================= */
  function renderOverview(snap, el, hooks = {}) {
    if (!snap || !el) return;
    const session = snap.session;
    const closed = isSessionClosed(session);
    const agents = snap.agents || [];
    const clusters = snap.clusters || [];
    const teams = snap.teams || [];
    const posts = snap.posts || [];
    const findings = snap.findings || [];
    const relations = snap.relations || [];
    const lastBy = lastPostByAgent(snap);
    const coord = findCoordinator(snap);

    if (uiState.filterAgent && !agents.some((a) => a.agent_id === uiState.filterAgent)) {
      uiState.filterAgent = null;
    }
    const who = uiState.filterAgent;

    // 1. Conditional Governance / Alert Strip (hidden when nothing pending/active)
    const alertsHtml = [];
    const resetAuth = snap.reset_auth || { mode: 'none', pending_requests: [] };
    for (const req of resetAuth.pending_requests || []) {
      alertsHtml.push(
        `<section class="o2-stall danger" data-testid="agora-reset-banner">` +
        `<div class="o2-sttop"><span class="o2-stdot" aria-hidden="true"></span><b>Hive Reset Approval Requested</b>` +
        `<span class="o2-pill">${esc(req.mode || 'snapshot_reset')}</span><span class="o2-pill mono">${esc(req.request_id)}</span></div>` +
        `<p class="o2-sttxt">${esc(req.reason || 'Coordinator requested a full Hive reset (auto-backup created before wipe).')}</p>` +
        `<div class="o2-stacts">` +
        `<button type="button" class="o2-btn warn" data-act="resolve-reset" data-req="${esc(req.request_id)}" data-scope="one_time">Approve Once</button>` +
        `<button type="button" class="o2-btn danger" data-act="resolve-reset" data-confirm="1" data-req="${esc(req.request_id)}" data-scope="session">Approve Session</button>` +
        `<button type="button" class="o2-btn" data-act="resolve-reset" data-req="${esc(req.request_id)}" data-scope="deny">Deny</button>` +
        `</div></section>`,
      );
    }
    if (resetAuth.mode && resetAuth.mode !== 'none') {
      alertsHtml.push(
        `<section class="o2-stall" data-testid="agora-reset-grant">` +
        `<div class="o2-sttop"><span class="o2-stdot" aria-hidden="true"></span><b>Hive Reset Grant Active</b>` +
        `<span class="o2-pill warn">${esc(resetAuth.mode === 'session' ? 'At this session' : 'One time')}</span>` +
        `<span class="spacer"></span>` +
        `<button type="button" class="o2-btn" data-act="revoke-reset">Revoke</button></div></section>`,
      );
    }
    for (const c of clusters) {
      if (c.status === 'pending_disposition') {
        const vs = c.verification_summary || {};
        alertsHtml.push(
          `<section class="o2-stall danger" data-testid="agora-pending-disposition">` +
          `<div class="o2-sttop"><span class="o2-stdot" aria-hidden="true"></span><b>Pending Disposition: ${esc(c.name)}</b>` +
          `<span class="o2-vbadge blocked">◆ ${Number(vs.confirmed_critical || 0)} critical</span></div>` +
          `<p class="o2-sttxt">Critical finding confirmed under manual_approval mode. Confirm archival, worktree purge, or wait for patch &amp; retest.</p>` +
          `<div class="o2-stacts">` +
          `<button type="button" class="o2-btn danger" data-act="annihilate" data-confirm="1" data-cid="${esc(c.cluster_id)}" data-disp="archive">Archive Cluster</button>` +
          `<button type="button" class="o2-btn warn" data-act="annihilate" data-confirm="1" data-cid="${esc(c.cluster_id)}" data-disp="purge_worktree">Purge Temp Worktree</button>` +
          `</div></section>`,
        );
      }
    }
    // 1b. Expert System CEO Escalation Banners (exception-only decisions)
    for (const dec of snap.decisions || []) {
      if (dec.status !== 'pending_ceo') continue;
      alertsHtml.push(
        `<section class="o2-stall" data-testid="agora-ceo-banner">` +
        `<div class="o2-sttop"><span class="o2-stdot" aria-hidden="true"></span><b>CEO Decision Required: ${esc(dec.title)}</b>` +
        (dec.work_id ? `<span class="o2-pill mono">${esc(dec.work_id)}</span>` : '') +
        (dec.cluster_id ? `<span class="o2-pill">${esc(dec.cluster_id)}</span>` : '') +
        `</div>` +
        `<p class="o2-sttxt">${esc(dec.summary || '')}</p>` +
        `<div class="o2-stacts">` +
        `<button type="button" class="o2-btn warn" data-act="resolve-decision" data-did="${esc(dec.decision_id)}" data-res="approved">Approve</button>` +
        `<button type="button" class="o2-btn danger" data-act="resolve-decision" data-did="${esc(dec.decision_id)}" data-res="rejected">Reject</button>` +
        `</div></section>`,
      );
    }
    for (const al of snap.wakeup_plan?.alerts || []) {
      alertsHtml.push(
        `<section class="o2-stall">` +
        `<div class="o2-sttop"><span class="o2-stdot" aria-hidden="true"></span><b>Mention Storm Detected</b>` +
        `<span class="o2-pill warn">${esc((al.agents || []).join(' ↔ '))}</span></div>` +
        `<p class="o2-sttxt">${esc(al.count_in_window || 0)} back-and-forth posts in recent window.</p></section>`,
      );
    }

    // 2. Goal Card (.o2-goal)
    const sessions = snap.sessions || [];
    const sessOpts = sessions.length
      ? sessions.map((s) => `<option value="${esc(s.session_id)}" ${s.session_id === snap.active_session_id ? 'selected' : ''}>${esc(s.title)} (${esc(s.status)})</option>`).join('')
      : '<option value="">No sessions</option>';
    const modeLabel = session
      ? `${session.preset || 'freeform'}${session.allow_adversarial ? ` · ${session.elimination_mode || 'adversarial'}` : ''}`
      : 'idle';
    const tokLine = session && (session.tokens_used > 0 || session.token_budget > 0)
      ? `<span class="o2-pill">${fmtTokens(session.tokens_used)}${session.token_budget ? ` / ${fmtTokens(session.token_budget)}` : ''} tok</span>`
      : '';
    const statusCls = session?.status === 'active' ? 'ok' : session?.status === 'paused' ? 'warn' : '';
    const goalHtml = `<section class="o2-goal" data-testid="agora-goal-card">
      <div class="o2-goal-top">
        <span class="o2-glbl">Goal</span>
        ${session ? `<span class="o2-pill ${statusCls}">${esc(session.status)}</span>` : ''}
        <span class="o2-pill">${esc(modeLabel)}</span>
        ${tokLine}
      </div>
      <b>${esc(session ? session.title : 'No active Agora session')}</b>
      <p>${esc(session
        ? (session.goal || session.summary || 'Coordinate clusters, teams, and multi-provider workers through the shared board.')
        : (snap.diagnostics?.code === 'LEGACY_UNBOUND_SESSIONS'
          ? `Detected ${Number(snap.diagnostics.unbound_session_count || 0)} unbound legacy session(s) without conversation binding (possibly created by an older MCP server). Reload Agora MCP if needed, then start a new session in this conversation.`
          : 'Create a session via /agora or agora_session_create to begin.'))}</p>
      <div class="o2-goal-ctrl">
        <span class="select sm"><select data-act="select-session" aria-label="Active session">${sessOpts}</select></span>
        <span class="spacer"></span>
        ${session && session.status === 'active' ? `<button type="button" class="o2-btn" data-act="session-ctrl" data-op="pause">Pause</button>` : ''}
        ${session && session.status === 'paused' ? `<button type="button" class="o2-btn" data-act="session-ctrl" data-op="resume">Resume</button>` : ''}
        ${session && session.status !== 'closed' ? `<button type="button" class="o2-btn" data-act="session-ctrl" data-confirm="1" data-op="clear">Clear</button><button type="button" class="o2-btn" data-act="session-ctrl" data-confirm="1" data-op="close">Close</button>` : ''}
      </div>
    </section>`;

    // 3. Running Activity Card (.o2-run) — separated cleanly from open Findings
    const workers = agents.filter((a) => !isCoordAgent(a));
    const filteredWorkers = who ? workers.filter((a) => a.agent_id === who) : workers;
    const runningWorkers = filteredWorkers.filter((a) => !closed && !isDeadStatus(a.status) && (a.status === 'working' || a.unread_mentions > 0));
    const openFindings = findings.filter((f) => ['open', 'challenged', 'patch_submitted', 'retesting', 'confirmed'].includes(f.status));
    let runHtml = '';
    if (!closed && runningWorkers.length) {
      const rows = runningWorkers.slice(0, 6).map((a) => {
        const lp = lastBy.get(a.agent_id);
        const isWork = a.status === 'working';
        const noteText = a.unread_mentions > 0
          ? `${a.unread_mentions} unread mention${a.unread_mentions === 1 ? '' : 's'} queued`
          : (lp ? String(lp.body || '').replace(/\s+/g, ' ').slice(0, 96) : (a.brief || `${a.provider_id}:${a.model_id}`));
        return `<li class="o2-runrow">
          <span class="o2-ti ${isWork ? 'running' : 'blocked'}" aria-label="${esc(a.status)}"></span>
          <div class="o2-runmain">
            <div class="o2-runtop">
              <b class="o2-runt">${esc(a.display_name || a.agent_id)}</b>
              ${workerBadges([a], closed, 1)}
            </div>
            <p class="o2-runnote">${isWork ? shimmerHtml(noteText) : esc(noteText)}</p>
          </div>
        </li>`;
      }).join('');
      runHtml = `<section class="o2-run" data-testid="agora-running-card">
        <div class="o2-runh"><span class="o2-rundot" aria-hidden="true"></span><b>Running</b><em>${runningWorkers.length}</em><span class="o2-runph">${esc(snap.active_models?.length || 0)} active models</span></div>
        <ul class="o2-runlist">${rows}</ul>
      </section>`;
    }

    let findingsHtml = '';
    if (String(session?.preset || '').toLowerCase() === 'dogfight') {
      const df = snap.dogfight || null;
      const cm = _dfCM(snap);
      const factions = df?.factions?.length
        ? df.factions
        : clusters.map((c) => {
          const cAgents = workers.filter((a) => a.cluster_id === c.cluster_id);
          const standing = cAgents.filter((a) => !isDeadStatus(a.status)).length;
          return {
            cluster_id: c.cluster_id,
            name: c.name,
            standing,
            roster_size: cAgents.length,
            combat_status: c.status === 'annihilated' ? 'eliminated' : 'active',
          };
        });
      const fChips = factions.map((f) => {
        const isOut = f.combat_status === 'eliminated';
        const isWin = df?.victor && df.victor.cluster_id === f.cluster_id;
        const accent = cm.get(f.cluster_id) || 'var(--sw-fg-muted)';
        return `<li class="o2-runrow"><span class="df-dot" style="--df-accent:${accent};align-self:center"></span>` +
          `<div class="o2-runmain"><div class="o2-runtop"><b class="o2-runt">${esc(f.name)}</b>` +
          `<span class="o2-pill ${isOut ? 'bad' : isWin ? 'ok' : ''}">${isOut ? '⚑ OUT' : isWin ? '★ VICTOR' : `${f.standing} standing`}</span></div>` +
          `<p class="o2-runnote">${f.standing}/${f.roster_size} fighters active</p></div></li>`;
      }).join('');
      const dfStatus = df?.status || String(session?.status || 'ACTIVE').toUpperCase();
      const termCls = dfStatus === 'SURRENDER_VICTORY' || dfStatus === 'CONVERGENCE' ? 'ok' : dfStatus === 'STOPPED' ? '' : 'warn';
      findingsHtml = `<section class="o2-run" data-testid="agora-dogfight-overview-card">` +
        `<div class="o2-runh"><span class="o2-rundot" style="background:var(--df-atk)" aria-hidden="true"></span><b>Dogfight Standings</b>` +
        `<span class="o2-pill ${termCls}">${esc(dfStatus)}</span><span class="spacer"></span>` +
        `<button type="button" class="o2-btn sm" data-open-tab="graph">Open Brawl</button></div>` +
        `<ul class="o2-runlist">${fChips || '<li class="o2-runrow"><p class="o2-runnote">No factions registered yet.</p></li>'}</ul></section>`;
    } else if (openFindings.length) {
      const fRows = openFindings.slice(0, 4).map((f) => {
        const sevCls = f.severity === 'critical' ? 'bad' : f.severity === 'major' ? 'warn' : '';
        const src = f.reporter_cluster_id ? `${f.reporter_cluster_id} → ` : '';
        return `<li class="o2-runrow"><span class="o2-ti blocked"></span><div class="o2-runmain">` +
          `<div class="o2-runtop"><b class="o2-runt">${esc(f.title || f.category)}</b><span class="o2-pill ${sevCls}">${esc(f.severity)}</span><span class="o2-pill">${esc(f.status)}</span></div>` +
          `<p class="o2-runnote">${esc(src + f.target_cluster_id)} · ${esc(String(f.evidence_ref || '').slice(0, 80))}</p></div></li>`;
      }).join('');
      findingsHtml = `<section class="o2-run" data-testid="agora-findings-card">
        <div class="o2-runh"><span class="o2-stdot" style="background:var(--o2-warn)" aria-hidden="true"></span><b>Open Findings &amp; Challenges</b><em>${openFindings.length}</em></div>
        <ul class="o2-runlist">${fRows}</ul>
      </section>`;
    }

    // 4. Expandable Progress Ring Card (.o2-prog)
    const livingCount = workers.filter((a) => !isDeadStatus(a.status)).length;
    const workingCount = workers.filter((a) => a.status === 'working').length;
    const deadCount = workers.filter((a) => isDeadStatus(a.status)).length;
    const survivingClusters = clusters.filter((c) => c.status !== 'annihilated').length;
    const ringCounts = {
      done: Math.max(0, livingCount - workingCount),
      running: workingCount,
      blocked: openFindings.length,
      bad: deadCount,
    };
    const pChips = [];
    if (workingCount) pChips.push(`<span class="o2-pchip info"><i></i>${workingCount} active</span>`);
    if (openFindings.length) pChips.push(`<span class="o2-pchip warn"><i></i>${openFindings.length} finding${openFindings.length === 1 ? '' : 's'}</span>`);
    if (clusters.length) pChips.push(`<span class="o2-pchip">${survivingClusters}/${clusters.length} active</span>`);
    const recentEvs = (snap.events || []).slice(-6).reverse();
    const progBody = recentEvs.length
      ? `<ul class="o2-donelist">${recentEvs.map((ev) =>
          `<li><span class="o2-ti ${ev.event_type.includes('annihilated') ? 'stopped' : 'done'}">${ev.event_type.includes('annihilated') ? '×' : '✓'}</span>` +
          `<div class="o2-donem"><b>${esc(ev.event_type)}</b><span>#${ev.event_seq} · ${esc(String(ev.created_at || '').slice(11, 19))}</span></div></li>`,
        ).join('')}</ul>`
      : `<p class="o2-none" style="padding:6px 0">No events recorded yet.</p>`;
    const progHtml = `<section class="o2-prog ${uiState.progOpen ? 'open' : ''}">
      <button type="button" class="o2-progh" data-act="toggle-prog" aria-expanded="${uiState.progOpen}">
        ${ringSvg(ringCounts)}
        <span class="o2-progt"><b>${livingCount} of ${workers.length}</b> workers live · ${posts.length} posts</span>
        <span class="o2-progr">${pChips.join('')}<span class="o2-chev" aria-hidden="true"></span></span>
      </button>
      ${uiState.progOpen ? `<div class="o2-progb">${progBody}</div>` : ''}
    </section>`;

    // 5. Clusters & Teams (.o2-threads)
    const threadCards = [];
    for (const c of clusters) {
      const cAgents = workers.filter((a) => a.cluster_id === c.cluster_id);
      if (who && !cAgents.some((a) => a.agent_id === who)) continue;
      const cTeams = teams.filter((t) => t.cluster_id === c.cluster_id);
      const cRels = relations.filter((r) => r.source_cluster_id === c.cluster_id);
      const isOpen = uiState.openClusters.has(c.cluster_id);
      const vs = c.verification_summary || {};
      const vStatus = c.verification_status || vs.verification_status || 'unverified';
      const isDead = c.status === 'annihilated';
      const dotCls = isDead ? 'annihilated' : c.status === 'pending_disposition' ? 'pending_disposition' : vStatus === 'blocked' ? 'blocked' : vStatus === 'challenged' ? 'challenged' : vStatus === 'retesting' ? 'retesting' : cAgents.some((a) => a.status === 'working') ? 'running' : 'active';
      const showManualAnnih = Boolean(session?.allow_adversarial && !isDead && (c.status === 'pending_disposition' || session.elimination_mode === 'manual_approval'));
      const showVoteBtns = Boolean(session?.allow_adversarial && !isDead && session.elimination_mode === 'vote_elimination');
      const vLabel = isDead ? 'ANNIHILATED' : c.status === 'pending_disposition' ? 'PENDING DISPOSITION' : vStatus;
      const vBadge = `<span class="o2-vbadge ${esc(isDead ? 'blocked' : vStatus)}">${esc(vLabel)}</span>`;
      const fBadge = vs.open_findings > 0
        ? `<span class="o2-pill ${vs.open_critical > 0 ? 'bad' : 'warn'}">◆ ${vs.open_critical || 0} crit · ${vs.open_major || 0} maj</span>`
        : '';
      const gBadge = vs.total_gates > 0
        ? `<span class="o2-pill ${vs.failed_gates > 0 ? 'bad' : vs.passed_gates === vs.total_gates ? 'ok' : ''}">${vs.passed_gates}/${vs.total_gates} gates</span>`
        : '';

      const teamBadges = cTeams.map((t) => {
        const lock = t.private_room_enabled ? '🔒 ' : '';
        const style = t.alignment?.cooperation_style ? ` · ${t.alignment.cooperation_style}` : '';
        return `<span class="o2-pill" title="Team ${esc(t.name)} (mention=${esc(t.mention_policy)})">${lock}${esc(t.name)}${esc(style)}</span>`;
      }).join('');

      const relText = cRels.slice(0, 3).map((r) => `${r.relation}→${r.target_cluster_id}`).join(' · ');
      const memberList = isOpen ? `<ul class="o2-tasks">${cAgents.map((a) =>
        `<li><span class="o2-ti ${a.status === 'working' ? 'running' : isDeadStatus(a.status) ? 'stopped' : 'done'}">${isDeadStatus(a.status) ? '×' : a.status === 'working' ? '' : '✓'}</span>` +
        `<span class="o2-tt"><button type="button" class="o2-btn ghost" style="height:20px;padding:0 4px" data-open-member="${esc(a.agent_id)}">@${esc(a.display_name || a.agent_id)}</button> · ${esc(a.role)}</span>` +
        `<span class="o2-pill mono">${esc(a.model_id)}</span></li>`,
      ).join('') || '<li><span class="o2-tt">No agents assigned</span></li>'}</ul>` : '';

      threadCards.push(`<section class="o2-th ${esc(c.status)} ${isOpen ? 'open' : ''}" data-cluster="${esc(c.cluster_id)}">
        <button type="button" class="o2-thh" data-act="toggle-cluster" data-cid="${esc(c.cluster_id)}" aria-expanded="${isOpen}">
          <span class="o2-thd ${dotCls}" aria-hidden="true"></span>
          <span class="o2-tht"><b>${esc(c.name)}</b><em>${esc(c.posture_mode)} · ${esc(c.status)}</em></span>
          <span class="o2-thc">${workerBadges(cAgents, closed, 2)}<span class="o2-chev" aria-hidden="true"></span></span>
        </button>
        ${c.mission ? `<p class="o2-thg">${esc(c.mission)}</p>` : ''}
        <div class="o2-thmeta">
          ${vBadge}
          ${fBadge}
          ${gBadge}
          ${teamBadges}
          ${relText ? `<span class="o2-pill">${esc(relText)}</span>` : ''}
          <button type="button" class="o2-btn ghost" data-open-channel="#cluster:${esc(c.cluster_id)}">🔒 #cluster:${esc(c.name)}</button>
          ${showManualAnnih ? `<button type="button" class="o2-btn danger" data-act="annihilate" data-confirm="1" data-cid="${esc(c.cluster_id)}" data-disp="archive">Annihilate</button>` : ''}
          ${showVoteBtns ? `<button type="button" class="o2-btn warn" data-act="vote-elim" data-cid="${esc(c.cluster_id)}" data-vote="eliminate">Vote Elim</button><button type="button" class="o2-btn" data-act="vote-elim" data-cid="${esc(c.cluster_id)}" data-vote="spare">Spare</button>` : ''}
        </div>
        ${memberList}
      </section>`);
    }

    // Standalone teams (no cluster_id)
    for (const t of teams.filter((x) => !x.cluster_id)) {
      const tAgents = workers.filter((a) => a.team_id === t.team_id);
      if (who && !tAgents.some((a) => a.agent_id === who)) continue;
      threadCards.push(`<section class="o2-th">
        <div class="o2-thh">
          <span class="o2-thd active" aria-hidden="true"></span>
          <span class="o2-tht"><b>${t.private_room_enabled ? '🔒 ' : ''}${esc(t.name)}</b><em>team · ${esc(t.mention_policy)}</em></span>
          <span class="o2-thc">${workerBadges(tAgents, closed, 3)}</span>
        </div>
        <div class="o2-thmeta">
          ${t.alignment?.cooperation_style ? `<span class="o2-pill">${esc(t.alignment.cooperation_style)}</span>` : ''}
          ${t.alignment?.risk_posture ? `<span class="o2-pill">${esc(t.alignment.risk_posture)}</span>` : ''}
          <button type="button" class="o2-btn ghost" data-open-channel="#team:${esc(t.team_id)}">#team:${esc(t.team_id)}</button>
        </div>
      </section>`);
    }

    const threadsSection = threadCards.length
      ? `<div class="o2-threads"><h3 class="o2-h">Clusters &amp; Teams <em>${threadCards.length}</em></h3>${threadCards.join('')}</div>`
      : '';

    // 6. The Team (.o2-team): Coordinator queen bee + worker filter tiles + All mini-swarm
    const crewTiles = workers.map((a) => {
      const st = beeArtState(a.status, closed);
      const cls = ['o2-m', who === a.agent_id ? 'on' : '', a.status === 'working' && !closed ? 'working' : '', isDeadStatus(a.status) ? 'retired' : ''].filter(Boolean).join(' ');
      return `<button type="button" class="${cls}" data-act="filter-who" data-aid="${esc(a.agent_id)}" title="@${esc(a.display_name || a.agent_id)} · ${esc(a.role)} (${esc(a.status)})">
        <span class="o2-tile sm" style="${hexBG(a.agent_id, false)}">${spriteTag(a.agent_id, st, false)}</span>
        <i class="o2-st" aria-hidden="true"></i>
        <span>${esc(a.display_name || a.agent_id)}</span>
      </button>`;
    }).join('');

    const miniIds = workers.slice(0, 3).map((a) => a.agent_id);
    while (miniIds.length < 3) miniIds.push(`bee-${miniIds.length}`);
    const allTile = workers.length > 1
      ? `<button type="button" class="o2-m ${!who ? 'on' : ''}" data-act="filter-who" data-aid="" title="Show all members">
          <span class="o2-tile sm all"><span class="o2-swarm">${miniIds.map((id, idx) => `<span class="o2-sb s${idx}">${spriteTag(id, 'landed', false)}</span>`).join('')}</span></span>
          <span>All</span>
        </button>`
      : '';

    const teamHtml = `<section class="o2-team">
      <h3 class="o2-h">The team <em>${workers.length + 1}</em></h3>
      <div class="o2-lead" data-open-member="${esc(coord.agent_id)}" role="button" tabindex="0">
        <span class="o2-tile lg" style="${hexBG('coordinator', true)}">${spriteTag('coordinator', beeArtState(coord.status, closed), true)}</span>
        <div class="o2-lb">
          <b>${esc(coord.display_name || 'Coordinator')}</b>
          <p>${esc(coord.brief || 'Orchestrating Agora clusters, teams, and board.')}</p>
        </div>
      </div>
      <div class="o2-crew">${allTile}${crewTiles}</div>
    </section>`;

    let dagHtml = '';
    const workItems = snap.work_items || [];
    if (workItems.length) {
      const wsSum = snap.expert_plan?.summary || {
        total: workItems.length,
        ready: workItems.filter((w) => w.status === 'ready').length,
        in_progress: workItems.filter((w) => w.status === 'in_progress').length,
        in_review: workItems.filter((w) => w.status === 'in_review').length,
        needs_ceo: workItems.filter((w) => w.status === 'needs_ceo').length,
        blocked: workItems.filter((w) => ['queued', 'blocked'].includes(w.status)).length,
        done: workItems.filter((w) => w.status === 'done').length,
      };
      const wRows = workItems.slice(0, 5).map((w) => {
        const cls = w.status === 'done' ? 'ok' : w.status === 'needs_ceo' ? 'bad' : ['in_progress', 'in_review'].includes(w.status) ? 'warn' : '';
        return `<li class="o2-runrow"><span class="o2-ti ${w.status === 'done' ? 'done' : w.status === 'in_progress' ? 'running' : 'blocked'}">${w.status === 'done' ? '✓' : ''}</span>` +
          `<div class="o2-runmain"><div class="o2-runtop"><b class="o2-runt">${esc(w.title)}</b><span class="o2-pill ${cls}">${esc(w.status)}</span></div>` +
          `<p class="o2-runnote">${esc(w.work_id)}${w.cluster_id ? ` · ${esc(w.cluster_id)}` : ''}${w.owner_agent_id ? ` · @${esc(w.owner_agent_id)}` : ''}</p></div></li>`;
      }).join('');
      dagHtml = `<section class="o2-run" data-testid="agora-work-dag-card">` +
        `<div class="o2-runh"><span class="o2-rundot" style="background:var(--o2-ok)" aria-hidden="true"></span><b>Work DAG</b><em>${wsSum.done}/${wsSum.total} done</em></div>` +
        `<div class="o2-dag-bar">` +
        `<span class="o2-pill">${wsSum.ready} ready</span>` +
        `<span class="o2-pill warn">${wsSum.in_progress} active</span>` +
        `<span class="o2-pill">${wsSum.in_review} review</span>` +
        (wsSum.needs_ceo ? `<span class="o2-pill bad">${wsSum.needs_ceo} ceo</span>` : '') +
        `<span class="o2-pill">${wsSum.blocked} blocked</span>` +
        `</div><ul class="o2-runlist">${wRows}</ul></section>`;
    }

    el.innerHTML = `<div class="pane embedded"><div class="o2">${alertsHtml.join('')}${goalHtml}${runHtml}${findingsHtml}${dagHtml}${progHtml}${threadsSection}${teamHtml}</div></div>`;
    paintSprites(el);
    snapBees(el);

    const _armConfirm = (btn) => {
      if (btn.dataset.confirm !== '1') return true;
      if (btn.dataset.armed !== '1') {
        btn.dataset.armed = '1';
        const orig = btn.textContent;
        btn.classList.add('armed');
        btn.textContent = `Confirm ${orig}?`;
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

    // Wire events
    el.querySelectorAll('[data-act="select-session"]').forEach((sel) => {
      sel.onchange = () => hooks.onSelectSession?.(sel.value);
    });
    el.onclick = (e) => {
      const btn = e.target.closest('[data-act], [data-open-member], [data-open-channel], [data-open-tab]');
      if (!btn) return;
      const act = btn.dataset.act;
      if (act === 'resolve-reset') {
        if (!_armConfirm(btn)) return;
        hooks.onResolveReset?.(btn.dataset.req || '', btn.dataset.scope);
        return;
      }
      if (act === 'revoke-reset') { hooks.onRevokeReset?.(); return; }
      if (act === 'session-ctrl') {
        if (!_armConfirm(btn)) return;
        hooks.onSessionControl?.(btn.dataset.op);
        return;
      }
      if (act === 'annihilate') {
        if (!_armConfirm(btn)) return;
        hooks.onAnnihilate?.(btn.dataset.cid, btn.dataset.disp || 'archive');
        return;
      }
      if (act === 'resolve-decision') {
        hooks.onResolveDecision?.(btn.dataset.did || '', btn.dataset.res || 'approved');
        return;
      }
      if (act === 'vote-elim') { hooks.onVoteCluster?.(btn.dataset.cid, btn.dataset.vote); return; }
      if (act === 'toggle-prog') { uiState.progOpen = !uiState.progOpen; renderOverview(snap, el, hooks); return; }
      if (act === 'toggle-cluster') {
        const cid = btn.dataset.cid;
        if (uiState.openClusters.has(cid)) uiState.openClusters.delete(cid); else uiState.openClusters.add(cid);
        renderOverview(snap, el, hooks);
        return;
      }
      if (act === 'filter-who') {
        const aid = btn.dataset.aid || null;
        uiState.filterAgent = (aid && uiState.filterAgent === aid) ? null : aid;
        renderOverview(snap, el, hooks);
        return;
      }
      if (btn.dataset.openTab) { hooks.onSelectTab?.(btn.dataset.openTab); return; }
      if (btn.dataset.openChannel) { hooks.onOpenChannel?.(btn.dataset.openChannel); return; }
      if (btn.dataset.openMember) {
        uiState.selectedAgentId = btn.dataset.openMember;
        hooks.onOpenMember?.(btn.dataset.openMember);
      }
    };
  }

  /* ================= Members Tab + Upgraded Member Inspector ================= */
  const NON_CODING_ROLES_UI = new Set([
    'reviewer', 'verifier', 'arbiter', 'researcher', 'monitor', 'coordinator', 'cluster_lead', 'team_lead',
  ]);
  const ROLE_TITLE_MAP = {
    coordinator: 'Coordinator',
    cluster_lead: 'Cluster Lead',
    team_lead: 'Team Lead',
    worker: 'Worker',
    implementer: 'Implementer',
    specialist: 'Specialist',
    reviewer: 'Reviewer',
    verifier: 'Verifier',
    arbiter: 'Arbiter',
    researcher: 'Researcher',
    monitor: 'Monitor',
  };
  const roleLabel = (r) => ROLE_TITLE_MAP[String(r || '').toLowerCase()] || String(r || 'Worker');

  function _activeLeaseForAgent(snap, agentId) {
    const nowIso = new Date().toISOString();
    return (snap.task_leases || []).find(
      (l) => l.agent_id === agentId && l.status === 'active' && (!l.expires_at || l.expires_at > nowIso),
    ) || null;
  }

  function _roleAssignmentFor(snap, agentId) {
    return (snap.role_assignments || []).find((r) => r.agent_id === agentId) || null;
  }

  function _isPlayerCoach(snap, agent) {
    const ra = _roleAssignmentFor(snap, agent?.agent_id);
    return Boolean(ra && ra.is_player_coach);
  }

  function _shortHash(h) {
    const s = String(h || '');
    return s.length > 14 ? `${s.slice(0, 8)}…${s.slice(-4)}` : s;
  }

  function _timeLeft(isoTs) {
    if (!isoTs) return '';
    const ms = Date.parse(isoTs) - Date.now();
    if (!Number.isFinite(ms)) return '';
    if (ms <= 0) return 'expired';
    const sec = Math.floor(ms / 1000);
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')} left`;
  }

  function _permSummary(snap, agent) {
    const hasEff = Boolean(agent && agent.effective_permissions && typeof agent.effective_permissions === 'object');
    const eff = hasEff ? agent.effective_permissions : (snap.default_permissions || {});
    const source = agent?._virtual
      ? 'Virtual coordinator defaults'
      : hasEff
        ? 'Agent effective permissions'
        : 'Session default policy (effective unavailable)';
    const canWrite = Boolean(eff.workspace_write);
    return { eff, hasEff, source, canWrite };
  }

  function renderInspector(snap, agent, hooks) {
    if (!agent) return '';
    const allRuns = (snap.provider_runs || []).filter((r) => r.agent_id === agent.agent_id);
    const allPosts = (snap.posts || []).filter((p) => p.author_agent_id === agent.agent_id).slice().reverse();
    const { eff, source, canWrite } = _permSummary(snap, agent);
    const custom = eff.custom && typeof eff.custom === 'object' ? eff.custom : {};
    const layers = agent.prompt_layers || {};
    const tab = uiState.inspectorTab;
    const isCoord = isCoordAgent(agent);
    const dead = isDeadStatus(agent.status);
    const cluster = agent.cluster_id ? (snap.clusters || []).find((c) => c.cluster_id === agent.cluster_id) : null;
    const team = agent.team_id ? (snap.teams || []).find((t) => t.team_id === agent.team_id) : null;
    const pathTxt = [cluster?.name, team?.name].filter(Boolean).join(' / ') || 'Organization';
    const coach = _isPlayerCoach(snap, agent);
    const lease = _activeLeaseForAgent(snap, agent.agent_id);
    const leaseWork = lease ? (snap.work_items || []).find((w) => w.work_id === lease.work_id) : null;
    const totalTok = allRuns.reduce((s, r) => s + (Number(r.input_tokens) || 0) + (Number(r.output_tokens) || 0), 0) || (Number(agent.tokens_used) || 0);
    const failedRuns = allRuns.filter((r) => r.status && r.status !== 'ok').length;
    const stLbl = dead ? agent.status : agent.status === 'working' ? 'Working' : agent.status === 'waiting' ? 'Waiting' : 'Idle';
    const stCls = dead ? 'eliminated' : agent.status === 'working' ? 'working' : agent.status === 'waiting' ? 'wait' : '';

    const accessChips = [];
    if (coach) accessChips.push('<span class="o2-pill info">Lead + IC</span>');
    accessChips.push(`<span class="o2-pill ${canWrite ? 'ok' : ''}">${canWrite ? 'Write' : 'Read-only'}</span>`);

    const leaseHtml = lease
      ? `<div class="ag-lease-box">` +
          `<div class="ag-subh" style="margin:0 0 3px">Active Lease</div>` +
          `<div class="ag-lease-title">${esc(leaseWork?.title || lease.work_id)}</div>` +
          `<div class="ag-lease-meta"><span>${esc(lease.work_id)} · ${esc(lease.lease_id)}</span><span class="o2-mts">${esc(_timeLeft(lease.expires_at))}</span></div>` +
        `</div>`
      : `<div class="ag-lease-empty">No active lease · ${esc(stLbl)}</div>`;

    const profileHtml = `<aside class="ag-profile">` +
      `<div class="ag-prof-top">` +
        `<span class="ag-prof-av" style="${hexBG(agent.agent_id, isCoord)}" aria-hidden="true">${spriteTag(agent.agent_id, beeArtState(agent.status, false), isCoord)}</span>` +
        `<div class="ag-prof-id">` +
          `<b>@${esc(agent.display_name || agent.agent_id)}</b>` +
          `<span>${esc(roleLabel(agent.role))}</span>` +
          `<span class="ag-prof-path">${esc(pathTxt)}</span>` +
        `</div>` +
        `<span class="hv-rs ${stCls}">${esc(stLbl)}</span>` +
      `</div>` +
      `<div class="ag-prof-chips">${accessChips.join('')}</div>` +
      `<div class="ag-prof-prov"><span class="o2-mts">${esc(agent.provider_id)}</span><span class="ag-model-name">${esc(agent.model_id)}</span></div>` +
      leaseHtml +
      `<div class="ag-prof-stats">` +
        `<div><b>${allRuns.length}</b><span>Runs</span></div>` +
        `<div><b>${fmtTokens(totalTok)}</b><span>Tokens</span></div>` +
        `<div><b class="${failedRuns ? 'bad' : ''}">${failedRuns}</b><span>Failed</span></div>` +
      `</div>` +
    `</aside>`;

    let body = '';
    if (tab === 'transcript') {
      const f = uiState.transcriptFilter || 'all';
      const items = [];
      if (f === 'all' || f === 'runs' || f === 'errors') {
        for (const r of allRuns) {
          if (f === 'errors' && r.status === 'ok') continue;
          items.push({ kind: 'run', ts: r.created_at || '', data: r });
        }
      }
      if (f === 'all' || f === 'posts') {
        for (const p of allPosts) items.push({ kind: 'post', ts: p.created_at || '', data: p });
      }
      items.sort((a, b) => String(b.ts).localeCompare(String(a.ts)));
      const lim = uiState.transcriptLimit || 10;
      const shown = items.slice(0, lim);
      const rowsHtml = shown.length
        ? shown.map((it) => {
          if (it.kind === 'run') {
            const r = it.data;
            const sh = _shortHash(r.receipt_sha256);
            return `<div class="ag-receipt-row" data-testid="agora-receipt-row">` +
              `<div class="ag-receipt-top"><span><b>${esc(r.provider_id)}:${esc(r.model_id)}</b> · <span class="o2-pill ${r.status === 'ok' ? 'ok' : 'bad'}">${esc(r.status)}</span></span>` +
              `<span class="o2-mts">${Number(r.elapsed_ms) || 0}ms · ${fmtTokens((r.input_tokens || 0) + (r.output_tokens || 0))} tok</span></div>` +
              (r.receipt_sha256
                ? `<div class="ag-hash-row"><span class="ag-receipt-hash" title="${esc(r.receipt_sha256)}">SHA-256 ${esc(sh)}</span>` +
                  `<button type="button" class="o2-btn ghost sm" data-copy-text="${esc(r.receipt_sha256)}">Copy</button></div>` +
                  `<details class="ag-hash-det"><summary>Details</summary><div class="ag-receipt-hash full">${esc(r.receipt_sha256)}</div>` +
                  `<div class="o2-mts">in ${Number(r.input_tokens) || 0} · out ${Number(r.output_tokens) || 0} · ${Number(r.elapsed_ms) || 0}ms</div></details>`
                : '') +
              (r.error ? `<div class="o2-mstat bad" style="white-space:normal;overflow-wrap:anywhere">${esc(r.error)}</div>` : '') +
              `</div>`;
          }
          const p = it.data;
          return `<div class="ag-receipt-row">` +
            `<div class="ag-receipt-top"><button type="button" class="ref seq-ref" data-jump-seq="${p.seq}">#${p.seq}</button>` +
            `<span class="o2-pill mono">${esc(p.channel)}</span><span class="spacer"></span><span class="o2-mts">${esc(String(p.created_at || '').slice(11, 19))}</span></div>` +
            `<div class="ag-post-snip">${esc(String(p.body || '').slice(0, 220))}</div></div>`;
        }).join('')
        : `<p class="hv-re">No matching entries.</p>`;
      const moreBtn = items.length > lim
        ? `<button type="button" class="o2-btn" data-act="tr-more">Load ${Math.min(10, items.length - lim)} more (${items.length - lim} remaining)</button>`
        : '';
      const subBar = `<div class="ag-chip-bar" role="group" aria-label="Transcript filter">` +
        [['all', 'All'], ['posts', `Posts ${allPosts.length}`], ['runs', `Runs ${allRuns.length}`], ['errors', `Errors ${failedRuns}`]]
          .map(([k, lbl]) => `<button type="button" class="hv-ltog${f === k ? ' on' : ''}" data-tr-filter="${k}" aria-pressed="${f === k}">${lbl}</button>`)
          .join('') + `</div>`;
      body = `${subBar}<div class="ag-ins-list">${rowsHtml}</div>${moreBtn}`;
    } else if (tab === 'permissions') {
      const toggles = BUILTIN_PERMS.map((k) => {
        const on = Boolean(eff[k]);
        return `<label class="ag-perm-row" title="${esc(k)}"><span class="ag-perm-name">${esc(k)}</span>` +
          `<span class="switch"><input type="checkbox" data-perm-toggle="${esc(k)}" ${on ? 'checked' : ''} ${agent._virtual ? 'disabled' : ''}><span class="switch-track"></span></span></label>`;
      }).join('');
      const customEntries = Object.entries(custom);
      const customHtml = customEntries.length
        ? customEntries.map(([k, v]) =>
          `<span class="o2-pill mono">${esc(k)}=${esc(String(v))}` +
          (agent._virtual ? '' : ` <button type="button" class="o2-btn ghost" style="height:16px;padding:0 3px" data-perm-del="${esc(k)}" title="Delete custom permission">×</button>`) +
          `</span>`,
        ).join('')
        : '<span class="o2-mts">None</span>';
      const immHtml = (snap.immutable_denied_targets || []).map((t) => `<span class="o2-pill mono">🔒 ${esc(t)}</span>`).join('');
      body = `<div class="ag-receipt-row"><div class="ag-receipt-top"><b>${canWrite ? 'Write enabled' : 'Read-only'}</b><span class="o2-mts">${esc(source)}</span></div></div>` +
        `<div><div class="ag-subh">Capabilities</div><div class="ag-perm-grid">${toggles}</div></div>` +
        `<div><div class="ag-subh">Custom Permissions</div><div class="ag-wrap-row">${customHtml}</div>` +
        (agent._virtual ? '' :
          `<div class="ag-inline-form"><input type="text" class="ag-input" id="ag-cperm-k" placeholder="custom_key" value="${esc(uiState.customKey)}">` +
          `<input type="text" class="ag-input sm" id="ag-cperm-v" placeholder="true" value="${esc(uiState.customVal)}">` +
          `<button type="button" class="o2-btn" data-act="perm-add">+ Add</button></div>`) + `</div>` +
        `<div><div class="ag-subh">Immutable Safety Floor (Locked)</div><div class="ag-wrap-row">${immHtml}</div></div>`;
    } else {
      const sha = agent.prompt_sha256 || '';
      const layerKeys = ['L0', 'L1', 'L2', 'L3'];
      const deepestIdx = layerKeys.reduce((acc, k, idx) => (layers[k] ? idx : acc), -1);
      const expAll = Boolean(uiState.promptExpandAll);
      const layersHtml = layerKeys.map((k, idx) => {
        const txt = layers[k] || '';
        const isOpen = expAll || idx === deepestIdx;
        return `<details class="ag-layer"${isOpen ? ' open' : ''}><summary><span>${esc(LAYER_LABELS[k] || k)}</span><span class="o2-mts">${txt ? `${txt.length} chars` : 'Not compiled'}</span></summary>` +
          `<pre>${esc(txt || '(not compiled)')}</pre></details>`;
      }).join('');
      body = `<div class="ag-receipt-row"><div class="ag-receipt-top"><span>Topology: <b>${esc(agent.topology_kind || 'solo')}</b></span>` +
        `<span class="o2-mts">SHA-256 ${esc(sha ? _shortHash(sha) : 'n/a')}</span>` +
        (sha ? `<button type="button" class="o2-btn ghost sm" data-copy-text="${esc(sha)}">Copy</button>` : '') +
        `<button type="button" class="o2-btn ghost sm" data-act="prompt-toggle-all">${expAll ? 'Collapse' : 'Expand all'}</button></div></div>${layersHtml}`;
    }

    return `<section class="hv-card ag-inspector" data-hv-member-inspector data-testid="agora-member-inspector">
      <div class="hv-ch">
        <div class="hv-cht"><span class="o2-mts">Member Inspector · ${esc(pathTxt)}</span></div>
        <button type="button" class="icon-btn" data-act="close-ins" title="Close inspector" aria-label="Close inspector">
          <svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>
        </button>
      </div>
      <div class="ag-ins-layout">
        ${profileHtml}
        <div class="ag-ins-content">
          <div class="ag-ins-bar">
            <div class="hv-inspect-tabs cols-3" role="tablist" aria-label="Inspector sections">
              <button type="button" role="tab" class="${tab === 'transcript' ? 'on' : ''}" data-ins-tab="transcript" aria-selected="${tab === 'transcript'}">Transcript</button>
              <button type="button" role="tab" class="${tab === 'permissions' ? 'on' : ''}" data-ins-tab="permissions" aria-selected="${tab === 'permissions'}">Permissions</button>
              <button type="button" role="tab" class="${tab === 'prompt' ? 'on' : ''}" data-ins-tab="prompt" aria-selected="${tab === 'prompt'}">Prompt</button>
            </div>
          </div>
          <div class="ag-ins-body" role="tabpanel">${body}</div>
        </div>
      </div>
    </section>`;
  }

  function renderMembers(snap, el, hooks = {}) {
    if (!snap || !el) return;
    const closed = isSessionClosed(snap.session);
    const agents = snap.agents || [];
    const clustersById = new Map((snap.clusters || []).map((c) => [c.cluster_id, c]));
    const teamsById = new Map((snap.teams || []).map((t) => [t.team_id, t]));
    const lastBy = lastPostByAgent(snap);
    const coord = findCoordinator(snap);
    const workers = agents.filter((a) => !isCoordAgent(a));
    const q = uiState.memberSearch.trim().toLowerCase();

    const matchesSearch = (a) => {
      if (!q) return true;
      const cname = a.cluster_id ? (clustersById.get(a.cluster_id)?.name || a.cluster_id) : '';
      const tname = a.team_id ? (teamsById.get(a.team_id)?.name || a.team_id) : '';
      return `${a.agent_id} ${a.display_name} ${a.role} ${a.provider_id} ${a.model_id} ${a.status} ${cname} ${tname}`.toLowerCase().includes(q);
    };

    const rowHtml = (a) => {
      const isCoord = isCoordAgent(a);
      const dead = isDeadStatus(a.status);
      const st = beeArtState(a.status, closed);
      const dot = !closed && !dead && (a.status === 'working' || a.status === 'waiting')
        ? `<i class="o2-mavd ${a.status === 'waiting' ? 'waiting_on' : ''}" aria-hidden="true"></i>` : '';
      const lp = lastBy.get(a.agent_id);
      const statCls = dead ? 'bad' : a.status === 'working' ? 'info' : a.unread_mentions > 0 ? 'warn' : '';
      const statLbl = isCoord ? `Coordinator · ${a.status}` : (a.status === 'eliminated' ? 'Eliminated' : a.status === 'retired' ? 'Retired' : a.status === 'working' ? 'Working' : a.unread_mentions > 0 ? `${a.unread_mentions} unread` : a.role);
      const tags = [`<span class="o2-mtag mono">${esc(a.provider_id)}:${esc(a.model_id)}</span>`];
      if (a.cluster_id) tags.push(`<span class="o2-mtag">${esc(clustersById.get(a.cluster_id)?.name || a.cluster_id)}</span>`);
      if (a.team_id) {
        const tm = teamsById.get(a.team_id);
        tags.push(`<span class="o2-mtag">${tm?.private_room_enabled ? '🔒 ' : ''}${esc(tm?.name || a.team_id)}</span>`);
      }
      const line = lp ? String(lp.body || '').replace(/\s+/g, ' ').slice(0, 120) : (a.brief || '');
      const nowHtml = !closed && !dead && a.status === 'working' && line
        ? `<div class="o2-mnow o2-mact">${shimmerHtml(line)}</div>`
        : (line ? `<div class="o2-mnow">${esc(line)}</div>` : '');
      const sel = uiState.selectedAgentId === a.agent_id;
      const rightMeta = [a.tokens_used > 0 ? `${fmtTokens(a.tokens_used)} tok` : '', lp ? `#${lp.seq}` : ''].filter(Boolean).join(' · ');

      return `<article class="o2-mrow bees ${dead ? 'retired' : ''} ${sel ? 'selected' : ''}" data-select-agent="${esc(a.agent_id)}" data-testid="agora-member-row">
        <span class="o2-mav bee" style="${hexBG(a.agent_id, isCoord)}" aria-hidden="true">${spriteTag(a.agent_id, st, isCoord)}${dot}</span>
        <div class="o2-mcol">
          <header class="o2-mhead">
            <span class="o2-mwho"><span class="o2-mauth">@${esc(a.display_name || a.agent_id)}</span><span class="o2-mstat ${statCls}">${esc(statLbl)}</span></span>
            <span class="o2-mright">${rightMeta ? `<span class="o2-mts">${esc(rightMeta)}</span>` : ''}</span>
          </header>
          <div class="o2-mtags">${tags.join('')}</div>
          ${nowHtml}
        </div>
      </article>`;
    };

    const searchIcon = `<svg class="icon" width="15" height="15" viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.25" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="m10.25 10.25 3.25 3.25" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>`;
    const topBar = `<div class="o2-mtop">
      <label class="o2-msearch">${searchIcon}<input type="search" class="o2-msin" id="ag-msearch" placeholder="Search members, model, cluster…" aria-label="Search members" value="${esc(uiState.memberSearch)}"></label>
      <div class="segmented" role="group" aria-label="Group members">
        <button type="button" class="${uiState.memberGroupBy === 'status' ? 'on' : ''}" data-mgrp="status" aria-pressed="${uiState.memberGroupBy === 'status'}">By Status</button>
        <button type="button" class="${uiState.memberGroupBy === 'cluster' ? 'on' : ''}" data-mgrp="cluster" aria-pressed="${uiState.memberGroupBy === 'cluster'}">By Cluster</button>
      </div>
    </div>`;

    const visWorkers = workers.filter(matchesSearch);
    const liveWorkers = visWorkers.filter((a) => !isDeadStatus(a.status));
    const deadWorkers = visWorkers.filter((a) => isDeadStatus(a.status));

    let groupsHtml = '';
    if (uiState.memberGroupBy === 'cluster') {
      for (const c of snap.clusters || []) {
        const list = liveWorkers.filter((a) => a.cluster_id === c.cluster_id);
        if (!list.length) continue;
        groupsHtml += `<section class="o2-mgroup"><h3 class="o2-msec"><span>${esc(c.name)} · ${esc(c.posture_mode)}</span><em>${list.length}</em></h3><div class="o2-mlist">${list.map(rowHtml).join('')}</div></section>`;
      }
      const unclustered = liveWorkers.filter((a) => !a.cluster_id);
      if (unclustered.length) {
        groupsHtml += `<section class="o2-mgroup"><h3 class="o2-msec"><span>Standalone / Flat</span><em>${unclustered.length}</em></h3><div class="o2-mlist">${unclustered.map(rowHtml).join('')}</div></section>`;
      }
    } else {
      const active = liveWorkers.filter((a) => !closed && (a.status === 'working' || a.unread_mentions > 0));
      const standby = liveWorkers.filter((a) => closed || (a.status !== 'working' && !a.unread_mentions));
      if (active.length) {
        groupsHtml += `<section class="o2-mgroup"><h3 class="o2-msec"><span>Active</span><em>${active.length}</em></h3><div class="o2-mlist">${active.map(rowHtml).join('')}</div></section>`;
      }
      if (standby.length) {
        groupsHtml += `<section class="o2-mgroup"><h3 class="o2-msec"><span>Standing by</span><em>${standby.length}</em></h3><div class="o2-mlist">${standby.map(rowHtml).join('')}</div></section>`;
      }
    }

    const retOpen = uiState.retiredOpen || Boolean(q);
    const retiredHtml = deadWorkers.length
      ? `<section class="o2-mgroup o2-mretgrp ${retOpen ? 'open' : ''}">
          <button type="button" class="o2-mret" data-act="toggle-retired" aria-expanded="${retOpen}">
            <span>Retired / Eliminated</span><em>${deadWorkers.length}</em><span class="o2-chev" aria-hidden="true"></span>
          </button>
          ${retOpen ? `<div class="o2-mlist">${deadWorkers.map(rowHtml).join('')}</div>` : ''}
        </section>`
      : '';

    const selectedAgent = uiState.selectedAgentId
      ? (uiState.selectedAgentId === coord.agent_id ? coord : agents.find((a) => a.agent_id === uiState.selectedAgentId))
      : null;
    const inspectorHtml = selectedAgent ? renderInspector(snap, selectedAgent, hooks) : '';

    // Preserve search input focus/cursor if user is typing
    const activeSearch = document.activeElement?.id === 'ag-msearch';
    const selStart = activeSearch ? document.activeElement.selectionStart : null;

    el.innerHTML = `<div class="pane embedded"><div class="o2 o2-members">${topBar}` +
      `<section class="o2-mgroup o2-mcoord">${rowHtml(coord)}</section>` +
      `${groupsHtml}${retiredHtml}${inspectorHtml}</div></div>`;
    paintSprites(el);
    snapBees(el);

    const searchEl = el.querySelector('#ag-msearch');
    if (searchEl) {
      if (activeSearch && selStart != null) { searchEl.focus(); searchEl.setSelectionRange(selStart, selStart); }
      searchEl.oninput = () => { uiState.memberSearch = searchEl.value; renderMembers(snap, el, hooks); };
    }
    const ck = el.querySelector('#ag-cperm-k');
    const cv = el.querySelector('#ag-cperm-v');
    if (ck) ck.oninput = () => { uiState.customKey = ck.value; };
    if (cv) cv.oninput = () => { uiState.customVal = cv.value; };

    el.onchange = (e) => {
      const chk = e.target.closest('[data-perm-toggle]');
      if (!chk || !selectedAgent || selectedAgent._virtual) return;
      const key = chk.dataset.permToggle;
      hooks.onManagePermission?.({
        session_id: snap.active_session_id,
        target_kind: 'agent',
        target_id: selectedAgent.agent_id,
        action: chk.checked ? 'grant' : 'revoke',
        permissions: { [key]: chk.checked },
        actor: 'coordinator',
        reason: 'Toggled in Agora Members Inspector',
      });
    };

    el.onclick = (e) => {
      const mgrp = e.target.closest('[data-mgrp]');
      if (mgrp) { uiState.memberGroupBy = mgrp.dataset.mgrp; renderMembers(snap, el, hooks); return; }
      const insTab = e.target.closest('[data-ins-tab]');
      if (insTab) { uiState.inspectorTab = insTab.dataset.insTab; renderMembers(snap, el, hooks); return; }
      const jump = e.target.closest('[data-jump-seq]');
      if (jump) { hooks.onJumpSeq?.(Number(jump.dataset.jumpSeq)); return; }
      const del = e.target.closest('[data-perm-del]');
      if (del && selectedAgent && !selectedAgent._virtual) {
        hooks.onManagePermission?.({
          session_id: snap.active_session_id,
          target_kind: 'agent',
          target_id: selectedAgent.agent_id,
          action: 'delete_custom',
          permissions: { [del.dataset.permDel]: true },
          actor: 'coordinator',
          reason: 'Removed in Agora Members Inspector',
        });
        return;
      }
      const copyBtn = e.target.closest('[data-copy-text]');
      if (copyBtn) {
        const orig = copyBtn.textContent;
        copyTextSafe(copyBtn.dataset.copyText || '').then((ok) => {
          if (!copyBtn.isConnected) return;
          copyBtn.textContent = ok ? 'Copied' : 'Copy failed';
          setTimeout(() => { if (copyBtn.isConnected) copyBtn.textContent = orig; }, 1200);
        });
        return;
      }
      const trf = e.target.closest('[data-tr-filter]');
      if (trf) { uiState.transcriptFilter = trf.dataset.trFilter; uiState.transcriptLimit = 10; renderMembers(snap, el, hooks); return; }
      const actEl = e.target.closest('[data-act]');
      if (actEl) {
        const act = actEl.dataset.act;
        if (act === 'tr-more') { uiState.transcriptLimit = (uiState.transcriptLimit || 10) + 10; renderMembers(snap, el, hooks); return; }
        if (act === 'prompt-toggle-all') { uiState.promptExpandAll = !uiState.promptExpandAll; renderMembers(snap, el, hooks); return; }
        if (act === 'toggle-retired') { uiState.retiredOpen = !uiState.retiredOpen; renderMembers(snap, el, hooks); return; }
        if (act === 'close-ins') { uiState.selectedAgentId = null; renderMembers(snap, el, hooks); return; }
        if (act === 'perm-add' && selectedAgent && uiState.customKey.trim()) {
          const rawV = uiState.customVal.trim();
          const val = rawV === 'true' ? true : rawV === 'false' ? false : rawV;
          hooks.onManagePermission?.({
            session_id: snap.active_session_id,
            target_kind: 'agent',
            target_id: selectedAgent.agent_id,
            action: 'create_custom',
            permissions: { [uiState.customKey.trim()]: val },
            actor: 'coordinator',
            reason: 'Added in Agora Members Inspector',
          });
          uiState.customKey = '';
          return;
        }
      }
      const row = e.target.closest('[data-select-agent]');
      if (row) {
        const aid = row.dataset.selectAgent;
        uiState.selectedAgentId = uiState.selectedAgentId === aid ? null : aid;
        renderMembers(snap, el, hooks);
      }
    };
  }

  /* ================= Tactical Honeycomb Archipelago Engine (P5 / Option A) ================= */
  const HV = {
    host: null,
    root: null,
    key: '',
    sessionId: null,
    beam: null,
    ro: null,
    args: null,
    zoom: 1,
    zmax: 1,
    level: 'L0', // 'L0' (World) | 'L1' (Cluster) | 'L2' (Team)
    focusClusterId: null,
    focusTeamId: null,
    selClusterId: null,
    selTeamId: null,
    showRelations: false,
    showDeps: false,
    showMentions: false,
    layoutCache: new Map(), // key -> deterministic honeycomb coordinates
    cardHtml: null,
    dragged: false,
    inspect: {
      scopeKey: '',
      tab: 'overview', // 'overview' | 'members' | 'work' | 'signals'
      memberQuery: '',
      memberFilter: 'all', // 'all' | 'working' | 'waiting' | 'idle'
      signalFilter: 'open', // 'open' | 'defense' | 'retest' | 'closed'
      closedScopeKey: '',
      reviewOpen: false,
    },
  };

  const DF={sessionId:null,seenSeq:-1,activeEvent:null,queue:[],generation:0,timerId:0,focusFactionId:null,inspectSeq:null,geomById:{},agentPos:{},badgeBoxes:[],renderedFxSeq:null,renderedFxLayout:''};
  const _DF_LBL={attack:'⚔ ATTACK',defense:'🛡 DEFENSE',counter:'↺ COUNTER',proposal:'★ PROPOSAL',agreement:'✓ AGREE',surrender:'⚑ SURRENDER',elimination:'✕ OUT',conclusion:'★ CONCLUDED'};
  const _dfLbl=(a)=>_DF_LBL[String(a||'').toLowerCase()]||String(a||'').toUpperCase();
  const _dfCM=(s)=>{const m=new Map();(s?.clusters||[]).slice().sort((a,b)=>String(a.cluster_id).localeCompare(String(b.cluster_id))).forEach((c,i)=>m.set(c.cluster_id,`var(--df-c${i%6})`));return m;};
  const _dfFC=(s,id)=>(id&&_dfCM(s).get(id))||'var(--sw-fg-muted)';
  const _dfEx=(p,am)=>{if(!p)return null;const c=p.combat||p.metadata?.combat,fm=(sc)=>{for(const m of p.mentions||[]){const r=String(m.raw_token||'');if(r.startsWith('@cluster:')){const k=r.slice(9).trim();if(k&&k!==sc)return{da:'',dc:k};}if(m.target_agent_id){const ta=String(m.target_agent_id),tc=String(am?.get(ta)?.cluster_id||'');if(tc&&tc!==sc)return{da:ta,dc:tc};}}return{da:'',dc:''};};if(c?.action){const sa=String(c.source_agent_id||p.author_agent_id||''),sc=String(c.source_cluster_id||am?.get(sa)?.cluster_id||''),act=String(c.action).toLowerCase();let da=String(c.target_agent_id||''),dc=String(c.target_cluster_id||(da?am?.get(da)?.cluster_id:'')||'');if(!dc&&(act==='attack'||act==='counter')){const mt=fm(sc);if(!da)da=mt.da;dc=mt.dc;}return{seq:+p.seq||0,action:act,srcAgent:sa,srcCluster:sc,dstAgent:da,dstCluster:dc,body:String(p.body||'')};}const pt=String(p.post_type||'').toLowerCase();if(!['attack','defense','counter','surrender','elimination','conclusion','proposal','agreement'].includes(pt))return null;const sa=String(p.author_agent_id||''),sc=String(am?.get(sa)?.cluster_id||''),mt=(pt==='attack'||pt==='counter')?fm(sc):{da:'',dc:''};return{seq:+p.seq||0,action:pt,srcAgent:sa,srcCluster:sc,dstAgent:mt.da,dstCluster:mt.dc,body:String(p.body||'')};};
  const _dfPill=(x,y,a)=>{const t=_dfLbl(a),w=Math.max(64,Math.round(t.length*6.5+14));return`<g class="df-fx-pill ${esc(a)}" transform="translate(${x.toFixed(1)},${y.toFixed(1)})"><rect class="df-fx-pill-bg ${esc(a)}" x="${(-w/2).toFixed(1)}" y="-10" width="${w}" height="20" rx="10"/><text class="df-fx-pill-tx ${esc(a)}" x="0" y=".5">${esc(t)}</text></g>`;};
  const _dfCancel=()=>{DF.generation++;if(DF.timerId){clearTimeout(DF.timerId);DF.timerId=0;}DF.queue.length=0;};
  const _dfStill=()=>typeof window.matchMedia==='function'&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const _dfPlacePill=(fx,a,cands,avoid)=>{
    const t=_dfLbl(a),w=Math.max(64,Math.round(t.length*6.5+14)),vb=(fx.ownerSVGElement?.getAttribute('viewBox')||'').split(/\s+/).map(Number),vw=vb[2]||9999,vh=vb[3]||9999;
    for(const[cx,cy]of cands){const bx={x:cx-w/2,y:cy-10,w,h:20};if(bx.x>=4&&bx.x+bx.w<=vw-4&&bx.y>=4&&bx.y+bx.h<=vh-4&&!avoid.some((o)=>_rectsOverlap(bx,o,4)))return _dfPill(cx,cy,a);}
    return'';
  };
  const _dfDrawFx=()=>{
    const fx=HV.root?.querySelector('.df-effects');if(!fx)return;
    if(HV.level!=='L0'){fx.innerHTML='';DF.renderedFxSeq=null;DF.renderedFxLayout='';return;}
    const ev=DF.activeEvent;if(!ev){fx.innerHTML='';DF.renderedFxSeq=null;DF.renderedFxLayout='';return;}
    const layoutSig=fx.ownerSVGElement?.getAttribute('viewBox')||'';
    const still=_dfStill(),ga=ev.srcCluster?DF.geomById[ev.srcCluster]:null,gb=ev.dstCluster?DF.geomById[ev.dstCluster]:null;let h='';
    const hulls=Object.values(DF.geomById||{}).map((g)=>({x:g.bounds.minX,y:g.bounds.minY,w:g.bounds.maxX-g.bounds.minX,h:g.bounds.maxY-g.bounds.minY})),avoid=(DF.badgeBoxes||[]).concat(hulls);
    const nodeCands=(g)=>[[g.cx,Math.max(14,g.bounds.minY-14)],[g.cx,g.bounds.maxY+26],[g.cx,g.bounds.minY-30]];
    if((ev.action==='attack'||ev.action==='counter')&&ga&&gb&&ga!==gb){
      const p1=_pickPortEdge(ga,gb.cx,gb.cy,4),p2=_pickPortEdge(gb,ga.cx,ga.cy,8),dx=p2.x-p1.x,dy=p2.y-p1.y,l=Math.hypot(dx,dy)||1,bow=Math.min(20,l*.16);
      const mx=(p1.x+p2.x)/2-(dy/l)*bow,my=(p1.y+p2.y)/2+(dx/l)*bow,d=`M${p1.x.toFixed(1)} ${p1.y.toFixed(1)} Q${mx.toFixed(1)} ${my.toFixed(1)} ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
      const ic=ev.action==='counter',dl=ic&&!still?180:0,hd=ic&&!still?510:(still?0:310);
      if(ic){const sh=_buildHexShield(ga,gb.cx,gb.cy,7);if(sh.path)h+=`<path class="df-guard counter" pathLength="1" d="${sh.path}"/>`;}
      h+=`<path class="df-shot ${ev.action}" pathLength="1" style="--df-delay:${dl}ms" d="${d}"/>`+(still?'':`<path class="df-spark" pathLength="1" style="--df-delay:${dl}ms" d="${d}"/>`);
      const tx=p2.x-mx,ty=p2.y-my,tl=Math.hypot(tx,ty)||1,ux=tx/tl,uy=ty/tl,bx=p2.x-ux*9,by=p2.y-uy*9;
      h+=`<path class="df-head ${ev.action}" style="--df-head-delay:${hd}ms" d="M${p2.x.toFixed(1)} ${p2.y.toFixed(1)}L${(bx-uy*4.5).toFixed(1)} ${(by+ux*4.5).toFixed(1)}L${(bx+uy*4.5).toFixed(1)} ${(by-ux*4.5).toFixed(1)}Z"/>`+(still?'':`<path class="df-impact ${ev.action}" style="--df-head-delay:${hd}ms" d="${gb.hullPath}"/>`);
      const nx=-dy/l,ny=dx/l,cs=[];for(const off of[-26,26,-42,42,0])for(const t of[.5,.32,.68])cs.push([(1-t)*(1-t)*p1.x+2*(1-t)*t*mx+t*t*p2.x+nx*off,(1-t)*(1-t)*p1.y+2*(1-t)*t*my+t*t*p2.y+ny*off]);
      h+=_dfPlacePill(fx,ev.action,cs,avoid);
    }else if((ev.action==='attack'||ev.action==='counter')&&ga){h+=_dfPlacePill(fx,ev.action,nodeCands(ga),avoid);}
    else if(ev.action==='defense'&&ga){if(gb&&gb!==ga){const sh=_buildHexShield(ga,gb.cx,gb.cy,7);if(sh.path)h+=`<path class="df-guard" pathLength="1" d="${sh.path}"/>`;}else h+=`<path class="df-guard" pathLength="1" d="${ga.hullPath}"/>`;h+=_dfPlacePill(fx,'defense',nodeCands(ga),avoid);}
    else if(ev.action==='surrender'){const pos=(ev.srcAgent&&DF.agentPos[ev.srcAgent])||(ga?{x:ga.cx,y:ga.cy}:null);if(pos)h+=`<circle class="df-surrender-ring" cx="${pos.x.toFixed(1)}" cy="${pos.y.toFixed(1)}" r="16"/>`;if(ga)h+=_dfPlacePill(fx,'surrender',nodeCands(ga),avoid);}
    else if(ev.action==='elimination'&&gb){if(!still){gb.exposedEdges.slice(0,6).forEach((e)=>{h+=`<line class="df-fragment" x1="${e.x1.toFixed(1)}" y1="${e.y1.toFixed(1)}" x2="${e.x2.toFixed(1)}" y2="${e.y2.toFixed(1)}" style="--dx:${(e.nx*18).toFixed(1)}px;--dy:${(e.ny*18).toFixed(1)}px"/>`;});}h+=_dfPlacePill(fx,'elimination',nodeCands(gb),avoid);}
    else if(['proposal','agreement','conclusion'].includes(ev.action)&&ga){h+=_dfPlacePill(fx,ev.action,nodeCands(ga),avoid);}
    fx.innerHTML=h;
    DF.renderedFxSeq=ev.seq??null;
    DF.renderedFxLayout=layoutSig;
  };
  const _dfIsLive=()=>HV.args?.replayIdx==null&&DF.inspectSeq==null;
  const _dfDrain=()=>{
    DF.timerId=0;if(!DF.queue.length)return;const ev=DF.queue.shift(),gen=DF.generation;DF.activeEvent=ev;DF.renderedFxSeq=null;_dfDrawFx();_dfRenderHud();HV.args?.hooks?.onDogfightSpotlight?.(ev.seq,_dfIsLive());
    const dur=_dfStill()?180:(ev.action==='counter'?1800:1450);
    DF.timerId=setTimeout(()=>{DF.timerId=0;if(gen===DF.generation)_dfDrain();},dur);
  };
  const _dfEnqueue=(ev,imm=false)=>{
    if(!ev)return;if(imm){_dfCancel();DF.activeEvent=ev;DF.renderedFxSeq=null;_dfDrawFx();_dfRenderHud();HV.args?.hooks?.onDogfightSpotlight?.(ev.seq,_dfIsLive());return;}
    const cr=['surrender','elimination','conclusion'];
    if(DF.queue.length>=6){const i=DF.queue.findIndex((x)=>!cr.includes(x.action));if(i>=0)DF.queue.splice(i,1);else if(!cr.includes(ev.action))return;}
    DF.queue.push(ev);if(!DF.timerId)_dfDrain();
  };
  const _dfRenderHud=()=>{
    const hud=HV.root?.querySelector('.df-hud');if(!hud||!HV.args?.snap)return;
    const{snap,replayIdx,posts}=HV.args,isDf=String(snap.session?.preset||'').toLowerCase()==='dogfight';hud.hidden=!isDf||HV.level!=='L0';if(!isDf||HV.level!=='L0')return;
    const df=snap.dogfight||{},rs=computeReplayState(snap,replayIdx,posts),cm=_dfCM(snap);
    const nm=new Map((snap.clusters||[]).map((c)=>[c.cluster_id,c.name])),am=new Map((snap.agents||[]).map((a)=>[a.agent_id,a.display_name||a.agent_id]));
    const chips=(df.factions||[]).map((f)=>{const cst=rs.clusters.get(f.cluster_id),st=replayIdx!=null&&cst?.standing!=null?cst.standing:f.standing,out=st<=0&&f.roster_size>0,win=replayIdx==null&&df.victor?.cluster_id===f.cluster_id,foc=DF.focusFactionId===f.cluster_id;
      return`<button type="button" class="df-chip${out?' out':''}${win?' victor':''}${foc?' focus':''}" style="--df-accent:${cm.get(f.cluster_id)||'var(--o2-muted)'}" data-df-focus="${esc(f.cluster_id)}" aria-pressed="${foc}" data-testid="agora-df-chip"><span class="df-dot"></span><b>${esc(_clipText(f.name,12))}</b><span class="df-st">${out?'⚑ OUT':win?`★ ${st}`:st}</span></button>`;}).join('');
    const tb=df.terminal&&replayIdx==null?`<span class="df-term-pill${df.status==='STOPPED'?' stopped':''}">${esc(df.status.replace('_',' '))}${df.victor?` · ${esc(df.victor.name)}`:df.proposal_seq?` · #${df.proposal_seq}`:''}</span>`:'';
    const ev=DF.activeEvent,lv=replayIdx==null&&DF.inspectSeq==null,lp=lv?`<span class="df-live-pill"><i class="df-live-dot"></i>LIVE</span>`:'';
    let sp=`<div class="df-spotlight" data-testid="agora-dogfight-spotlight"><div class="df-sp-top">${lp}<span class="df-sp-route">Arena ready — awaiting next combat exchange</span></div><div class="df-sp-ex">Click a faction chip to focus its arrows.</div></div>`;
    if(ev){const fn=(c,a)=>{const cn=nm.get(c)||c,an=am.get(a)||a;return an&&cn&&an.toLowerCase().startsWith(cn.toLowerCase()+':')?an:[cn,an].filter(Boolean).join(':');},sl=fn(ev.srcCluster,ev.srcAgent),dl=fn(ev.dstCluster,ev.dstAgent),rt=dl?`${sl} → ${dl}`:(sl||'Arena');
      const ac=(ev.srcCluster&&cm.get(ev.srcCluster))||(ev.action==='elimination'?'var(--df-ko)':'var(--o2-muted)'),rb=!lv?`<button type="button" class="df-sp-ret" data-df-live="1">Return to live</button>`:'';
      sp=`<div class="df-spotlight" style="--df-accent:${ac}" data-testid="agora-dogfight-spotlight"><div class="df-sp-top">${lp}<span class="df-badge ${esc(ev.action)}">${esc(_dfLbl(ev.action))}</span><span class="df-sp-route">${esc(rt)}</span>${ev.seq?`<button type="button" class="ref seq-ref" data-jump-seq="${ev.seq}">#${ev.seq}</button>`:''}${rb}</div><div class="df-sp-ex">${esc(String(ev.body||'').replace(/\s+/g,' ').slice(0,260))}</div></div>`;}
    hud.innerHTML=`<div class="df-survivors" data-testid="agora-dogfight-survivors">${chips}${tb}</div>${sp}`;
  };
  const _dfFactionColorMap=_dfCM,_dfExtractEvent=_dfEx,_dfCancelAnim=_dfCancel,_dfDrawEffects=_dfDrawFx,_dfEnqueueEvent=_dfEnqueue;

  /* ================= Expert System Org Mention Choreography ================= */
  const ORG_MAX_ARCS = 4;
  const ORG_MAX_QUEUE = 6;
  const ORG = {
    sessionId: null,
    seenSeq: -1,
    activeEvent: null,
    queue: [],
    generation: 0,
    timerId: 0,
    structSig: '',
    layoutSig: '',
    contentHtml: '',
    renderedLiveKey: '',
    renderedHistKey: '',
    hoverNodeKey: '',
  };
  const _orgStill = () => typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const _orgCancelAnim = () => {
    ORG.generation++;
    if (ORG.timerId) { clearTimeout(ORG.timerId); ORG.timerId = 0; }
    ORG.queue.length = 0;
  };
  const _orgGet = (mapOrObj, key) => {
    if (!mapOrObj || !key) return undefined;
    if (typeof mapOrObj.get === 'function') return mapOrObj.get(key);
    return Object.prototype.hasOwnProperty.call(mapOrObj, key) ? mapOrObj[key] : undefined;
  };

  function _orgExtractMentionEvent(post, agentById, teams) {
    if (!post || String(post.post_type || 'message').toLowerCase() === 'system' || post.author_kind === 'system') return null;
    const mentions = Array.isArray(post.mentions) ? post.mentions : [];
    if (!mentions.length) return null;

    const channel = String(post.channel || '#public');
    const isInternal = channel.startsWith('#cluster:') || channel.startsWith('#team:');
    const teamList = Array.isArray(teams) ? teams : (teams && typeof teams.values === 'function' ? [...teams.values()] : []);
    const teamById = new Map(teamList.map((t) => [t.team_id, t]));

    let srcKind = 'agent';
    let srcAgent = '';
    let srcCluster = '';
    let srcTeam = '';
    if (post.author_kind === 'user') {
      srcKind = 'ceo';
    } else if (post.author_agent_id) {
      srcAgent = String(post.author_agent_id);
      const sa = _orgGet(agentById, srcAgent);
      if (sa && isCoordAgent(sa)) srcKind = 'coordinator';
      else if (srcAgent === 'coordinator') srcKind = 'coordinator';
      srcCluster = String(sa?.cluster_id || '');
      srcTeam = String(sa?.team_id || '');
    } else {
      return null;
    }

    let isBroadcast = false;
    const targets = [];
    const seenTargetKeys = new Set();
    for (const m of mentions) {
      if (!m) continue;
      const mKind = String(m.mention_kind || '').toLowerCase();
      const raw = String(m.raw_token || '');
      if (mKind === 'all' || raw.toLowerCase() === '@all') isBroadcast = true;
      let tAgent = String(m.target_agent_id || '');
      let tCluster = '';
      let tTeam = '';
      let kind = 'agent';
      if (tAgent) {
        const ta = _orgGet(agentById, tAgent);
        tCluster = String(ta?.cluster_id || '');
        tTeam = String(ta?.team_id || '');
        if ((ta && isCoordAgent(ta)) || tAgent === 'coordinator') kind = 'coordinator';
      } else if (raw.startsWith('@cluster:') || mKind === 'cluster') {
        tCluster = String(m.target_cluster_id || raw.slice(9)).trim();
        kind = 'cluster';
      } else if (raw.startsWith('@team:') || mKind === 'team') {
        tTeam = String(m.target_team_id || raw.slice(6)).trim();
        tCluster = String(teamById.get(tTeam)?.cluster_id || '');
        kind = 'team';
      } else {
        continue;
      }
      if (!tAgent && !tCluster && !tTeam) continue;
      if (srcKind === 'agent' && tAgent && tAgent === srcAgent) continue;
      if (srcKind === 'coordinator' && kind === 'coordinator') continue;
      const tk = `${kind}|${tAgent}|${tCluster}|${tTeam}`;
      if (seenTargetKeys.has(tk)) continue;
      seenTargetKeys.add(tk);
      targets.push({ agentId: tAgent, clusterId: tCluster, teamId: tTeam, kind, rawToken: raw, isBroadcast: mKind === 'all' || raw.toLowerCase() === '@all' });
    }
    if (!targets.length) return null;

    return {
      seq: Number(post.seq) || 0,
      channel,
      isInternal,
      postType: String(post.post_type || 'message').toLowerCase(),
      srcKind,
      srcAgent,
      srcCluster,
      srcTeam,
      targets,
      isBroadcast,
      excerpt: String(post.body || '').replace(/\s+/g, ' ').trim().slice(0, 140),
      createdAt: String(post.created_at || ''),
    };
  }

  function _orgNodeRefForActor(kind, agentId, clusterId, teamId, level, focusClusterId, focusTeamId) {
    if (level === 'L0') {
      if (kind === 'ceo') return { key: 'ceo', attr: 'ceo', id: '1', label: 'CEO' };
      if (kind === 'coordinator') return { key: 'coord', attr: 'root', id: 'coord', label: 'Coordinator' };
      if (clusterId) return { key: `dept:${clusterId}`, attr: 'dept', id: clusterId, label: clusterId };
      if (agentId) return { key: `member:${agentId}`, attr: 'member', id: agentId, label: agentId };
      return null;
    }
    if (level === 'L1') {
      if (focusClusterId && clusterId === focusClusterId) {
        if (teamId) return { key: `team:${teamId}`, attr: 'team', id: teamId, label: teamId };
        return { key: 'root', attr: 'root', id: 'root', label: focusClusterId };
      }
      if (kind === 'ceo' || kind === 'coordinator') return { key: 'root', attr: 'root', id: 'root', label: kind === 'ceo' ? 'CEO' : 'Coordinator' };
      return null;
    }
    if (level === 'L2') {
      if (agentId && (!focusClusterId || !clusterId || clusterId === focusClusterId) && (!focusTeamId || !teamId || teamId === focusTeamId || focusTeamId === '_default' || focusTeamId === '_unassigned')) {
        return { key: `member:${agentId}`, attr: 'member', id: agentId, label: agentId };
      }
      return null;
    }
    return null;
  }

  function _orgResolveRoutes(ev, level = 'L0', focusClusterId = null, focusTeamId = null, maxArcs = ORG_MAX_ARCS) {
    if (!ev) return [];
    const src = _orgNodeRefForActor(ev.srcKind, ev.srcAgent, ev.srcCluster, ev.srcTeam, level, focusClusterId, focusTeamId);
    if (!src) return [];

    // Board isolation: internal #cluster:* / #team:* rooms NEVER draw cross-department arcs on L0.
    if (ev.isInternal && level === 'L0') {
      return [{ kind: 'intra', from: src, to: src, isBroadcast: false, targetAgentIds: [], isInternal: true }];
    }

    // Prioritize direct mentions ahead of @all fan-out targets.
    const ordered = ev.targets.slice().sort((a, b) => (a.isBroadcast ? 1 : 0) - (b.isBroadcast ? 1 : 0));
    const arcsByPair = new Map();
    let hasIntra = false;
    for (const t of ordered) {
      const dst = _orgNodeRefForActor(t.kind, t.agentId, t.clusterId, t.teamId, level, focusClusterId, focusTeamId);
      if (!dst) continue;
      if (dst.key === src.key) {
        hasIntra = true;
        continue;
      }
      const pk = `${src.key}->${dst.key}`;
      const existing = arcsByPair.get(pk);
      if (existing) {
        if (t.agentId && !existing.targetAgentIds.includes(t.agentId)) existing.targetAgentIds.push(t.agentId);
        if (!t.isBroadcast) existing.isBroadcast = false;
      } else {
        arcsByPair.set(pk, {
          kind: 'arc',
          from: src,
          to: dst,
          isBroadcast: Boolean(t.isBroadcast),
          targetAgentIds: t.agentId ? [t.agentId] : [],
          isInternal: Boolean(ev.isInternal),
        });
      }
    }
    const routes = [...arcsByPair.values()].slice(0, Math.max(1, maxArcs));
    if (!routes.length && hasIntra) {
      routes.push({ kind: 'intra', from: src, to: src, isBroadcast: false, targetAgentIds: [], isInternal: Boolean(ev.isInternal) });
    }
    return routes;
  }

  function _orgComputeArcPath(fromBox, toBox, opts = {}) {
    if (!fromBox || !toBox) return null;
    const stageW = Number(opts.stageW) || 600;
    const compact = Boolean(opts.compact);
    const idx = Number(opts.edgeIndex) || 0;
    const bowExtra = Math.min(24, idx * 7);

    let sx, sy, ex, ey, cx, cy;
    if (compact) {
      // Mobile/narrow stacked layout: route cleanly along the right outer gutter.
      sx = fromBox.right;
      sy = fromBox.cy;
      ex = toBox.right;
      ey = toBox.cy;
      const gutterX = Math.max(sx, ex, stageW - 22) + 14 + bowExtra * 0.6;
      cx = Math.min(stageW + 18, gutterX);
      cy = (sy + ey) / 2;
    } else {
      const dx = toBox.cx - fromBox.cx;
      const dy = toBox.cy - fromBox.cy;
      const sameCol = Math.abs(dx) < Math.min(fromBox.right - fromBox.left, toBox.right - toBox.left) * 0.45;
      const midX = stageW / 2;
      if (sameCol && Math.abs(dy) > 40) {
        // Same-column vertical hop: curve gently outside the outer margin so intermediate cards stay legible.
        const useLeft = fromBox.cx < midX;
        sx = useLeft ? fromBox.left : fromBox.right;
        sy = fromBox.cy;
        ex = useLeft ? toBox.left : toBox.right;
        ey = toBox.cy;
        const pad = 22 + Math.min(34, Math.abs(dy) * 0.14) + bowExtra;
        cx = useLeft ? Math.max(-14, Math.min(sx, ex) - pad) : Math.min(stageW + 14, Math.max(sx, ex) + pad);
        cy = (sy + ey) / 2;
      } else if (Math.abs(dx) >= 40) {
        // Cross-column hop: inner edge to inner edge with gentle vertical bow off the spine.
        const leftToRight = dx > 0;
        sx = leftToRight ? fromBox.right : fromBox.left;
        sy = fromBox.cy + (dy > 16 ? 8 : dy < -16 ? -8 : -5);
        ex = leftToRight ? toBox.left : toBox.right;
        ey = toBox.cy + (dy > 16 ? -8 : dy < -16 ? 8 : 5);
        const bowDir = opts.bowSign != null ? Number(opts.bowSign) : (leftToRight ? -1 : 1);
        const bowAmt = Math.max(18, Math.min(44, Math.hypot(ex - sx, ey - sy) * 0.18)) + bowExtra;
        cx = (sx + ex) / 2;
        cy = (sy + ey) / 2 + bowDir * bowAmt;
      } else {
        // CEO/Coordinator vertical handoff.
        const goingDown = dy >= 0;
        sx = fromBox.cx;
        sy = goingDown ? fromBox.bottom : fromBox.top;
        ex = toBox.cx;
        ey = goingDown ? toBox.top : toBox.bottom;
        const sideSign = opts.bowSign != null ? Number(opts.bowSign) : 1;
        cx = (sx + ex) / 2 + sideSign * (24 + bowExtra);
        cy = (sy + ey) / 2;
      }
    }

    const num = (v) => (Number.isFinite(v) ? v : 0).toFixed(1);
    const tx = ex - cx;
    const ty = ey - cy;
    const tl = Math.hypot(tx, ty) || 1;
    const ux = tx / tl;
    const uy = ty / tl;
    const bx = ex - ux * 8.5;
    const by = ey - uy * 8.5;
    const headD = `M${num(ex)} ${num(ey)} L${num(bx - uy * 4)} ${num(by + ux * 4)} L${num(bx + uy * 4)} ${num(by - ux * 4)} Z`;
    const mx = 0.25 * sx + 0.5 * cx + 0.25 * ex;
    const my = 0.25 * sy + 0.5 * cy + 0.25 * ey;
    return {
      d: `M${num(sx)} ${num(sy)} Q${num(cx)} ${num(cy)} ${num(ex)} ${num(ey)}`,
      headD,
      start: { x: sx, y: sy },
      ctrl: { x: cx, y: cy },
      end: { x: ex, y: ey },
      mid: { x: mx, y: my },
    };
  }

  function _orgAggregateHistory(posts, upToSeq, agentById, teams, level, focusClusterId, focusTeamId) {
    const counts = new Map();
    for (const p of posts || []) {
      const pSeq = Number(p.seq) || 0;
      if (pSeq > upToSeq) continue;
      const ev = _orgExtractMentionEvent(p, agentById, teams);
      if (!ev || (ev.isInternal && level === 'L0')) continue;
      for (const rt of _orgResolveRoutes(ev, level, focusClusterId, focusTeamId, 8)) {
        if (rt.kind !== 'arc') continue;
        const pk = `${rt.from.key}->${rt.to.key}`;
        const cur = counts.get(pk) || { from: rt.from, to: rt.to, count: 0, lastSeq: 0 };
        cur.count += 1;
        if (pSeq > cur.lastSeq) cur.lastSeq = pSeq;
        counts.set(pk, cur);
      }
    }
    return [...counts.values()].sort((a, b) => b.count - a.count || b.lastSeq - a.lastSeq).slice(0, 14);
  }

  function _orgFindNodeEl(stage, ref) {
    if (!stage || !ref) return null;
    if (ref.attr === 'ceo') return stage.querySelector('[data-org-ceo="1"]');
    if (ref.attr === 'root') return stage.querySelector('[data-org-role="root"]');
    if (ref.attr === 'dept') {
      for (const el of stage.querySelectorAll('[data-org-dept]')) {
        if (el.dataset.orgDept === ref.id) return el;
      }
      return null;
    }
    if (ref.attr === 'team') {
      for (const el of stage.querySelectorAll('[data-org-team]')) {
        if (el.dataset.orgTeam === ref.id) return el;
      }
      return null;
    }
    if (ref.attr === 'member') {
      for (const el of stage.querySelectorAll('[data-org-member]')) {
        if (el.dataset.orgMember === ref.id) return el;
      }
      return null;
    }
    return null;
  }

  function _orgMeasureBox(el, sr) {
    if (!el || !sr) return null;
    const r = el.getBoundingClientRect();
    return {
      left: r.left - sr.left,
      right: r.right - sr.left,
      top: r.top - sr.top,
      bottom: r.bottom - sr.top,
      cx: r.left - sr.left + r.width / 2,
      cy: r.top - sr.top + r.height / 2,
    };
  }

  function _orgDisplayActor(ref, snap, agentById) {
    if (!ref) return '';
    if (ref.key === 'ceo') return 'CEO';
    if (ref.key === 'coord') return findCoordinator(snap).display_name || 'Coordinator';
    if (ref.attr === 'dept') return (snap.clusters || []).find((c) => c.cluster_id === ref.id)?.name || ref.id;
    if (ref.attr === 'team') return (snap.teams || []).find((t) => t.team_id === ref.id)?.name || ref.id;
    if (ref.attr === 'member') return `@${agentById.get(ref.id)?.display_name || ref.id}`;
    return ref.label || ref.id;
  }

  function _orgRenderMentionBar(bar, ev, routes, snap, agentById, isReplay) {
    if (!bar) return;
    if (!ev) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    const srcRef = routes[0]?.from || _orgNodeRefForActor(ev.srcKind, ev.srcAgent, ev.srcCluster, ev.srcTeam, HV.level, HV.focusClusterId, HV.focusTeamId);
    const srcLbl = _orgDisplayActor(srcRef, snap, agentById) || (ev.srcAgent ? `@${ev.srcAgent}` : 'Sender');
    const arcTargets = routes.filter((r) => r.kind === 'arc').map((r) => _orgDisplayActor(r.to, snap, agentById)).filter(Boolean);
    const dstLbl = arcTargets.length === 1
      ? arcTargets[0]
      : arcTargets.length > 1
        ? `${arcTargets[0]} +${arcTargets.length - 1}`
        : (ev.isInternal ? `${ev.channel}` : 'team');
    const routeTxt = ev.isInternal && !arcTargets.length ? `${srcLbl} · internal` : `${srcLbl} → ${dstLbl}`;
    const tagTxt = isReplay ? 'REPLAY' : (ev.isInternal ? 'INTERNAL' : (ev.isBroadcast ? '@ALL' : ''));
    bar.hidden = false;
    bar.classList.toggle('internal', Boolean(ev.isInternal && !arcTargets.length));
    bar.innerHTML =
      `<span class="org-mb-dot" aria-hidden="true"></span>` +
      `<span class="org-mb-route">${esc(routeTxt)}</span>` +
      (tagTxt ? `<span class="org-mb-tag">${esc(tagTxt)}</span>` : '') +
      (ev.excerpt ? `<span class="org-mb-ex">${esc(ev.excerpt)}</span>` : `<span class="org-mb-ex"></span>`) +
      (ev.seq ? `<button type="button" class="org-mb-jump" data-jump-seq="${ev.seq}" title="Open #${ev.seq} in Board">#${ev.seq} ↗</button>` : '');
  }

  function _orgApplyHoverHighlight(orgHost) {
    if (!orgHost) return;
    const key = ORG.hoverNodeKey || '';
    orgHost.classList.toggle('has-hover', Boolean(key));
    orgHost.querySelectorAll('.org-edge-item').forEach((g) => {
      const match = Boolean(key && (g.dataset.from === key || g.dataset.to === key));
      g.classList.toggle('is-hl', match);
    });
  }

  function _orgDrawFx(orgHost, opts = {}) {
    if (!orgHost || orgHost.hidden || !HV.args?.snap) return;
    const stage = orgHost.querySelector('.org-stage');
    const svg = orgHost.querySelector('.org-fx');
    if (!stage || !svg) return;
    const sr = stage.getBoundingClientRect();
    if (sr.width < 10) return;

    const { snap, replayIdx, posts } = HV.args;
    const compact = orgHost.classList.contains('is-compact');
    const agentById = new Map((snap.agents || []).map((a) => [a.agent_id, a]));
    const teams = snap.teams || [];
    const rs = computeReplayState(snap, replayIdx, posts);
    const upToSeq = replayIdx != null ? (rs.currentPost ? Number(rs.currentPost.seq) || 0 : -1) : Infinity;
    const still = _orgStill();
    svg.setAttribute('viewBox', `0 0 ${sr.width.toFixed(0)} ${sr.height.toFixed(0)}`);

    // Ensure separated layer groups exist so poll redraws never restart in-flight live comet animations.
    let gDeps = svg.querySelector('.org-fx-deps');
    let gRels = svg.querySelector('.org-fx-rels');
    let gHist = svg.querySelector('.org-fx-history');
    let gLive = svg.querySelector('.org-fx-live');
    if (!gDeps || !gRels || !gHist || !gLive) {
      svg.innerHTML =
        `<g class="org-fx-layer org-fx-deps"></g>` +
        `<g class="org-fx-layer org-fx-rels"></g>` +
        `<g class="org-fx-layer org-fx-history"></g>` +
        `<g class="org-fx-layer org-fx-live"></g>`;
      gDeps = svg.querySelector('.org-fx-deps');
      gRels = svg.querySelector('.org-fx-rels');
      gHist = svg.querySelector('.org-fx-history');
      gLive = svg.querySelector('.org-fx-live');
      ORG.renderedHistKey = '';
      ORG.renderedLiveKey = '';
    }

    // 1. Toggleable persistent layers (Deps / Relations / Mentions history)
    const histKey = [
      HV.showDeps ? 1 : 0,
      HV.showRelations ? 1 : 0,
      HV.showMentions ? 1 : 0,
      HV.level,
      HV.focusClusterId || '',
      HV.focusTeamId || '',
      upToSeq,
      (posts || []).length,
      ORG.layoutSig,
    ].join('|');
    if (histKey !== ORG.renderedHistKey || opts.forceStatic) {
      ORG.renderedHistKey = histKey;
      // Deps arcs on L0
      let depsHtml = '';
      if (HV.showDeps && HV.level === 'L0') {
        const workById = new Map((snap.work_items || []).map((w) => [w.work_id, w]));
        const seen = new Set();
        let di = 0;
        for (const d of snap.work_dependencies || []) {
          const w1 = workById.get(d.depends_on_work_id);
          const w2 = workById.get(d.work_id);
          if (!w1?.cluster_id || !w2?.cluster_id || w1.cluster_id === w2.cluster_id) continue;
          const pk = `${w1.cluster_id}->${w2.cluster_id}`;
          if (seen.has(pk)) continue;
          seen.add(pk);
          const b1 = _orgMeasureBox(_orgFindNodeEl(stage, { attr: 'dept', id: w1.cluster_id }), sr);
          const b2 = _orgMeasureBox(_orgFindNodeEl(stage, { attr: 'dept', id: w2.cluster_id }), sr);
          const geo = _orgComputeArcPath(b1, b2, { stageW: sr.width, compact, edgeIndex: di++, bowSign: 1 });
          if (!geo) continue;
          depsHtml += `<g class="org-edge-item" data-from="dept:${esc(w1.cluster_id)}" data-to="dept:${esc(w2.cluster_id)}">` +
            `<path class="org-dep-edge" d="${geo.d}"/><path class="org-dep-head" d="${geo.headD}"/></g>`;
        }
      }
      gDeps.innerHTML = depsHtml;

      // Relations arcs on L0
      let relsHtml = '';
      if (HV.showRelations && HV.level === 'L0') {
        const seen = new Set();
        let ri = 0;
        for (const r of snap.relations || []) {
          if (!r.source_cluster_id || !r.target_cluster_id || r.source_cluster_id === r.target_cluster_id) continue;
          const pk = [r.source_cluster_id, r.target_cluster_id].sort().join('|');
          if (seen.has(pk)) continue;
          seen.add(pk);
          const b1 = _orgMeasureBox(_orgFindNodeEl(stage, { attr: 'dept', id: r.source_cluster_id }), sr);
          const b2 = _orgMeasureBox(_orgFindNodeEl(stage, { attr: 'dept', id: r.target_cluster_id }), sr);
          const geo = _orgComputeArcPath(b1, b2, { stageW: sr.width, compact, edgeIndex: ri++, bowSign: -1 });
          if (!geo) continue;
          relsHtml += `<g class="org-edge-item" data-from="dept:${esc(r.source_cluster_id)}" data-to="dept:${esc(r.target_cluster_id)}">` +
            `<path class="org-rel-edge ${esc(r.relation)}" d="${geo.d}"/></g>`;
        }
      }
      gRels.innerHTML = relsHtml;

      // Weighted historical mention arcs (strictly <= upToSeq for replay fidelity)
      let histHtml = '';
      if (HV.showMentions) {
        const aggs = _orgAggregateHistory(posts, upToSeq, agentById, teams, HV.level, HV.focusClusterId, HV.focusTeamId);
        const maxCnt = aggs.reduce((m, x) => Math.max(m, x.count), 1);
        aggs.forEach((h, hi) => {
          const b1 = _orgMeasureBox(_orgFindNodeEl(stage, h.from), sr);
          const b2 = _orgMeasureBox(_orgFindNodeEl(stage, h.to), sr);
          const revExists = aggs.some((o) => o.from.key === h.to.key && o.to.key === h.from.key);
          const geo = _orgComputeArcPath(b1, b2, { stageW: sr.width, compact, edgeIndex: hi, bowSign: revExists ? (h.from.key < h.to.key ? -1 : 1) : undefined });
          if (!geo) return;
          const sw = 1.2 + (1.6 * h.count) / maxCnt;
          const cntPill = h.count > 1
            ? `<circle class="org-hist-cnt-bg" cx="${geo.mid.x.toFixed(1)}" cy="${geo.mid.y.toFixed(1)}" r="7.5"/>` +
              `<text class="org-hist-cnt-tx" x="${geo.mid.x.toFixed(1)}" y="${geo.mid.y.toFixed(1)}">${h.count}</text>`
            : '';
          histHtml += `<g class="org-edge-item" data-from="${esc(h.from.key)}" data-to="${esc(h.to.key)}">` +
            `<path class="org-hist-arc" d="${geo.d}" stroke-width="${sw.toFixed(2)}"/>` +
            `<path class="org-hist-head" d="${geo.headD}"/>${cntPill}</g>`;
        });
      }
      gHist.innerHTML = histHtml;
      _orgApplyHoverHighlight(orgHost);
    }

    // 2. Live / Replay Directed Yellow Mention Comet
    const ev = ORG.activeEvent;
    const isReplay = replayIdx != null;
    const liveKey = `${ev ? ev.seq : 'none'}|${isReplay ? 'R' : 'L'}|${ORG.layoutSig}|${still ? 1 : 0}`;
    if (liveKey === ORG.renderedLiveKey && !opts.forceLive) return;
    ORG.renderedLiveKey = liveKey;

    stage.querySelectorAll('.org-flash-out, .org-flash-in').forEach((n) => n.classList.remove('org-flash-out', 'org-flash-in'));
    const routes = ev ? _orgResolveRoutes(ev, HV.level, HV.focusClusterId, HV.focusTeamId, ORG_MAX_ARCS) : [];
    _orgRenderMentionBar(orgHost.querySelector('.org-mention-bar'), ev, routes, snap, agentById, isReplay);

    if (!ev || !routes.length) {
      gLive.innerHTML = '';
      return;
    }

    let liveHtml = '';
    const pairSeen = new Set();
    let arcIdx = 0;
    for (const rt of routes) {
      const fromEl = _orgFindNodeEl(stage, rt.from);
      const fromBox = _orgMeasureBox(fromEl, sr);
      if (!fromBox) continue;
      if (fromEl && !still) fromEl.classList.add('org-flash-out');

      if (rt.kind === 'intra') {
        if (!still) {
          liveHtml += `<rect class="org-intra-ring" x="${(fromBox.left - 3).toFixed(1)}" y="${(fromBox.top - 3).toFixed(1)}" width="${(fromBox.right - fromBox.left + 6).toFixed(1)}" height="${(fromBox.bottom - fromBox.top + 6).toFixed(1)}" rx="12"/>`;
        }
        continue;
      }

      const toEl = _orgFindNodeEl(stage, rt.to);
      const toBox = _orgMeasureBox(toEl, sr);
      if (!toBox) continue;
      const revKey = `${rt.to.key}->${rt.from.key}`;
      const bowSign = pairSeen.has(revKey) ? 1 : (fromBox.cx > toBox.cx ? 1 : -1);
      pairSeen.add(`${rt.from.key}->${rt.to.key}`);
      const geo = _orgComputeArcPath(fromBox, toBox, { stageW: sr.width, compact, edgeIndex: arcIdx, bowSign });
      if (!geo) continue;

      const delayMs = still ? 0 : arcIdx * 90;
      const headDelayMs = still ? 0 : delayMs + 640;
      const pathId = `org-live-arc-${ev.seq}-${arcIdx}`;
      const bcastCls = rt.isBroadcast ? ' broadcast' : '';
      const styleVars = `style="--org-delay:${delayMs}ms;--org-head-delay:${headDelayMs}ms"`;

      liveHtml += `<path id="${esc(pathId)}" class="org-arc-live${bcastCls}" pathLength="1" ${styleVars} d="${geo.d}"/>`;
      if (!still) {
        liveHtml += `<path class="org-comet-trail" pathLength="1" ${styleVars} d="${geo.d}"/>`;
        liveHtml += `<circle class="org-target-ping" cx="${geo.end.x.toFixed(1)}" cy="${geo.end.y.toFixed(1)}" r="5" ${styleVars}/>`;
      }
      liveHtml += `<path class="org-arc-head" ${styleVars} d="${geo.headD}"/>`;
      if (still) {
        liveHtml += `<circle class="org-comet-dot" cx="${geo.end.x.toFixed(1)}" cy="${geo.end.y.toFixed(1)}" r="5"/>`;
      } else {
        const dotStyle = delayMs > 0 ? ` style="--org-delay:${delayMs}ms;opacity:0;animation:org-head-pop 100ms ease-out ${delayMs}ms forwards"` : '';
        liveHtml += `<circle class="org-comet-dot" r="5"${dotStyle}><animateMotion class="org-dot-anim" data-delay="${delayMs}" dur="760ms" begin="indefinite" fill="freeze" keySplines="0.25 0.65 0.25 1" keyTimes="0;1" calcMode="spline"><mpath href="#${esc(pathId)}"/></animateMotion></circle>`;
      }
      if (toEl && !still) {
        toEl.style.setProperty('--org-head-delay', `${headDelayMs}ms`);
        toEl.classList.add('org-flash-in');
      }
      arcIdx++;
    }
    gLive.innerHTML = liveHtml;
    if (!still) {
      const gen = ORG.generation;
      gLive.querySelectorAll('.org-dot-anim').forEach((anim) => {
        const dl = Number(anim.dataset?.delay || anim.getAttribute?.('data-delay') || 0);
        if (dl > 0) {
          setTimeout(() => {
            if (gen === ORG.generation) anim.beginElement?.();
          }, dl);
        } else {
          anim.beginElement?.();
        }
      });
    }
  }

  function _orgDrainQueue() {
    ORG.timerId = 0;
    if (!ORG.queue.length) return;
    const ev = ORG.queue.shift();
    const gen = ORG.generation;
    ORG.activeEvent = ev;
    ORG.renderedLiveKey = '';
    const oh = HV.root?.querySelector('.hv-org');
    if (oh && !oh.hidden) _orgDrawFx(oh, { forceLive: true });
    const dur = _orgStill() ? 240 : 1550;
    ORG.timerId = setTimeout(() => {
      ORG.timerId = 0;
      if (gen === ORG.generation) _orgDrainQueue();
    }, dur);
  }

  function _orgEnqueueEvent(ev, immediate = false) {
    if (!ev) return;
    if (immediate) {
      _orgCancelAnim();
      ORG.activeEvent = ev;
      ORG.renderedLiveKey = '';
      const oh = HV.root?.querySelector('.hv-org');
      if (oh && !oh.hidden) _orgDrawFx(oh, { forceLive: true });
      return;
    }
    if (ORG.queue.length >= ORG_MAX_QUEUE) ORG.queue.shift();
    ORG.queue.push(ev);
    if (!ORG.timerId) _orgDrainQueue();
  }

  function _orgSyncReplay(post) {
    _orgCancelAnim();
    const snap = HV.args?.snap;
    const am = new Map((snap?.agents || []).map((a) => [a.agent_id, a]));
    ORG.activeEvent = post ? _orgExtractMentionEvent(post, am, snap?.teams || []) : null;
    ORG.renderedLiveKey = '';
    ORG.renderedHistKey = '';
    const oh = HV.root?.querySelector('.hv-org');
    if (oh && !oh.hidden) _orgDrawFx(oh, { forceStatic: true, forceLive: true });
  }

  function _orgResetLive() {
    _orgCancelAnim();
    const snap = HV.args?.snap;
    const allP = HV.args?.posts || snap?.posts || [];
    const am = new Map((snap?.agents || []).map((a) => [a.agent_id, a]));
    let latest = null;
    for (let i = allP.length - 1; i >= 0; i--) {
      const ev = _orgExtractMentionEvent(allP[i], am, snap?.teams || []);
      if (ev && !ev.isInternal) { latest = ev; break; }
    }
    ORG.activeEvent = latest;
    ORG.renderedLiveKey = '';
    ORG.renderedHistKey = '';
    const oh = HV.root?.querySelector('.hv-org');
    if (oh && !oh.hidden) _orgDrawFx(oh, { forceStatic: true, forceLive: true });
  }

  const SQRT3 = Math.sqrt(3);
  // Pointy-top edge k connects vertex k -> (k+1)%6 clockwise; neighbor HEX_DIRS[k] shares edge k.
  const HEX_DIRS = [[1, -1], [1, 0], [0, 1], [-1, 1], [-1, 0], [0, -1]];
  const HIVE_7 = [[0, 0], [1, -1], [1, 0], [0, 1], [-1, 1], [-1, 0], [0, -1]];
  const HIVE_HUSK_4 = [[0, 0], [1, -1], [-1, 0], [0, 1]];
  const HV_FEW = { 1: [0], 2: [5, 1], 3: [0, 2, 4], 4: [5, 1, 4, 2], 5: [5, 0, 1, 4, 2] };

  function hiveSlots(n) {
    if (n < 1) return [];
    if (n === 1) return [[0, 0]];
    if (n <= 7) {
      const out = [[0, 0]];
      const ring = n <= 6 ? HV_FEW[n - 1].map((k) => HEX_DIRS[k]) : HEX_DIRS;
      for (let i = 0; out.length < n && i < ring.length; i++) out.push(ring[i]);
      return out;
    }
    const out = [[0, 0]];
    const D = [[1, 0], [0, 1], [-1, 1], [-1, 0], [0, -1], [1, -1]];
    for (let k = 1; out.length < n; k++) {
      let q = 0, r = -k;
      D.forEach(([dq, dr]) => { for (let j = 0; j < k; j++) { out.push([q, r]); q += dq; r += dr; } });
    }
    return out.slice(0, n);
  }

  function _pointyHexVerts(cx, cy, r) {
    const pts = [];
    for (let k = 0; k < 6; k++) {
      const a = ((60 * k - 90) * Math.PI) / 180;
      pts.push({ x: cx + r * Math.cos(a), y: cy + r * Math.sin(a) });
    }
    return pts;
  }

  function _vertsToPath(verts, close = true) {
    let d = '';
    for (let i = 0; i < verts.length; i++) {
      d += (i ? 'L' : 'M') + verts[i].x.toFixed(1) + ' ' + verts[i].y.toFixed(1);
    }
    return close ? d + 'Z' : d;
  }

  function _hexPath(cx, cy, r, a0 = -90) {
    let d = '';
    for (let k = 0; k < 6; k++) {
      const a = ((a0 + 60 * k) * Math.PI) / 180;
      d += (k ? 'L' : 'M') + (cx + r * Math.cos(a)).toFixed(1) + ' ' + (cy + r * Math.sin(a)).toFixed(1);
    }
    return d + 'Z';
  }

  function _axialToPx(q, r, R) {
    return { x: SQRT3 * R * (q + r / 2), y: 1.5 * R * r };
  }

  function _ptKey(p) {
    return `${Math.round(p.x * 5)},${Math.round(p.y * 5)}`;
  }

  function buildHiveGeometry(cx, cy, R, template = HIVE_7) {
    const occ = new Set(template.map(([q, r]) => `${q},${r}`));
    const cells = [];
    const exposedEdges = [];
    const outMap = new Map();
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;

    template.forEach(([q, r], idx) => {
      const off = _axialToPx(q, r, R);
      const x = cx + off.x;
      const y = cy + off.y;
      const verts = _pointyHexVerts(x, y, R);
      for (const v of verts) {
        if (v.x < minX) minX = v.x;
        if (v.x > maxX) maxX = v.x;
        if (v.y < minY) minY = v.y;
        if (v.y > maxY) maxY = v.y;
      }
      cells.push({ q, r, idx, x, y, verts, path: _vertsToPath(verts, true) });
      for (let k = 0; k < 6; k++) {
        const [dq, dr] = HEX_DIRS[k];
        if (!occ.has(`${q + dq},${r + dr}`)) {
          const p1 = verts[k];
          const p2 = verts[(k + 1) % 6];
          const na = ((60 * k - 60) * Math.PI) / 180;
          const edge = {
            x1: p1.x, y1: p1.y, x2: p2.x, y2: p2.y,
            mx: (p1.x + p2.x) / 2, my: (p1.y + p2.y) / 2,
            nx: Math.cos(na), ny: Math.sin(na),
            k1: _ptKey(p1), k2: _ptKey(p2),
          };
          exposedEdges.push(edge);
          if (!outMap.has(edge.k1)) outMap.set(edge.k1, []);
          outMap.get(edge.k1).push(edge);
        }
      }
    });

    // Chain exposed directed edges into closed hull loop(s) (strictly clockwise).
    const used = new Set();
    let hullPath = '';
    for (const startEdge of exposedEdges) {
      if (used.has(startEdge)) continue;
      let cur = startEdge;
      hullPath += `M${cur.x1.toFixed(1)} ${cur.y1.toFixed(1)}`;
      let guard = 0;
      while (cur && !used.has(cur) && guard++ < 256) {
        used.add(cur);
        hullPath += `L${cur.x2.toFixed(1)} ${cur.y2.toFixed(1)}`;
        const nextList = outMap.get(cur.k2) || [];
        cur = nextList.find((e) => !used.has(e)) || null;
      }
      hullPath += 'Z';
    }

    // Fragmented perimeter for annihilated husk.
    let brokenHullPath = '';
    exposedEdges.forEach((e, i) => {
      if (i % 3 === 1) return;
      brokenHullPath += `M${e.x1.toFixed(1)} ${e.y1.toFixed(1)}L${e.x2.toFixed(1)} ${e.y2.toFixed(1)}`;
    });

    return {
      cx, cy, R, cells, exposedEdges, hullPath, brokenHullPath,
      bounds: { x: minX, y: minY, w: maxX - minX, h: maxY - minY, minX, maxX, minY, maxY },
    };
  }

  function _pickPortEdge(geom, tx, ty, pad = 4) {
    const dx = tx - geom.cx;
    const dy = ty - geom.cy;
    const len = Math.hypot(dx, dy) || 1;
    const ux = dx / len;
    const uy = dy / len;
    let best = null;
    let bestScore = -Infinity;
    for (const e of geom.exposedEdges) {
      // Score blends outward normal alignment with proximity along direction vector.
      const nd = e.nx * ux + e.ny * uy;
      const pd = ((e.mx - geom.cx) * ux + (e.my - geom.cy) * uy) / (geom.R * 2.5);
      const score = nd * 1.4 + pd * 0.6;
      if (score > bestScore) { bestScore = score; best = e; }
    }
    if (!best) return { x: geom.cx + ux * geom.R * 2, y: geom.cy + uy * geom.R * 2, nx: ux, ny: uy };
    return { x: best.mx + best.nx * pad, y: best.my + best.ny * pad, nx: best.nx, ny: best.ny };
  }

  function _buildHexShield(geom, fromX, fromY, pad = 6) {
    const dx = fromX - geom.cx;
    const dy = fromY - geom.cy;
    const len = Math.hypot(dx, dy) || 1;
    const ux = dx / len;
    const uy = dy / len;
    const facing = geom.exposedEdges.filter((e) => e.nx * ux + e.ny * uy > 0.36);
    if (!facing.length) return { path: '', bbox: null };
    let d = '';
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (const e of facing) {
      const x1 = e.x1 + e.nx * pad;
      const y1 = e.y1 + e.ny * pad;
      const x2 = e.x2 + e.nx * pad;
      const y2 = e.y2 + e.ny * pad;
      d += `M${x1.toFixed(1)} ${y1.toFixed(1)}L${x2.toFixed(1)} ${y2.toFixed(1)}`;
      minX = Math.min(minX, x1, x2); maxX = Math.max(maxX, x1, x2);
      minY = Math.min(minY, y1, y2); maxY = Math.max(maxY, y1, y2);
    }
    return { path: d, bbox: { x: minX - 3, y: minY - 3, w: maxX - minX + 6, h: maxY - minY + 6 } };
  }

  function _hexTargetBrackets(geom, pad = 7) {
    const { minX, maxX, minY, maxY } = geom.bounds;
    const cy = geom.cy;
    const dy = (maxY - minY) * 0.28;
    const lx = minX - pad;
    const rx = maxX + pad;
    const arm = Math.max(7, Math.round(geom.R * 0.36));
    // Two angled 120-degree hex chevron brackets framing left and right flanks.
    return (
      `<path class="hv-bracket" d="` +
      `M${(lx + arm * 0.7).toFixed(1)} ${(cy - dy).toFixed(1)}L${lx.toFixed(1)} ${(cy - dy + arm * 0.7).toFixed(1)}L${lx.toFixed(1)} ${(cy + dy - arm * 0.7).toFixed(1)}L${(lx + arm * 0.7).toFixed(1)} ${(cy + dy).toFixed(1)} ` +
      `M${(rx - arm * 0.7).toFixed(1)} ${(cy - dy).toFixed(1)}L${rx.toFixed(1)} ${(cy - dy + arm * 0.7).toFixed(1)}L${rx.toFixed(1)} ${(cy + dy - arm * 0.7).toFixed(1)}L${(rx - arm * 0.7).toFixed(1)} ${(cy + dy).toFixed(1)}` +
      `"/>`
    );
  }

  function _rectsOverlap(a, b, pad = 2) {
    return (
      a.x - pad < b.x + b.w &&
      a.x + a.w + pad > b.x &&
      a.y - pad < b.y + b.h &&
      a.y + a.h + pad > b.y
    );
  }

  function _clipText(t, max) {
    const s = String(t || '');
    return s.length > max ? s.slice(0, Math.max(1, max - 1)).trimEnd() + '…' : s;
  }

  function computeWorldLayout(sessionId, islandIds, width) {
    const orderedIds = islandIds.slice().sort();
    const n = orderedIds.length;
    const cols = n <= 1 ? 1 : n <= 4 ? 2 : (width < 520 ? 3 : (n <= 9 ? 3 : 4));
    const sortedKey = `${sessionId || ''}|${orderedIds.join(',')}|c${cols}|${Math.round(width / 20) * 20}`;
    if (HV.layoutCache.has(sortedKey)) return HV.layoutCache.get(sortedKey);

    const items = {};
    let R, hiveW, hiveH, height, rows;

    if (n <= 4) {
      // Tactical Warfare / Small Scale: compact honeycomb clusters + wide battle channels + outer captions.
      rows = n <= 2 ? 1 : 2;
      const compact = width < 520;
      const effW = compact ? width : Math.min(width, 820);
      const offsetX = Math.round((width - effW) / 2);
      R = compact ? 22 : (effW >= 660 ? 30 : 25);
      hiveW = 3 * SQRT3 * R;
      hiveH = 5 * R;
      const topCapSpace = 48;
      const botCapSpace = 48;
      const vChannel = compact ? 88 : 104;
      const cyTop = topCapSpace + hiveH / 2;
      const cyBot = cyTop + hiveH + vChannel;
      const cxLeft = offsetX + Math.round(effW * (compact ? 0.22 : 0.24));
      const cxRight = offsetX + Math.round(effW * (compact ? 0.78 : 0.76));
      const cxMid = offsetX + Math.round(effW / 2);

      const slots = n === 1
        ? [{ cx: cxMid, cy: cyTop, cap: 'bottom' }]
        : n === 2
          ? [{ cx: cxLeft, cy: cyTop, cap: 'top' }, { cx: cxRight, cy: cyTop, cap: 'top' }]
          : n === 3
            ? [{ cx: cxLeft, cy: cyTop, cap: 'top' }, { cx: cxRight, cy: cyTop, cap: 'top' }, { cx: cxMid, cy: cyBot, cap: 'bottom' }]
            : [
              { cx: cxLeft, cy: cyTop, cap: 'top' },
              { cx: cxRight, cy: cyTop, cap: 'top' },
              { cx: cxLeft, cy: cyBot, cap: 'bottom' },
              { cx: cxRight, cy: cyBot, cap: 'bottom' },
            ];

      orderedIds.forEach((id, i) => {
        const s = slots[i];
        items[id] = {
          id,
          cx: s.cx,
          cy: s.cy,
          x: Math.round(s.cx - hiveW / 2),
          y: Math.round(s.cy - hiveH / 2),
          w: Math.round(hiveW),
          h: Math.round(hiveH),
          r: R,
          captionPos: s.cap,
        };
      });
      height = Math.round(n <= 2 ? (cyTop + hiveH / 2 + botCapSpace) : (cyBot + hiveH / 2 + botCapSpace));
    } else {
      // Expert / Large Scale: separated staggered honeycomb archipelagos.
      rows = Math.ceil(n / cols);
      const compact = width < 520;
      R = compact ? 16 : (cols >= 4 ? 18 : 22);
      hiveW = 3 * SQRT3 * R;
      hiveH = 5 * R;
      const sidePad = compact ? 10 : 18;
      const colPitch = Math.max(hiveW + 18, (width - sidePad * 2) / cols);
      const maxStagger = Math.max(0, Math.floor((colPitch - hiveW) * 0.28));
      const staggerX = Math.min(compact ? 10 : 22, maxStagger);
      const rowPitch = hiveH + (compact ? 56 : 60);
      const topPad = 14;

      orderedIds.forEach((id, i) => {
        const r = Math.floor(i / cols);
        const c = i % cols;
        const inRow = Math.min(cols, n - r * cols);
        const rowSpan = inRow * colPitch;
        const baseStart = (width - rowSpan) / 2 + colPitch / 2;
        const shift = (r % 2 === 1 && rows > 1 && inRow === cols) ? staggerX : 0;
        const rawCx = baseStart + c * colPitch + shift;
        const cx = Math.round(Math.max(sidePad + hiveW / 2, Math.min(width - sidePad - hiveW / 2, rawCx)));
        const cy = Math.round(topPad + hiveH / 2 + r * rowPitch);
        items[id] = {
          id,
          cx,
          cy,
          x: Math.round(cx - hiveW / 2),
          y: Math.round(cy - hiveH / 2),
          w: Math.round(hiveW),
          h: Math.round(hiveH),
          r: R,
          captionPos: 'bottom',
        };
      });
      height = Math.round(topPad + (rows - 1) * rowPitch + hiveH + 54);
    }

    const layout = { width, height, cols, rows, cellR: R, hiveW: Math.round(hiveW), hiveH: Math.round(hiveH), items };
    if (HV.layoutCache.size > 64) HV.layoutCache.clear();
    HV.layoutCache.set(sortedKey, layout);
    return layout;
  }

  function _arrowHead(fx, fy, x, y, cls, style = '') {
    const l = Math.hypot(x - fx, y - fy) || 1;
    const tx = (x - fx) / l;
    const ty = (y - fy) / l;
    const bx = x - tx * 8;
    const by = y - ty * 8;
    return `<path class="hv-ah${cls ? ' ' + cls : ''}"${style} d="M${x.toFixed(1)} ${y.toFixed(1)}L${(bx - ty * 3.8).toFixed(1)} ${(by + tx * 3.8).toFixed(1)}L${(bx + ty * 3.8).toFixed(1)} ${(by - tx * 3.8).toFixed(1)}Z"/>`;
  }

  function _buildIslandsModel(snap, rs) {
    const workers = (snap.agents || []).filter((a) => !isCoordAgent(a));
    const teams = snap.teams || [];
    const workItems = snap.work_items || [];
    const homed = new Set();
    const islands = [];

    for (const c of snap.clusters || []) {
      const cst = rs.clusters.get(c.cluster_id) || { status: 'active', verificationStatus: 'unverified', openFindings: 0, openCritical: 0, passedGates: 0, totalGates: 0 };
      const cWorkers = workers.filter((a) => a.cluster_id === c.cluster_id);
      cWorkers.forEach((a) => homed.add(a.agent_id));
      const cTeams = teams.filter((t) => t.cluster_id === c.cluster_id);
      const cWork = workItems.filter((w) => w.cluster_id === c.cluster_id);
      const aliveCount = cWorkers.filter((a) => rs.agents.get(a.agent_id)?.alive !== false).length;
      const doneWork = cWork.filter((w) => w.status === 'done').length;
      const isDogfight = String(snap.session?.preset || '').toLowerCase() === 'dogfight';
      const dfVictor = snap.dogfight?.victor?.cluster_id || '';
      const subLabel = isDogfight
        ? (cst.status === 'annihilated' ? '⚑ OUT' : (dfVictor && dfVictor === c.cluster_id ? '★ VICTOR' : `${cst.standing != null ? cst.standing : aliveCount} standing`))
        : cst.status === 'annihilated'
        ? '× ANNIHILATED'
        : cst.status === 'pending_disposition'
          ? '◷ PENDING DISP'
          : cst.openCritical > 0
            ? `◆ ${cst.openCritical} crit`
            : cst.verificationStatus === 'retesting'
              ? '↻ retesting'
              : cWork.length > 0
                ? `${cst.verificationStatus === 'verified' ? '✓ ' : ''}${doneWork}/${cWork.length} work`
                : cst.totalGates > 0
                  ? `${cst.passedGates}/${cst.totalGates} gates`
                  : cst.verificationStatus === 'verified'
                    ? '✓ verified'
                    : cst.verificationStatus !== 'unverified'
                      ? cst.verificationStatus
                      : `${aliveCount}/${cWorkers.length} live`;

      islands.push({
        id: c.cluster_id,
        kind: 'cluster',
        name: c.name,
        mission: c.mission || `${c.posture_mode || 'isolated'} · ${cst.verificationStatus}`,
        status: cst.status,
        verificationStatus: cst.verificationStatus,
        openCritical: cst.openCritical,
        openFindings: cst.openFindings,
        teams: cTeams,
        bees: cWorkers.map((a) => a.agent_id),
        workItems: cWork,
        subLabel,
      });
    }

    for (const t of teams.filter((x) => !x.cluster_id)) {
      const tWorkers = workers.filter((a) => a.team_id === t.team_id && !homed.has(a.agent_id));
      tWorkers.forEach((a) => homed.add(a.agent_id));
      const aliveCount = tWorkers.filter((a) => rs.agents.get(a.agent_id)?.alive !== false).length;
      islands.push({
        id: `team:${t.team_id}`,
        kind: 'team',
        name: (t.private_room_enabled ? '🔒 ' : '') + t.name,
        mission: `Team · ${t.mention_policy}`,
        status: t.status || 'active',
        verificationStatus: 'unverified',
        openCritical: 0,
        openFindings: 0,
        teams: [t],
        bees: tWorkers.map((a) => a.agent_id),
        workItems: workItems.filter((w) => w.team_id === t.team_id),
        subLabel: `${aliveCount}/${tWorkers.length} live`,
      });
    }

    const rest = workers.filter((a) => !homed.has(a.agent_id));
    if (rest.length || islands.length === 0) {
      const aliveCount = rest.filter((a) => rs.agents.get(a.agent_id)?.alive !== false).length;
      islands.push({
        id: '_flat',
        kind: 'flat',
        name: islands.length ? 'Unassigned' : 'Swarm',
        mission: 'Flat swarm workers',
        status: 'active',
        verificationStatus: 'unverified',
        openCritical: 0,
        openFindings: 0,
        teams: [],
        bees: rest.map((a) => a.agent_id),
        workItems: [],
        subLabel: `${aliveCount}/${rest.length} live`,
      });
    }
    return islands;
  }

  /* ================= Royal Hive Org Chart & Operational Inspect Engine ================= */
  const REVIEW_ROLES_UI = new Set(['reviewer', 'verifier', 'arbiter']);
  const EXEC_CROWN_SVG =
    `<svg class="hex" viewBox="0 0 56 50" aria-hidden="true">` +
    `<path d="M28 2L52 14V36L28 48L4 36V14Z" fill="color-mix(in srgb,var(--o2-fg) 6%,var(--o2-card))" stroke="var(--o2-fg)" stroke-width="1.6"/>` +
    `<path d="M28 6L48 16V34L28 44L8 34V16Z" fill="none" stroke="color-mix(in srgb,var(--o2-fg) 35%,transparent)" stroke-width="1"/>` +
    `<path d="M19 30L21 20L28 25L35 20L37 30Z" fill="none" stroke="var(--o2-fg)" stroke-width="1.6" stroke-linejoin="round"/></svg>`;
  const _hexEmbSvg = (dbl = false, shield = false) =>
    `<svg class="hex" viewBox="0 0 40 36" aria-hidden="true">` +
    `<path d="M20 2L37 10V26L20 34L3 26V10Z" fill="var(--sw-field)" stroke="${dbl ? 'var(--o2-fg)' : 'color-mix(in srgb,var(--o2-fg) 34%,var(--o2-border))'}" stroke-width="${dbl ? '1.6' : '1.2'}"/>` +
    (dbl ? `<path d="M20 5.5L33.5 11.8V24.2L20 30.5L6.5 24.2V11.8Z" fill="none" stroke="color-mix(in srgb,var(--o2-fg) 28%,transparent)" stroke-width="0.9"/>` : '') +
    (shield ? `<path d="M31 24l4-2 4 2v3.5c0 2.6-1.8 4.4-4 5.2-2.2-.8-4-2.6-4-5.2z" fill="var(--o2-card)" stroke="var(--o2-info)" stroke-width="1.1"/>` : '') +
    `</svg>`;
  const _miniHoneycomb = (count) => {
    const n = Math.max(0, Math.min(6, Number(count) || 0));
    if (!n) return '';
    return `<span class="org-mini-hc" aria-hidden="true">${'⬡'.repeat(n)}</span>`;
  };

  function _resolveRoleRank(agent, snap) {
    const r = String(agent?.role || 'worker').toLowerCase();
    const coach = _isPlayerCoach(snap, agent);
    if (r === 'cluster_lead') return coach ? 'Dept. Lead + IC' : 'Dept. Lead';
    if (r === 'team_lead') return coach ? 'Team Lead + IC' : 'Team Lead';
    return roleLabel(r);
  }

  function _buildOrgModel(snap, rs) {
    const agents = snap.agents || [];
    const coord = findCoordinator(snap);
    const agentById = new Map(agents.map((a) => [a.agent_id, a]));
    agentById.set(coord.agent_id, coord);
    const workers = agents.filter((a) => !isCoordAgent(a));
    const teams = snap.teams || [];
    const workItems = snap.work_items || [];
    const deps = snap.work_dependencies || [];
    const gates = snap.quality_gates || [];
    const rawPending = (snap.decisions || []).filter((d) => d.status === 'pending_ceo');
    const seenDec = new Set();
    const pendingDecisions = rawPending.filter((d) => {
      if (seenDec.has(d.decision_id)) return false;
      seenDec.add(d.decision_id);
      return true;
    });
    const workById = new Map(workItems.map((w) => [w.work_id, w]));

    const sortedClusters = (snap.clusters || []).slice().sort((a, b) => String(a.cluster_id).localeCompare(String(b.cluster_id)));
    const departments = sortedClusters.map((c) => {
      const cst = rs.clusters.get(c.cluster_id) || { status: 'active', verificationStatus: 'unverified', openFindings: 0, openCritical: 0, passedGates: 0, totalGates: 0 };
      const cMembers = workers.filter((a) => a.cluster_id === c.cluster_id);
      const cTeams = teams.filter((t) => t.cluster_id === c.cluster_id);
      const cWork = workItems.filter((w) => w.cluster_id === c.cluster_id);
      const cGates = gates.filter((g) => g.cluster_id === c.cluster_id);
      const cDecs = pendingDecisions.filter((d) => d.cluster_id === c.cluster_id);
      const lead = (c.lead_agent_id && agentById.get(c.lead_agent_id))
        || cMembers.find((a) => String(a.role).toLowerCase() === 'cluster_lead')
        || null;
      const reviewers = cMembers.filter((a) => REVIEW_ROLES_UI.has(String(a.role).toLowerCase()));
      const depsIn = new Set();
      const depsOut = new Set();
      for (const d of deps) {
        const wUp = workById.get(d.depends_on_work_id);
        const wDn = workById.get(d.work_id);
        if (!wUp || !wDn || !wUp.cluster_id || !wDn.cluster_id || wUp.cluster_id === wDn.cluster_id) continue;
        if (wDn.cluster_id === c.cluster_id) depsIn.add(wUp.cluster_id);
        if (wUp.cluster_id === c.cluster_id) depsOut.add(wDn.cluster_id);
      }
      return {
        cluster: c,
        id: c.cluster_id,
        name: c.name,
        status: cst.status,
        verificationStatus: cst.verificationStatus,
        lead,
        teams: cTeams,
        members: cMembers,
        reviewers,
        workDone: cWork.filter((w) => w.status === 'done').length,
        workTotal: cWork.length,
        gatesPassed: cGates.filter((g) => g.status === 'passed').length,
        gatesTotal: cGates.length,
        pendingCount: cDecs.length,
        pendingDecisions: cDecs,
        depsIn: [...depsIn],
        depsOut: [...depsOut],
      };
    });

    const seenRev = new Set();
    const independentReviewers = workers.filter((a) => {
      if (!REVIEW_ROLES_UI.has(String(a.role).toLowerCase())) return false;
      if (seenRev.has(a.agent_id)) return false;
      seenRev.add(a.agent_id);
      return true;
    });

    return { ceo: { pendingDecisions }, coordinator: coord, departments, independentReviewers, totalMembers: workers.length, agentById };
  }

  function _clusterTeamList(isl, agentById, defaultName = 'Direct Reports', unassignedName = 'Direct Reports') {
    const teams = isl.teams || [];
    if (!teams.length) return [{ team_id: '_default', name: defaultName }];
    const knownTeamIds = new Set(teams.map((t) => t.team_id));
    const hasUnassigned = (isl.bees || []).some((aid) => {
      const tid = agentById.get(aid)?.team_id;
      return !tid || !knownTeamIds.has(tid);
    });
    return hasUnassigned ? [...teams, { team_id: '_unassigned', name: unassignedName }] : teams;
  }

  function _membersForClusterTeam(isl, teamId, agentById) {
    if (teamId === '_default') return (isl.bees || []).slice();
    if (teamId === '_unassigned') {
      const knownTeamIds = new Set((isl.teams || []).map((t) => t.team_id));
      return (isl.bees || []).filter((aid) => {
        const tid = agentById.get(aid)?.team_id;
        return !tid || !knownTeamIds.has(tid);
      });
    }
    return (isl.bees || []).filter((aid) => agentById.get(aid)?.team_id === teamId);
  }

  function resolveInspectScope(snap, rs, islands, islandById) {
    const isTeamL2 = HV.level === 'L2' && Boolean(HV.focusClusterId) && Boolean(HV.focusTeamId);
    const focusIsl = HV.focusClusterId ? islandById.get(HV.focusClusterId) : null;
    const targetIsl = isTeamL2 ? focusIsl : ((HV.selClusterId && islandById.get(HV.selClusterId)) || focusIsl || null);
    if (!targetIsl) return null;

    const allAgents = snap.agents || [];
    const agentById = new Map(allAgents.map((a) => [a.agent_id, a]));
    const allWork = snap.work_items || [];
    const allGates = snap.quality_gates || [];
    const allFindings = snap.findings || [];
    const allLeases = snap.task_leases || [];
    const allArtifacts = snap.artifacts || [];
    const allDecisions = (snap.decisions || []).filter((d) => d.status === 'pending_ceo');
    const allPosts = snap.posts || [];
    const allBudgets = snap.budget_allocations || [];
    const nowIso = new Date().toISOString();

    let scopeKind = 'cluster';
    let scopeId = targetIsl.id;
    let scopeKey = `c:${targetIsl.id}`;
    let clusterId = targetIsl.kind === 'cluster' ? targetIsl.id : null;
    let teamId = targetIsl.kind === 'team' ? targetIsl.id.replace(/^team:/, '') : null;
    let name = targetIsl.name;
    let parentPath = '';
    let mission = targetIsl.mission || '';
    let memberIds = targetIsl.bees.slice();
    let workItems = targetIsl.workItems ? targetIsl.workItems.slice() : [];
    let channel = clusterId ? `#cluster:${clusterId}` : (teamId ? `#team:${teamId}` : '#public');

    if (isTeamL2 && focusIsl) {
      const tm = focusIsl.teams.find((t) => t.team_id === HV.focusTeamId);
      scopeKind = 'team';
      teamId = HV.focusTeamId;
      scopeId = teamId;
      scopeKey = `t:${focusIsl.id}:${teamId}`;
      clusterId = focusIsl.kind === 'cluster' ? focusIsl.id : null;
      parentPath = focusIsl.name;
      name = tm ? tm.name : (teamId === '_default' ? `${focusIsl.name} Members` : teamId === '_unassigned' ? 'Direct Reports' : teamId);
      mission = tm ? `Mention policy: ${tm.mention_policy || 'all'}` : focusIsl.mission;
      memberIds = _membersForClusterTeam(focusIsl, teamId, agentById);
      workItems = (teamId === '_default' || teamId === '_unassigned')
        ? allWork.filter((w) => w.cluster_id === clusterId && (teamId === '_default' || !w.team_id))
        : allWork.filter((w) => w.team_id === teamId);
      channel = (tm && tm.private_room_enabled && teamId !== '_default' && teamId !== '_unassigned') ? `#team:${teamId}` : (clusterId ? `#cluster:${clusterId}` : '#public');
    }

    const memberSet = new Set(memberIds);
    const workSet = new Set(workItems.map((w) => w.work_id));
    const gates = clusterId ? allGates.filter((g) => g.cluster_id === clusterId) : [];
    const findings = clusterId
      ? allFindings.filter((f) => f.target_cluster_id === clusterId || f.reporter_cluster_id === clusterId)
      : [];
    const openFindings = findings.filter((f) => ['open', 'challenged', 'patch_submitted', 'retesting', 'confirmed'].includes(f.status));
    const activeLeases = allLeases.filter((l) => l.status === 'active' && (!l.expires_at || l.expires_at > nowIso) && (workSet.has(l.work_id) || memberSet.has(l.agent_id)));
    const artifacts = allArtifacts.filter((a) => workSet.has(a.work_id));
    const decisions = allDecisions.filter((d) => (clusterId && d.cluster_id === clusterId) || (d.work_id && workSet.has(d.work_id)));
    const activity = allPosts.filter((p) => p.channel === channel || memberSet.has(p.author_agent_id)).slice(-12).reverse();

    const alive = memberIds.filter((aid) => rs.agents.get(aid)?.alive !== false).length;
    const budgetRow = (scopeKind === 'team' && teamId !== '_default'
      ? allBudgets.find((b) => b.scope_kind === 'team' && b.scope_id === teamId)
      : null) || (clusterId ? allBudgets.find((b) => b.scope_kind === 'cluster' && b.scope_id === clusterId) : null);
    const clusterObj = clusterId ? (snap.clusters || []).find((c) => c.cluster_id === clusterId) : null;
    const tokensUsed = scopeKind === 'team'
      ? memberIds.reduce((s, aid) => s + (Number(agentById.get(aid)?.tokens_used) || 0), 0)
      : (Number(clusterObj?.tokens_used) || memberIds.reduce((s, aid) => s + (Number(agentById.get(aid)?.tokens_used) || 0), 0));
    const tokenLimit = budgetRow && Number(budgetRow.token_limit) > 0 ? Number(budgetRow.token_limit) : null;

    return {
      kind: scopeKind,
      id: scopeId,
      scopeKey,
      clusterId,
      teamId,
      name,
      parentPath,
      mission,
      status: targetIsl.status,
      verificationStatus: targetIsl.verificationStatus,
      subLabel: scopeKind === 'team'
        ? `${workItems.filter((w) => w.status === 'done').length}/${workItems.length} work`
        : targetIsl.subLabel,
      channel,
      memberIds,
      workItems,
      gates,
      findings,
      openFindings,
      activeLeases,
      artifacts,
      decisions,
      activity,
      metrics: {
        alive,
        totalMembers: memberIds.length,
        workDone: workItems.filter((w) => w.status === 'done').length,
        workTotal: workItems.length,
        workActive: workItems.filter((w) => w.status === 'in_progress').length,
        gatesPassed: gates.filter((g) => g.status === 'passed').length,
        gatesFailed: gates.filter((g) => g.status === 'failed').length,
        gatesTotal: gates.length,
        openFindings: openFindings.length,
        pendingDecisions: decisions.length,
        tokensUsed,
        tokenLimit,
      },
      agentById,
      hasTeams: targetIsl.teams?.length > 0,
    };
  }

  function _renderKpiStrip(scope) {
    const m = scope.metrics;
    const workTxt = m.workTotal > 0 ? `${m.workDone}/${m.workTotal}` : '—';
    const gateTxt = m.gatesTotal > 0 ? `${m.gatesPassed}/${m.gatesTotal}` : '—';
    const gateCls = m.gatesFailed > 0 ? 'bad' : (m.gatesTotal > 0 && m.gatesPassed === m.gatesTotal ? 'ok' : '');
    const fndCls = m.openFindings > 0 ? 'warn' : '';
    const budTxt = m.tokenLimit != null ? `${Math.round((m.tokensUsed / m.tokenLimit) * 100)}%` : fmtTokens(m.tokensUsed);
    return (
      `<div class="hv-kpi"><span>Alive</span><b>${m.alive}/${m.totalMembers}</b></div>` +
      `<div class="hv-kpi"><span>Work</span><b>${esc(workTxt)}</b></div>` +
      `<div class="hv-kpi"><span>Gates</span><b class="${gateCls}">${esc(gateTxt)}</b></div>` +
      `<div class="hv-kpi"><span>Findings</span><b class="${fndCls}">${m.openFindings} open</b></div>` +
      `<div class="hv-kpi"><span>${m.tokenLimit != null ? 'Budget' : 'Tokens'}</span><b>${esc(budTxt)}</b></div>`
    );
  }

  function _drawOrgLines(orgHost) {
    const stage = orgHost?.querySelector('.org-stage');
    const svg = orgHost?.querySelector('.org-lines');
    if (!stage || !svg) return;
    const sr = stage.getBoundingClientRect();
    if (sr.width < 10) return;
    const box = (el) => {
      const r = el.getBoundingClientRect();
      return {
        left: r.left - sr.left,
        right: r.right - sr.left,
        top: r.top - sr.top,
        bottom: r.bottom - sr.top,
        cx: r.left - sr.left + r.width / 2,
        cy: r.top - sr.top + r.height / 2,
      };
    };
    const compact = orgHost.classList.contains('is-compact');
    const parts = [];
    const ceoEl = stage.querySelector('[data-org-role="ceo"]');
    const rootEl = stage.querySelector('[data-org-role="root"]');
    if (ceoEl && rootEl) {
      const a = box(ceoEl), b = box(rootEl);
      if (compact) {
        const rx = Math.max(8, a.left + 16);
        parts.push(`<path d="M${rx.toFixed(1)} ${a.bottom.toFixed(1)} V${b.top.toFixed(1)}"/>`);
      } else {
        parts.push(`<path d="M${a.cx.toFixed(1)} ${a.bottom.toFixed(1)} V${b.top.toFixed(1)}"/>`);
      }
    }
    if (rootEl) {
      const rb = box(rootEl);
      const childEls = [...stage.querySelectorAll('[data-org-child="1"]')];
      if (childEls.length) {
        if (compact) {
          const boxes = childEls.map(box);
          const railX = Math.max(6, boxes[0].left - 14);
          const joinY = rb.bottom + 8;
          const lastCy = boxes[boxes.length - 1].cy;
          parts.push(`<path d="M${(rb.left + 16).toFixed(1)} ${rb.bottom.toFixed(1)} V${joinY.toFixed(1)} H${railX.toFixed(1)} V${lastCy.toFixed(1)}"/>`);
          for (const cb of boxes) {
            parts.push(`<path d="M${railX.toFixed(1)} ${cb.cy.toFixed(1)} H${cb.left.toFixed(1)}"/>`);
            parts.push(`<circle cx="${railX.toFixed(1)}" cy="${cb.cy.toFixed(1)}" r="2"/>`);
          }
        } else {
          const pairs = [...stage.querySelectorAll('.org-pair')];
          if (pairs.length) {
            const spineX = sr.width / 2;
            let lastY = rb.bottom;
            const branches = [];
            for (const pair of pairs) {
              const pNodes = [...pair.querySelectorAll(':scope > [data-org-child="1"]')];
              if (!pNodes.length) continue;
              const pBoxes = pNodes.map(box);
              const cyRow = pBoxes[0].cy;
              lastY = Math.max(lastY, cyRow);
              for (const cb of pBoxes) {
                const portX = cb.cx < spineX ? cb.right : cb.left;
                branches.push(`<path d="M${spineX.toFixed(1)} ${cb.cy.toFixed(1)} H${portX.toFixed(1)}"/>`);
                branches.push(`<circle cx="${spineX.toFixed(1)}" cy="${cb.cy.toFixed(1)}" r="2.2"/>`);
              }
            }
            parts.push(`<path d="M${rb.cx.toFixed(1)} ${rb.bottom.toFixed(1)} H${spineX.toFixed(1)} V${lastY.toFixed(1)}"/>`);
            parts.push(...branches);
          } else {
            // Classic 1..3 child top-down split
            const boxes = childEls.map(box);
            const midY = rb.bottom + 14;
            parts.push(`<path d="M${rb.cx.toFixed(1)} ${rb.bottom.toFixed(1)} V${midY.toFixed(1)}"/>`);
            if (boxes.length > 1) {
              parts.push(`<path d="M${boxes[0].cx.toFixed(1)} ${midY.toFixed(1)} H${boxes[boxes.length - 1].cx.toFixed(1)}"/>`);
            }
            for (const cb of boxes) {
              parts.push(`<path d="M${cb.cx.toFixed(1)} ${midY.toFixed(1)} V${cb.top.toFixed(1)}"/>`);
            }
          }
        }
      }
    }
    svg.setAttribute('viewBox', `0 0 ${sr.width.toFixed(0)} ${sr.height.toFixed(0)}`);
    svg.innerHTML = parts.join('');
  }

  function _pairNodesHtml(nodesHtml) {
    const out = [];
    for (let i = 0; i < nodesHtml.length; i += 2) {
      out.push(`<div class="org-pair">${nodesHtml[i]}${nodesHtml[i + 1] || ''}</div>`);
    }
    return `<div class="org-grid">${out.join('')}</div>`;
  }

  function _renderOrgChart(orgHost, snap, rs, W, focusIsland) {
    const model = _buildOrgModel(snap, rs);
    const compact = W < 620;
    orgHost.classList.toggle('is-compact', compact);
    const pendingTotal = model.ceo.pendingDecisions.length;
    const isL0 = HV.level === 'L0';
    const isL1 = HV.level === 'L1' && focusIsland;
    const isL2 = HV.level === 'L2' && focusIsland && HV.focusTeamId;
    const leaseByAgent = new Map();
    const nowIso = new Date().toISOString();
    const workById = new Map((snap.work_items || []).map((w) => [w.work_id, w]));
    for (const l of snap.task_leases || []) {
      if (l.status === 'active' && (!l.expires_at || l.expires_at > nowIso)) {
        leaseByAgent.set(l.agent_id, l);
      }
    }

    let contentHtml = '';
    if (isL0) {
      const ceoNode =
        `<button type="button" class="org-node exec ceo" data-org-role="ceo" data-org-ceo="1">` +
          `<span class="org-emb lg">${EXEC_CROWN_SVG}</span>` +
          `<div class="org-body"><span class="org-title">CEO · YOU</span><span class="org-meta">Approvals &amp; escalations</span></div>` +
          `<div class="org-badges">${pendingTotal > 0 ? `<span class="o2-pill warn">↑${pendingTotal}</span>` : ''}<span class="org-chev">›</span></div>` +
        `</button>`;
      const coord = model.coordinator;
      const coordNode =
        `<button type="button" class="org-node exec" data-org-role="root" data-org-member="${esc(coord.agent_id)}">` +
          `<span class="org-emb lg">${_hexEmbSvg(true, false)}${spriteTag(coord.agent_id, beeArtState(coord.status, false), true)}</span>` +
          `<div class="org-body"><span class="org-title">${esc(coord.display_name || 'Coordinator')}</span><span class="org-meta">${model.departments.length} departments · ${model.totalMembers} members</span></div>` +
          `<div class="org-badges"><span class="org-chev">›</span></div>` +
        `</button>`;

      const deptNodes = model.departments.map((d) => {
        const selCls = d.id === HV.selClusterId ? ' sel' : '';
        const deadCls = d.status === 'annihilated' ? ' dead' : '';
        const leadTxt = d.lead ? `@${d.lead.display_name || d.lead.agent_id} · ${_resolveRoleRank(d.lead, snap)}` : 'Lead not assigned';
        const leadAv = d.lead
          ? spriteTag(d.lead.agent_id, beeArtState(rs.agents.get(d.lead.agent_id)?.status || d.lead.status, false), false)
          : `<span class="o2-mts">—</span>`;
        const wChip = d.workTotal > 0 ? ` · ${d.workDone}/${d.workTotal} work` : '';
        const depsHtml = HV.showDeps && (d.depsIn.length || d.depsOut.length)
          ? `<div class="org-deps-strip">${d.depsIn.length ? `<span class="o2-pill">← ${d.depsIn.length} up</span>` : ''}${d.depsOut.length ? `<span class="o2-pill">${d.depsOut.length} down →</span>` : ''}</div>`
          : '';
        return (
          `<button type="button" class="org-node${selCls}${deadCls}" data-org-child="1" data-org-dept="${esc(d.id)}">` +
            `<span class="org-emb">${_hexEmbSvg(false, false)}${leadAv}</span>` +
            `<div class="org-body">` +
              `<span class="org-title">${esc(d.name)}</span>` +
              `<span class="org-meta">${esc(leadTxt)}</span>` +
              `<span class="org-sub">${_miniHoneycomb(d.teams.length)}<span>${d.members.length} member${d.members.length === 1 ? '' : 's'}${esc(wChip)}</span></span>` +
              depsHtml +
            `</div>` +
            `<div class="org-badges">` +
              (d.pendingCount > 0 ? `<span class="o2-pill warn">↑${d.pendingCount}</span>` : '') +
              (d.verificationStatus === 'verified' ? `<span class="o2-pill ok">✓</span>` : '') +
              `<span class="org-chev">›</span>` +
            `</div>` +
          `</button>`
        );
      });

      const deptLayout = (!compact && (deptNodes.length === 2 || deptNodes.length === 3))
        ? `<div class="org-split" style="grid-template-columns:repeat(${deptNodes.length},minmax(0,1fr))">${deptNodes.join('')}</div>`
        : _pairNodesHtml(deptNodes);

      const qaHtml = model.independentReviewers.length
        ? `<div class="org-assurance"><div class="org-sec-lbl">Independent Assurance · ${model.independentReviewers.length}</div>` +
          `<div class="org-qa-row">${model.independentReviewers.map((rv) => {
            const { canWrite } = _permSummary(snap, rv);
            return `<button type="button" class="org-node compact" data-org-member="${esc(rv.agent_id)}">` +
              `<span class="org-emb sm">${_hexEmbSvg(false, true)}${spriteTag(rv.agent_id, beeArtState(rs.agents.get(rv.agent_id)?.status || rv.status, false), false)}</span>` +
              `<div class="org-body"><span class="org-title">◇ @${esc(rv.display_name || rv.agent_id)}</span><span class="org-meta">${esc(roleLabel(rv.role))} · ${canWrite ? 'Write' : 'Read-only'}</span></div>` +
              `<span class="org-chev">›</span></button>`;
          }).join('')}</div></div>`
        : '';

      contentHtml =
        `<div class="org-top">${ceoNode}${coordNode}</div>` +
        `<div class="org-sec-lbl">Departments · ${model.departments.length}</div>` +
        deptLayout + qaHtml;
    } else if (isL1) {
      const dept = model.departments.find((d) => d.id === focusIsland.id);
      const lead = dept?.lead || null;
      const rootNode = lead
        ? `<button type="button" class="org-node exec" data-org-role="root" data-org-member="${esc(lead.agent_id)}">` +
            `<span class="org-emb lg">${_hexEmbSvg(true, false)}${spriteTag(lead.agent_id, beeArtState(rs.agents.get(lead.agent_id)?.status || lead.status, false), false)}</span>` +
            `<div class="org-body"><span class="org-title">${esc(focusIsland.name)}</span><span class="org-meta">@${esc(lead.display_name || lead.agent_id)} · ${esc(_resolveRoleRank(lead, snap))}</span></div>` +
            `<span class="org-chev">›</span></button>`
        : `<button type="button" class="org-node exec" data-org-role="root" data-isl="${esc(focusIsland.id)}">` +
            `<span class="org-emb lg">${_hexEmbSvg(true, false)}</span>` +
            `<div class="org-body"><span class="org-title">${esc(focusIsland.name)}</span><span class="org-meta">Lead not assigned · ${focusIsland.bees.length} members</span></div>` +
            `<span class="org-chev">›</span></button>`;

      const teamsList = _clusterTeamList(focusIsland, model.agentById, 'Direct Reports', 'Direct Reports');
      const teamNodes = teamsList.map((tm) => {
        const tMembers = _membersForClusterTeam(focusIsland, tm.team_id, model.agentById)
          .map((id) => model.agentById.get(id)).filter(Boolean);
        const tLead = (tm.lead_agent_id && model.agentById.get(tm.lead_agent_id))
          || tMembers.find((a) => String(a.role).toLowerCase() === 'team_lead')
          || null;
        const leadAv = tLead
          ? spriteTag(tLead.agent_id, beeArtState(rs.agents.get(tLead.agent_id)?.status || tLead.status, false), false)
          : (tMembers[0] ? spriteTag(tMembers[0].agent_id, beeArtState(rs.agents.get(tMembers[0].agent_id)?.status || tMembers[0].status, false), false) : '');
        const subTxt = tLead ? `@${tLead.display_name || tLead.agent_id} · ${_resolveRoleRank(tLead, snap)}` : 'Team lead not assigned';
        return `<button type="button" class="org-node" data-org-child="1" data-org-team="${esc(tm.team_id)}" data-org-dept="${esc(focusIsland.id)}">` +
          `<span class="org-emb">${_hexEmbSvg(false, false)}${leadAv}</span>` +
          `<div class="org-body"><span class="org-title">${esc(tm.name)}</span><span class="org-meta">${esc(subTxt)}</span>` +
          `<span class="org-sub">${tMembers.length} member${tMembers.length === 1 ? '' : 's'}</span></div>` +
          `<span class="org-chev">›</span></button>`;
      });

      const depChips = [];
      if (dept) {
        const cById = new Map((snap.clusters || []).map((c) => [c.cluster_id, c]));
        for (const id of dept.depsIn) depChips.push(`<button type="button" class="hv-ltog" data-port="${esc(id)}">← ${esc(cById.get(id)?.name || id)}</button>`);
        for (const id of dept.depsOut) depChips.push(`<button type="button" class="hv-ltog" data-port="${esc(id)}">${esc(cById.get(id)?.name || id)} →</button>`);
      }
      const qaHtml = dept && dept.reviewers.length
        ? `<div class="org-assurance"><div class="org-sec-lbl">Independent Review · ${dept.reviewers.length}</div>` +
          `<div class="org-qa-row">${dept.reviewers.map((rv) => {
            const { canWrite } = _permSummary(snap, rv);
            return `<button type="button" class="org-node compact" data-org-member="${esc(rv.agent_id)}">` +
              `<span class="org-emb sm">${_hexEmbSvg(false, true)}${spriteTag(rv.agent_id, beeArtState(rs.agents.get(rv.agent_id)?.status || rv.status, false), false)}</span>` +
              `<div class="org-body"><span class="org-title">◇ @${esc(rv.display_name || rv.agent_id)}</span><span class="org-meta">${esc(roleLabel(rv.role))} · ${canWrite ? 'Write' : 'Read-only'}</span></div>` +
              `<span class="org-chev">›</span></button>`;
          }).join('')}</div></div>`
        : '';

      const teamLayout = (!compact && teamNodes.length >= 1 && teamNodes.length <= 3)
        ? `<div class="org-split" style="grid-template-columns:repeat(${teamNodes.length},minmax(0,320px));justify-content:center">${teamNodes.join('')}</div>`
        : _pairNodesHtml(teamNodes);
      contentHtml =
        `<div class="org-top">${rootNode}</div>` +
        `<div class="org-sec-lbl">Teams · ${teamsList.length}</div>` +
        teamLayout + qaHtml +
        (depChips.length ? `<div class="hv-focus-conns"><span class="o2-mts">Dependencies:</span>${depChips.join('')}</div>` : '');
    } else if (isL2) {
      const tm = focusIsland.teams.find((t) => t.team_id === HV.focusTeamId);
      const tMembers = _membersForClusterTeam(focusIsland, HV.focusTeamId, model.agentById)
        .map((id) => model.agentById.get(id)).filter(Boolean);
      const tLead = (tm?.lead_agent_id && model.agentById.get(tm.lead_agent_id))
        || tMembers.find((a) => String(a.role).toLowerCase() === 'team_lead')
        || null;
      // Player-coach appears ONCE as root node, never duplicated in child rows.
      const childMembers = tLead ? tMembers.filter((a) => a.agent_id !== tLead.agent_id) : tMembers;
      const rootNode = tLead
        ? `<button type="button" class="org-node exec" data-org-role="root" data-org-member="${esc(tLead.agent_id)}">` +
            `<span class="org-emb lg">${_hexEmbSvg(true, false)}${spriteTag(tLead.agent_id, beeArtState(rs.agents.get(tLead.agent_id)?.status || tLead.status, false), false)}</span>` +
            `<div class="org-body"><span class="org-title">@${esc(tLead.display_name || tLead.agent_id)}</span><span class="org-meta">${esc(_resolveRoleRank(tLead, snap))} · ${childMembers.length} direct</span></div>` +
            `<span class="org-chev">›</span></button>`
        : `<div class="org-node exec" data-org-role="root">` +
            `<span class="org-emb lg">${_hexEmbSvg(true, false)}</span>` +
            `<div class="org-body"><span class="org-title">${esc(tm?.name || 'Team')}</span><span class="org-meta">No lead assigned · ${tMembers.length} members</span></div>` +
            `<span></span></div>`;

      const memNodes = childMembers.map((m) => {
        const mst = rs.agents.get(m.agent_id)?.status || m.status || 'idle';
        const ls = leaseByAgent.get(m.agent_id);
        const wTitle = ls ? (workById.get(ls.work_id)?.title || ls.work_id) : '';
        const { canWrite } = _permSummary(snap, m);
        const isRev = REVIEW_ROLES_UI.has(String(m.role).toLowerCase());
        return `<button type="button" class="org-node compact" data-org-child="1" data-org-member="${esc(m.agent_id)}">` +
          `<span class="org-emb sm">${_hexEmbSvg(false, isRev)}${spriteTag(m.agent_id, beeArtState(mst, false), false)}</span>` +
          `<div class="org-body"><span class="org-title">@${esc(m.display_name || m.agent_id)}</span>` +
          `<span class="org-meta">${esc(_resolveRoleRank(m, snap))} · ${canWrite ? 'Write' : 'Read-only'}${wTitle ? ` · ${esc(_clipText(wTitle, 22))}` : ''}</span></div>` +
          `<span class="hv-rs ${mst === 'working' ? 'working' : mst === 'waiting' ? 'wait' : ''}">${esc(mst)}</span></button>`;
      });

      contentHtml =
        `<div class="org-top">${rootNode}</div>` +
        `<div class="org-sec-lbl">Members · ${childMembers.length}</div>` +
        _pairNodesHtml(memNodes);
    }

    // Keep .org-stage and .org-fx attached across 2s poll redraws so in-flight yellow comet animations never restart!
    const structSig = `${snap.active_session_id || ''}|${HV.level}|${HV.focusClusterId || ''}|${HV.focusTeamId || ''}|${compact ? 1 : 0}|${model.departments.map((d) => d.id).join(',')}|${model.totalMembers}|${HV.showDeps ? 1 : 0}`;
    const nextLayoutSig = `${structSig}|${Math.round(W / 4) * 4}`;
    let stageEl = orgHost.querySelector('.org-stage');
    let contentEl = orgHost.querySelector('.org-content');
    let fxEl = orgHost.querySelector('.org-fx');
    if (!stageEl || !contentEl || !fxEl || ORG.structSig !== structSig) {
      orgHost.innerHTML =
        `<div class="org-mention-bar" data-testid="agora-org-mention-bar" hidden></div>` +
        `<div class="org-stage">` +
          `<svg class="org-lines" aria-hidden="true"></svg>` +
          `<div class="org-content">${contentHtml}</div>` +
          `<svg class="org-fx" aria-hidden="true"></svg>` +
        `</div>`;
      ORG.structSig = structSig;
      ORG.contentHtml = contentHtml;
      ORG.layoutSig = nextLayoutSig;
      ORG.renderedHistKey = '';
      ORG.renderedLiveKey = '';
      paintSprites(orgHost);
    } else if (ORG.contentHtml !== contentHtml) {
      // Only update content HTML when badges/selection/text changed; .org-fx stays connected!
      contentEl.innerHTML = contentHtml;
      ORG.contentHtml = contentHtml;
      ORG.layoutSig = nextLayoutSig;
      paintSprites(contentEl);
    } else {
      ORG.layoutSig = nextLayoutSig;
    }
    _drawOrgLines(orgHost);
    _orgDrawFx(orgHost);
  }

  function _renderInspectDrawer(card, scope, snap, rs) {
    if (!scope || HV.inspect.closedScopeKey === scope.scopeKey) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    if (HV.inspect.scopeKey !== scope.scopeKey) {
      HV.inspect.scopeKey = scope.scopeKey;
      HV.inspect.reviewOpen = false;
    }
    const tab = HV.inspect.tab || 'overview';
    const m = scope.metrics;
    const isReplaying = Boolean(rs.replaying);

    const actions = [];
    if (scope.channel) actions.push(`<button type="button" class="o2-btn" data-d-open-ch="${esc(scope.channel)}">Open channel</button>`);
    if (HV.level === 'L0' && scope.kind === 'cluster') actions.push(`<button type="button" class="o2-btn" data-zoom-cluster="${esc(scope.id)}">Zoom L1</button>`);
    if (HV.level === 'L2' && scope.clusterId) actions.push(`<button type="button" class="o2-btn" data-crumb="L1">← Back</button>`);
    if (m.pendingDecisions > 0) actions.push(`<button type="button" class="o2-btn warn" data-d-act="toggle-review">Review decision · ${m.pendingDecisions}</button>`);

    const reviewCard = (HV.inspect.reviewOpen && scope.decisions.length)
      ? scope.decisions.slice(0, 3).map((d) =>
        `<div class="hv-dec-card"><div class="hv-kv-row" style="background:transparent;padding:0"><b>${esc(d.title)}</b><span class="o2-pill warn">pending_ceo</span></div>` +
        `<div class="ag-post-snip">${esc(d.summary || '')}</div>` +
        `<div class="hv-drawer-acts">` +
          `<button type="button" class="o2-btn warn sm" data-d-resolve="${esc(d.decision_id)}" data-res="approved" ${isReplaying ? 'disabled' : ''}>Approve</button>` +
          `<button type="button" class="o2-btn danger sm" data-d-resolve="${esc(d.decision_id)}" data-res="rejected" ${isReplaying ? 'disabled' : ''}>Reject</button>` +
          (isReplaying ? '<span class="o2-mts">Read-only during replay</span>' : '') +
        `</div></div>`).join('')
      : '';

    const workById = new Map((snap.work_items || []).map((w) => [w.work_id, w]));
    const depMap = new Map();
    for (const d of snap.work_dependencies || []) {
      if (!depMap.has(d.work_id)) depMap.set(d.work_id, []);
      depMap.get(d.work_id).push(d.depends_on_work_id);
    }
    const leaseByAgent = new Map();
    const leaseByWork = new Map();
    for (const l of scope.activeLeases) { leaseByAgent.set(l.agent_id, l); leaseByWork.set(l.work_id, l); }

    let body = '';
    if (tab === 'overview') {
      const attn = [];
      for (const g of scope.gates.filter((x) => x.status === 'failed').slice(0, 2)) {
        attn.push(`<div class="hv-kv-row"><span>! Gate failed: <b>${esc(g.gate_name)}</b></span><span class="o2-pill bad">failed</span></div>`);
      }
      for (const f of scope.openFindings.slice(0, 2)) {
        attn.push(`<div class="hv-kv-row"><span>◆ ${esc(f.title || f.category)}</span><span class="o2-pill ${f.severity === 'critical' ? 'bad' : 'warn'}">${esc(f.severity)}</span></div>`);
      }
      const workRows = scope.workItems.slice(0, 3).map((w) => {
        const ls = leaseByWork.get(w.work_id);
        return `<div class="hv-kv-row"><span>${w.status === 'done' ? '✓' : w.status === 'in_progress' ? '●' : '○'} <b>${esc(w.title)}</b>${ls ? ` · @${esc(scope.agentById.get(ls.agent_id)?.display_name || ls.agent_id)}` : ''}</span><span class="o2-pill">${esc(w.status)}</span></div>`;
      }).join('');
      const actRows = scope.activity.slice(0, 3).map((p) =>
        `<div class="hv-kv-row"><span><button type="button" class="ref seq-ref" data-jump-seq="${p.seq}">#${p.seq}</button> ${esc(_clipText(String(p.body || '').replace(/\s+/g, ' '), 56))}</span><span class="o2-mts">${esc(String(p.created_at || '').slice(11, 16))}</span></div>`
      ).join('');
      const leftCol = `<div class="hv-sec">` +
        (attn.length ? `<div class="ag-subh">Needs Attention</div>${attn.join('')}` : '') +
        `<div class="ag-subh">Work Summary (${m.workDone}/${m.workTotal})</div>` +
        (workRows || `<span class="o2-mts">${m.openFindings === 0 && m.pendingDecisions === 0 ? 'No pending decisions or open findings.' : 'No work items.'}</span>`) +
        `</div>`;
      const rightCol = `<div class="hv-sec">` +
        `<div class="ag-subh">Delivery &amp; Resources</div>` +
        `<div class="hv-kv-row"><span>Quality gates</span><span class="o2-mts">${m.gatesTotal ? `${m.gatesPassed}/${m.gatesTotal} passed` : 'Not configured'}</span></div>` +
        `<div class="hv-kv-row"><span>Active leases</span><span class="o2-mts">${scope.activeLeases.length}</span></div>` +
        `<div class="hv-kv-row"><span>Artifacts</span><span class="o2-mts">${scope.artifacts.length}</span></div>` +
        `<div class="hv-kv-row"><span>Tokens</span><span class="o2-mts">${fmtTokens(m.tokensUsed)}${m.tokenLimit ? ` / ${fmtTokens(m.tokenLimit)}` : ''}</span></div>` +
        `</div>`;
      body = `<div class="hv-inspect-grid">${leftCol}${rightCol}</div>` +
        (actRows ? `<div class="hv-sec"><div class="ag-subh">Recent Activity</div>${actRows}</div>` : '');
    } else if (tab === 'members') {
      const q = (HV.inspect.memberQuery || '').trim().toLowerCase();
      const mf = HV.inspect.memberFilter || 'all';
      const members = scope.memberIds.map((aid) => scope.agentById.get(aid) || { agent_id: aid, display_name: aid, role: 'worker', status: 'idle' });
      const stOf = (a) => rs.agents.get(a.agent_id)?.status || a.status || 'idle';
      const counts = {
        all: members.length,
        working: members.filter((a) => stOf(a) === 'working').length,
        waiting: members.filter((a) => stOf(a) === 'waiting').length,
        idle: members.filter((a) => !['working', 'waiting'].includes(stOf(a))).length,
      };
      const filtered = members.filter((a) => {
        const st = stOf(a);
        if (mf === 'working' && st !== 'working') return false;
        if (mf === 'waiting' && st !== 'waiting') return false;
        if (mf === 'idle' && ['working', 'waiting'].includes(st)) return false;
        if (!q) return true;
        const ls = leaseByAgent.get(a.agent_id);
        const wTitle = ls ? (workById.get(ls.work_id)?.title || '') : '';
        return `${a.display_name} ${a.agent_id} ${a.role} ${wTitle}`.toLowerCase().includes(q);
      });
      const groups = [
        ['Cluster Lead', filtered.filter((a) => a.role === 'cluster_lead')],
        ['Team Lead', filtered.filter((a) => a.role === 'team_lead')],
        ['Reviewers', filtered.filter((a) => REVIEW_ROLES_UI.has(String(a.role).toLowerCase()))],
        ['Workers', filtered.filter((a) => !['cluster_lead', 'team_lead'].includes(a.role) && !REVIEW_ROLES_UI.has(String(a.role).toLowerCase()))],
      ].filter(([, list]) => list.length);
      const listHtml = groups.length
        ? groups.map(([title, list]) =>
          `<div><div class="ag-subh">${esc(title)} · ${list.length}</div>` +
          list.map((a) => {
            const st = stOf(a);
            const ls = leaseByAgent.get(a.agent_id);
            const wTitle = ls ? (workById.get(ls.work_id)?.title || ls.work_id) : '';
            const coach = _isPlayerCoach(snap, a);
            const stCls = isDeadStatus(st) ? 'eliminated' : st === 'working' ? 'working' : st === 'waiting' ? 'wait' : '';
            return `<button type="button" class="hv-mrow" data-n="${esc(a.agent_id)}">` +
              `<img src="${beeImg(a.agent_id, false)}" alt="" width="22" height="18">` +
              `<span class="hv-mrow-main"><b>@${esc(a.display_name || a.agent_id)}${coach ? ' · Lead+IC' : ''}</b>` +
              `<span>${esc(wTitle || (st === 'waiting' ? 'Waiting' : roleLabel(a.role)))}</span></span>` +
              `<span class="hv-rs ${stCls}">${esc(st)}</span></button>`;
          }).join('') + `</div>`).join('')
        : '<p class="hv-re">No members match filter.</p>';
      body = `<div class="o2-mtop" style="margin-bottom:0">` +
        `<input type="search" class="ag-input" id="hv-drawer-msearch" placeholder="Search name, role, work…" value="${esc(HV.inspect.memberQuery)}">` +
        `<div class="ag-chip-bar">${[['all', `All ${counts.all}`], ['working', `Working ${counts.working}`], ['waiting', `Waiting ${counts.waiting}`], ['idle', `Idle ${counts.idle}`]]
          .map(([k, lbl]) => `<button type="button" class="hv-ltog${mf === k ? ' on' : ''}" data-dmf="${k}">${lbl}</button>`).join('')}</div></div>` +
        `<div class="${members.length > 6 ? 'hv-mscroll' : ''}">${listHtml}</div>`;
    } else if (tab === 'work') {
      const workRows = scope.workItems.length
        ? scope.workItems.map((w) => {
          const ups = depMap.get(w.work_id) || [];
          const ls = leaseByWork.get(w.work_id);
          const sym = w.status === 'done' ? '✓' : w.status === 'in_progress' ? '●' : w.status === 'blocked' ? '!' : '○';
          return `<div class="hv-dep-row${ups.length ? ' indented' : ''}">` +
            `<div class="hv-kv-row" style="padding:0;background:transparent"><span>${sym} <b>${esc(w.title)}</b></span><span class="o2-pill">${esc(w.status)}</span></div>` +
            `<span class="o2-mts">${esc(w.work_id)}${ls ? ` · @${esc(scope.agentById.get(ls.agent_id)?.display_name || ls.agent_id)} (${esc(_timeLeft(ls.expires_at))})` : ''}${ups.length ? ` · requires ${esc(ups.join(', '))}` : ''}</span></div>`;
        }).join('')
        : '<span class="o2-mts">No work items in this scope.</span>';
      const gateRows = scope.gates.length
        ? scope.gates.map((g) => `<div class="hv-kv-row"><span>${g.status === 'passed' ? '✓' : g.status === 'failed' ? '!' : '○'} ${esc(g.gate_name)}</span><span class="o2-pill ${g.status === 'passed' ? 'ok' : g.status === 'failed' ? 'bad' : ''}">${esc(g.status)}</span></div>`).join('')
        : '<span class="o2-mts">Quality gates not configured.</span>';
      const artRows = scope.artifacts.length
        ? scope.artifacts.slice(0, 6).map((a) => `<div class="hv-kv-row"><span><b>${esc(a.title)}</b> · ${esc(a.revision)}</span><span class="o2-mts">${esc(a.ref_path || a.artifact_id)}</span></div>`).join('')
        : '';
      body = `<div class="hv-sec"><div class="ag-subh">Work DAG · ${m.workDone}/${m.workTotal}</div>${workRows}</div>` +
        `<div class="hv-sec"><div class="ag-subh">Quality Gates</div>${gateRows}</div>` +
        (artRows ? `<div class="hv-sec"><div class="ag-subh">Artifacts · ${scope.artifacts.length}</div>${artRows}</div>` : '') +
        `<div class="hv-sec"><div class="ag-subh">Tokens &amp; Budget</div><div class="hv-kv-row"><span>Used</span><b>${fmtTokens(m.tokensUsed)}${m.tokenLimit ? ` / ${fmtTokens(m.tokenLimit)}` : ''}</b></div></div>`;
    } else {
      const sf = HV.inspect.signalFilter || 'open';
      const fList = scope.findings.filter((f) => {
        if (sf === 'open') return ['open', 'confirmed'].includes(f.status);
        if (sf === 'defense') return f.status === 'challenged';
        if (sf === 'retest') return ['patch_submitted', 'retesting'].includes(f.status);
        return ['resolved', 'dismissed'].includes(f.status);
      });
      const fRows = fList.length
        ? fList.slice(0, 8).map((f) => `<div class="hv-kv-row"><span><b>${esc(f.title || f.category)}</b> · ${esc(f.reporter_cluster_id || '')} → ${esc(f.target_cluster_id)}${f.post_seq ? ` <button type="button" class="ref seq-ref" data-jump-seq="${f.post_seq}">#${f.post_seq}</button>` : ''}</span><span class="o2-pill ${f.severity === 'critical' ? 'bad' : 'warn'}">${esc(f.status)}</span></div>`).join('')
        : '<span class="o2-mts">No findings in this filter.</span>';
      const actRows = scope.activity.slice(0, 6).map((p) =>
        `<div class="hv-kv-row"><span><button type="button" class="ref seq-ref" data-jump-seq="${p.seq}">#${p.seq}</button> ${esc(_clipText(String(p.body || '').replace(/\s+/g, ' '), 72))}</span><span class="o2-mts">${esc(String(p.created_at || '').slice(11, 16))}</span></div>`
      ).join('');
      body = `<div class="ag-chip-bar">${[['open', 'Open'], ['defense', 'Defense'], ['retest', 'Retest'], ['closed', 'Closed']]
        .map(([k, lbl]) => `<button type="button" class="hv-ltog${sf === k ? ' on' : ''}" data-dsf="${k}">${lbl}</button>`).join('')}</div>` +
        `<div class="hv-sec"><div class="ag-subh">Findings</div>${fRows}</div>` +
        `<div class="hv-sec"><div class="ag-subh">Recent Activity</div>${actRows || '<span class="o2-mts">No posts yet.</span>'}</div>`;
    }

    const activeSearch = document.activeElement?.id === 'hv-drawer-msearch';
    const selStart = activeSearch ? document.activeElement.selectionStart : null;
    const cardHtml =
      `<div class="hv-drawer-head">` +
        `<span class="org-emb sm">${_hexEmbSvg(scope.kind === 'cluster', false)}</span>` +
        `<div class="hv-cht"><b>${esc(scope.name)}</b><span>${esc(scope.parentPath ? `${scope.parentPath} · ` : '')}${esc(scope.mission)}</span></div>` +
        `<span class="o2-pill">${esc(scope.subLabel)}</span>` +
        `<button type="button" class="icon-btn" data-hvx title="Close" aria-label="Close"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg></button>` +
      `</div>` +
      `<div class="hv-drawer-acts">${actions.join('')}</div>` +
      reviewCard +
      `<div class="hv-inspect-tabs" role="tablist" aria-label="Inspect sections">` +
        `<button type="button" role="tab" class="${tab === 'overview' ? 'on' : ''}" data-dtab="overview" aria-selected="${tab === 'overview'}">Overview</button>` +
        `<button type="button" role="tab" class="${tab === 'members' ? 'on' : ''}" data-dtab="members" aria-selected="${tab === 'members'}">Members · ${m.totalMembers}</button>` +
        `<button type="button" role="tab" class="${tab === 'work' ? 'on' : ''}" data-dtab="work" aria-selected="${tab === 'work'}">Work &amp; Gates</button>` +
        `<button type="button" role="tab" class="${tab === 'signals' ? 'on' : ''}" data-dtab="signals" aria-selected="${tab === 'signals'}">${HV.root?.clientWidth < 520 ? 'Signals' : 'Findings'}</button>` +
      `</div>` +
      `<div class="hv-inspect-body" role="tabpanel">${body}</div>`;

    if (HV.cardHtml !== cardHtml) {
      HV.cardHtml = cardHtml;
      card.innerHTML = cardHtml;
      if (activeSearch) {
        const inp = card.querySelector('#hv-drawer-msearch');
        if (inp) { inp.focus(); if (selStart != null) inp.setSelectionRange(selStart, selStart); }
      }
    }
  }

  function computeL2HexCells(count, cellR, perRow, centerCx, gridTop) {
    const n = Math.max(0, Number(count) || 0);
    const pr = Math.max(1, Number(perRow) || 1);
    const cellW = SQRT3 * cellR;
    const rowStep = 1.5 * cellR;
    if (n === 0) {
      return { cellW, rowStep, rows: 1, cells: [], minX: centerCx - cellW / 2, maxX: centerCx + cellW / 2, gridH: 2 * cellR };
    }
    const rows = Math.ceil(n / pr);
    const maxInRow = Math.min(pr, n);
    // R3-P2-03: exact +cellW/2 half-cell stagger on odd rows (including incomplete last rows).
    const totalGridW = (maxInRow - 1) * cellW + (rows > 1 ? cellW / 2 : 0);
    const baseStartX = centerCx - totalGridW / 2;
    const cells = [];
    let minX = Infinity, maxX = -Infinity;
    for (let i = 0; i < n; i++) {
      const ri = Math.floor(i / pr);
      const bi = i % pr;
      const rowShift = (ri % 2 === 1 && rows > 1) ? cellW / 2 : 0;
      const x = baseStartX + bi * cellW + rowShift;
      const y = gridTop + cellR + ri * rowStep;
      minX = Math.min(minX, x - cellW / 2);
      maxX = Math.max(maxX, x + cellW / 2);
      cells.push({ index: i, row: ri, col: bi, x, y });
    }
    return { cellW, rowStep, rows, cells, minX, maxX, gridH: (rows - 1) * rowStep + 2 * cellR };
  }

  function hiveDraw() {
    const { root, args } = HV;
    if (!root || !args || !args.snap) return;
    const { snap, replayIdx, posts } = args;
    const viewEl = root.querySelector('.hv-view');
    const orgHost = root.querySelector('.hv-org');
    const kpiBar = root.querySelector('.hv-kpis');
    const focusConnsEl = root.querySelector('.hv-focus-conns');
    const keyEl = root.querySelector('.hv-key');
    const stage = root.querySelector('.hv-stage');
    const svg = root.querySelector('.hv-svg');
    const layer = root.querySelector('.hv-bees');
    const sum = root.querySelector('.hv-sum');
    const coordBar = root.querySelector('.hv-coordbar');
    const W = Math.floor(root.querySelector('.hv').clientWidth);
    if (W < 40) return;

    const isExpert = String(snap.session?.preset || '').toLowerCase() === 'expert_system';
    const rs = computeReplayState(snap, replayIdx, posts);
    const islands = _buildIslandsModel(snap, rs);
    const islandById = new Map(islands.map((x) => [x.id, x]));
    if (HV.level !== 'L0' && !islandById.has(HV.focusClusterId)) {
      HV.level = 'L0';
      HV.focusClusterId = null;
      HV.focusTeamId = null;
    }

    const isDf = String(snap.session?.preset || '').toLowerCase() === 'dogfight';
    const key = [
      snap.etag || '',
      snap.active_session_id || '',
      snap.session?.preset || '',
      replayIdx ?? 'live',
      W,
      HV.level,
      HV.focusClusterId || '',
      HV.focusTeamId || '',
      HV.selClusterId || '',
      DF.focusFactionId || '',
      DF.inspectSeq || '',
      HV.showRelations ? 1 : 0,
      HV.showDeps ? 1 : 0,
      HV.showMentions ? 1 : 0,
      HV.inspect.tab,
      HV.inspect.memberFilter,
      HV.inspect.memberQuery,
      HV.inspect.signalFilter,
      HV.inspect.reviewOpen ? 1 : 0,
      HV.inspect.closedScopeKey,
    ].join('|');
    if (key === HV.key) return;
    HV.key = key;

    const coord = findCoordinator(snap);
    const agentById = new Map((snap.agents || []).map((a) => [a.agent_id, a]));
    agentById.set(coord.agent_id, coord);
    const curPost = rs.currentPost;
    const fresh = Boolean(curPost && HV.beam !== curPost.seq);
    const still = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    HV.beam = curPost ? curPost.seq : null;

    // 1. Coordinator Top Bar (adapts terminology cleanly for expert_system Organization view)
    const totalClusters = islands.filter((i) => i.kind === 'cluster').length;
    const aliveClusters = islands.filter((i) => i.kind === 'cluster' && i.status !== 'annihilated').length;
    const focusIsland = HV.focusClusterId ? islandById.get(HV.focusClusterId) : null;
    const focusTeam = focusIsland && HV.focusTeamId ? focusIsland.teams.find((t) => t.team_id === HV.focusTeamId) : null;
    const rootLabel = isExpert ? 'Organization' : 'World';
    const crumbs = [
      `<button type="button" class="hv-crumb${HV.level === 'L0' ? ' on' : ''}" data-crumb="L0">${rootLabel}</button>`,
      focusIsland ? `<span>›</span><button type="button" class="hv-crumb${HV.level === 'L1' ? ' on' : ''}" data-crumb="L1">${esc(_clipText(focusIsland.name, 16))}</button>` : '',
      focusTeam ? `<span>›</span><button type="button" class="hv-crumb on" data-crumb="L2">${esc(_clipText(focusTeam.name, 14))}</button>` : '',
    ].join('');
    const pendingCeoCnt = (snap.decisions || []).filter((d) => d.status === 'pending_ceo').length;
    coordBar.innerHTML =
      `<span class="o2-tile xs" style="${hexBG('coordinator', true)}">${spriteTag('coordinator', beeArtState(coord.status, false), true)}</span>` +
      `<div class="hv-cb-main">` +
        `<div class="hv-cb-top"><b>${esc(isExpert ? 'Organization' : (coord.display_name || 'Coordinator'))}</b>` +
        `<span class="o2-pill">${esc(snap.session?.preset || 'freeform')}</span>` +
        (isExpert && pendingCeoCnt > 0 ? `<span class="o2-pill warn">↑${pendingCeoCnt} CEO</span>` : '') +
        (!isExpert && totalClusters ? `<span class="o2-pill">${aliveClusters}/${totalClusters} alive</span>` : '') +
        `</div><div class="hv-crumbs" aria-label="Semantic zoom">${crumbs}</div>` +
      `</div>` +
      `<div class="hv-layers" role="group" aria-label="Relationship layers">` +
        `<button type="button" class="hv-ltog${HV.showRelations ? ' on' : ''}" data-ltog="rel" aria-pressed="${HV.showRelations}">Relations</button>` +
        `<button type="button" class="hv-ltog${HV.showDeps ? ' on' : ''}" data-ltog="dep" aria-pressed="${HV.showDeps}">Deps</button>` +
        `<button type="button" class="hv-ltog${HV.showMentions ? ' on' : ''}" data-ltog="men" aria-pressed="${HV.showMentions}">Mentions</button>` +
      `</div>`;
    paintSprites(coordBar);

    const scope = resolveInspectScope(snap, rs, islands, islandById);
    // Show local 5-KPI Context Strip on L1/L2 instead of global swarm count.
    if (HV.level !== 'L0' && scope) {
      kpiBar.hidden = false;
      kpiBar.innerHTML = _renderKpiStrip(scope);
      sum.hidden = true;
    } else {
      kpiBar.hidden = true;
      sum.hidden = islands.length <= 1;
      if (!sum.hidden) {
        const openFndCnt = (rs.openFindings || new Map()).size;
        sum.innerHTML = isExpert
          ? `<span><b>${totalClusters}</b> departments</span><span><b>${(snap.agents || []).filter((a) => !isCoordAgent(a)).length}</b> members</span>` +
            (pendingCeoCnt ? `<span class="warn"><i></i>${pendingCeoCnt} approval${pendingCeoCnt === 1 ? '' : 's'}</span>` : '')
          : `<span><b>${islands.length}</b> hives</span>` +
            (totalClusters ? `<span class="ok"><i></i>${aliveClusters} active</span>` : '') +
            (openFndCnt ? `<span class="warn"><i></i>${openFndCnt} open finding${openFndCnt === 1 ? '' : 's'}</span>` : '');
      }
    }

    // Legend adapts to mode.
    keyEl.innerHTML = isExpert
      ? `<span><i class="hv-kline"></i>Reporting</span><span><i class="hv-kmention"></i>@Mention</span><span><i class="hv-kd"></i>Verified</span><span><i class="hv-kpend"></i>Approval</span>` +
        (HV.showDeps ? `<span><i class="hv-kpatch"></i>Dependency</span>` : '')
      : isDf
        ? `<span><i class="hv-ka" style="border-top-color:var(--df-atk)"></i>Attack</span><span><i class="hv-kshield" style="border-color:var(--df-def)"></i>Defense</span><span><i class="hv-ka" style="border-top-color:var(--df-cnt)"></i>Counter</span><span><i class="hv-kpend" style="border-color:var(--df-ko)"></i>Eliminated</span>`
        : `<span><i class="hv-kd"></i>Verified</span><span><i class="hv-ka"></i>Challenge</span><span><i class="hv-kshield"></i>Defense</span><span><i class="hv-kpatch"></i>Retest</span><span><i class="hv-kpend"></i>Pending Disp</span>`;

    // Route renderer: Royal Hive Org Chart for expert_system vs Tactical Honeycomb Archipelago otherwise.
    if (isExpert) {
      DF.geomById = {};
      viewEl.hidden = true;
      focusConnsEl.hidden = true;
      orgHost.hidden = false;
      _renderOrgChart(orgHost, snap, rs, W, focusIsland);
      _renderInspectDrawer(root.querySelector('[data-hv-drawer]'), scope, snap, rs);
      return;
    }

    orgHost.hidden = true;
    viewEl.hidden = false;
    focusConnsEl.hidden = true;

    // 2. Strictly separated SVG layers (honeycomb hulls, relations, attacks, shields, labels)
    let hivesSvg = '';
    let relationsSvg = '';
    let attacksSvg = '';
    let shieldsSvg = '';
    let badgesSvg = '';
    let labelsSvg = '';
    const beePositions = {};
    const openFindingsList = [...(rs.openFindings || new Map()).values()];
    const activeRelations = snap.relations || [];
    const deps = snap.work_dependencies || [];
    const workById = new Map((snap.work_items || []).map((w) => [w.work_id, w]));

    const defsSvg = `<defs>` +
      `<pattern id="hv-hatch-annihilated" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">` +
      `<rect width="7" height="7" fill="var(--o2-card)" opacity="0.45"/>` +
      `<line x1="0" y1="0" x2="0" y2="7" stroke="var(--o2-bad)" stroke-width="1.6" stroke-opacity="0.22"/></pattern></defs>`;

    let stageH = 260;

    if (HV.level === 'L0') {
      const layout = computeWorldLayout(snap.active_session_id, islands.map((i) => i.id), W);
      stageH = layout.height;
      const items = layout.items;
      const geomById = {};
      const obstacles = [];
      const captionRects = [];
      const dfColors = isDf ? _dfFactionColorMap(snap) : new Map();
      const focusId = isDf ? DF.focusFactionId : null;
      const focusPartners = new Set();
      if (focusId) {
        focusPartners.add(focusId);
        for (const p of posts || []) {
          const ev = _dfExtractEvent(p, agentById);
          if (!ev) continue;
          if (ev.srcCluster === focusId && ev.dstCluster) focusPartners.add(ev.dstCluster);
          if (ev.dstCluster === focusId && ev.srcCluster) focusPartners.add(ev.srcCluster);
        }
      }

      for (const isl of islands) {
        const slot = items[isl.id];
        if (!slot) continue;
        const dead = isl.status === 'annihilated';
        const pend = isl.status === 'pending_disposition';
        const vs = isl.verificationStatus || 'unverified';
        const hasPatch = openFindingsList.some((f) => f.target_cluster_id === isl.id && ['patch_submitted', 'retesting'].includes(f.status));
        const isRetest = !dead && (hasPatch || vs === 'retesting');
        const stateCls = dead ? 'annihilated' : pend ? 'pending_disposition' : isRetest ? 'retesting' : vs;
        const selCls = isl.id === HV.selClusterId ? ' sel' : '';
        const tmpl = dead ? HIVE_HUSK_4 : HIVE_7;
        const geom = buildHiveGeometry(slot.cx, slot.cy, slot.r, tmpl);
        geomById[isl.id] = geom;
        obstacles.push(geom.bounds);

        // Bees occupy actual honeycomb cells (0 bees rendered on annihilated husks).
        // When bees overflow the 7-cell cluster, reserve the last cell cleanly for the +N aggregate badge.
        const hasOverflow = !dead && isl.bees.length > geom.cells.length;
        const showBeeCount = dead ? 0 : (hasOverflow ? Math.max(0, geom.cells.length - 1) : isl.bees.length);
        const beeSize = slot.r >= 29 ? 'm' : 'xs';
        const cellsHtml = geom.cells.map((c, ci) => {
          const occupied = !dead && ci < showBeeCount;
          const isCore = ci === 0;
          const isAgg = hasOverflow && ci === geom.cells.length - 1;
          const cCls = ['hv-cell', dead ? 'husk' : (isCore ? 'core' : (occupied ? 'occupied' : (isAgg ? 'aggregate' : 'structural')))].join(' ');
          return `<path class="${cCls}" d="${c.path}"/>`;
        }).join('');

        const hullD = dead ? geom.brokenHullPath : geom.hullPath;
        const hullHit = dead ? geom.hullPath : geom.hullPath;
        const dimCls = (focusId && !focusPartners.has(isl.id)) ? ' df-dim' : '';
        const dfHullStyle = (isDf && !dead && dfColors.has(isl.id)) ? ` style="stroke:${dfColors.get(isl.id)}"` : '';
        hivesSvg +=
          `<g class="hv-hive ${esc(stateCls)}${selCls}${dimCls}" data-isl="${esc(isl.id)}">` +
          `<title>${esc(isl.name + ' · ' + isl.subLabel)}</title>` +
          cellsHtml +
          `<path class="hv-hive-hull" d="${hullD}"${dfHullStyle}/>` +
          `<path class="hv-hive-hit" d="${hullHit}"/>` +
          `</g>`;

        if (!dead && (isl.openCritical > 0 || vs === 'challenged' || vs === 'blocked')) {
          shieldsSvg += _hexTargetBrackets(geom, 7);
        }

        // Bees placed 1-per-cell starting at center core (0,0) then axial ring.
        for (let bi = 0; bi < showBeeCount; bi++) {
          const aid = isl.bees[bi];
          const cell = geom.cells[bi];
          beePositions[aid] = { x: cell.x, y: cell.y, size: beeSize };
        }
        if (hasOverflow) {
          const lastCell = geom.cells[geom.cells.length - 1];
          labelsSvg += `<text class="hv-n sm hv-cell-more" x="${lastCell.x.toFixed(1)}" y="${(lastCell.y + 3.5).toFixed(1)}">+${isl.bees.length - showBeeCount}</text>`;
        }

        // Outer caption strictly separated from hive body and center tactical channel.
        const maxChars = Math.max(9, Math.min(20, Math.floor((slot.w + 20) / 7)));
        const titleTxt = _clipText(isl.name, maxChars);
        const breached = vs === 'challenged' || vs === 'blocked' || pend;
        const verified = !dead && !pend && !isRetest && vs === 'verified';
        const titleY = slot.captionPos === 'top'
          ? (geom.bounds.minY - 24)
          : (geom.bounds.maxY + 18);
        const subY = slot.captionPos === 'top'
          ? (geom.bounds.minY - 10)
          : (geom.bounds.maxY + 32);
        const estW = Math.max(76, Math.max(titleTxt.length, isl.subLabel.length) * 6.5);
        const capBox = { x: slot.cx - estW / 2, y: titleY - 10, w: estW, h: 28 };
        captionRects.push(capBox);
        obstacles.push(capBox);

        labelsSvg += `<text class="hv-t${dead ? ' dead' : ''}" x="${slot.cx}" y="${titleY.toFixed(1)}">${esc(titleTxt)}</text>`;
        labelsSvg += `<text class="hv-n${dead ? ' bad' : breached ? ' warn' : verified ? ' ok' : ''}" x="${slot.cx}" y="${subY.toFixed(1)}">${esc(isl.subLabel)}</text>`;
      }
      DF.geomById = geomById;

      // Toggleable Relations layer (OFF by default)
      if (HV.showRelations) {
        const seenPairs = new Set();
        for (const r of activeRelations) {
          const ga = geomById[r.source_cluster_id], gb = geomById[r.target_cluster_id];
          if (!ga || !gb || r.source_cluster_id === r.target_cluster_id) continue;
          const pk = [r.source_cluster_id, r.target_cluster_id].sort().join('|');
          if (seenPairs.has(pk)) continue;
          seenPairs.add(pk);
          const p1 = _pickPortEdge(ga, gb.cx, gb.cy, 3);
          const p2 = _pickPortEdge(gb, ga.cx, ga.cy, 3);
          relationsSvg += `<line class="hv-rel ${esc(r.relation)}" x1="${p1.x.toFixed(1)}" y1="${p1.y.toFixed(1)}" x2="${p2.x.toFixed(1)}" y2="${p2.y.toFixed(1)}"/>`;
        }
      }
      if (HV.showDeps) {
        const depPairs = new Set();
        for (const d of deps) {
          const w1 = workById.get(d.depends_on_work_id), w2 = workById.get(d.work_id);
          if (!w1 || !w2 || !w1.cluster_id || !w2.cluster_id || w1.cluster_id === w2.cluster_id) continue;
          const pk = `${w1.cluster_id}->${w2.cluster_id}`;
          if (depPairs.has(pk)) continue;
          depPairs.add(pk);
          const ga = geomById[w1.cluster_id], gb = geomById[w2.cluster_id];
          if (!ga || !gb) continue;
          const p1 = _pickPortEdge(ga, gb.cx, gb.cy, 3);
          const p2 = _pickPortEdge(gb, ga.cx, ga.cy, 3);
          relationsSvg += `<line class="hv-rel dep" x1="${p1.x.toFixed(1)}" y1="${p1.y.toFixed(1)}" x2="${p2.x.toFixed(1)}" y2="${p2.y.toFixed(1)}"/>`;
        }
      }
      if (HV.showMentions && curPost && curPost.author_agent_id) {
        const fromPos = beePositions[curPost.author_agent_id];
        const targets = [...new Set((curPost.mentions || []).map((m) => m.target_agent_id).filter(Boolean))];
        for (const tid of targets) {
          const toPos = beePositions[tid];
          if (fromPos && toPos && fromPos !== toPos) {
            relationsSvg += `<line class="hv-ln beam" x1="${fromPos.x.toFixed(1)}" y1="${fromPos.y.toFixed(1)}" x2="${toPos.x.toFixed(1)}" y2="${toPos.y.toFixed(1)}"/>`;
          }
        }
      }

      // Event-driven Adversarial Overlays (port-to-port arrows + hex-edge shields + collision-free ×N badges)
      const pairCounts = new Map();
      const defenseShields = new Map();
      if (isDf) {
        const upToSeq = replayIdx != null ? (curPost ? Number(curPost.seq) : -1) : Infinity;
        for (const post of posts || []) {
          if (Number(post.seq) > upToSeq) continue;
          const ev = _dfExtractEvent(post, agentById);
          if (!ev || !ev.srcCluster || !geomById[ev.srcCluster]) continue;
          if (ev.action === 'defense') {
            const dk = `${ev.srcCluster}|${ev.dstCluster || ''}`;
            defenseShields.set(dk, { defId: ev.srcCluster, attackerId: (ev.dstCluster && ev.dstCluster !== ev.srcCluster && geomById[ev.dstCluster]) ? ev.dstCluster : '' });
            continue;
          }
          if (!ev.dstCluster || ev.srcCluster === ev.dstCluster || !geomById[ev.dstCluster]) continue;
          if (!['attack', 'counter'].includes(ev.action)) continue;
          const pk = `${ev.srcCluster}->${ev.dstCluster}`;
          const cur = pairCounts.get(pk) || { srcId: ev.srcCluster, dstId: ev.dstCluster, count: 0, defended: false, kind: ev.action };
          cur.count++;
          cur.kind = ev.action;
          pairCounts.set(pk, cur);
        }
        for (const ds of defenseShields.values()) {
          if (ds.attackerId) {
            const inc = pairCounts.get(`${ds.attackerId}->${ds.defId}`);
            if (inc) inc.defended = true;
          }
        }
      } else {
        for (const fnd of openFindingsList) {
          const srcId = fnd.reporter_cluster_id;
          const dstId = fnd.target_cluster_id;
          if (!srcId || !dstId || srcId === dstId || !geomById[srcId] || !geomById[dstId]) continue;
          const pk = `${srcId}->${dstId}`;
          const cur = pairCounts.get(pk) || { srcId, dstId, count: 0, defended: false, kind: 'attack' };
          cur.count++;
          if (fnd.status === 'challenged' || fnd.status === 'patch_submitted') cur.defended = true;
          pairCounts.set(pk, cur);
        }
      }

      const shieldBoxes = [];
      const badgeBoxes = [];
      const plannedArrows = [];
      for (const p of pairCounts.values()) {
        const ga = geomById[p.srcId], gb = geomById[p.dstId];
        const revExists = pairCounts.has(`${p.dstId}->${p.srcId}`);
        const endPad = isDf ? (p.defended ? 12 : 5) : (p.defended ? 14 : 7);
        const p1 = _pickPortEdge(ga, gb.cx, gb.cy, 4);
        const p2 = _pickPortEdge(gb, ga.cx, ga.cy, endPad);
        const dx = p2.x - p1.x, dy = p2.y - p1.y, len = Math.hypot(dx, dy) || 1;
        const bow = revExists ? 16 : Math.min(12, len * 0.14);
        const mx = (p1.x + p2.x) / 2 - (dy / len) * bow;
        const my = (p1.y + p2.y) / 2 + (dx / len) * bow;
        const d = `M${p1.x.toFixed(1)} ${p1.y.toFixed(1)} Q${mx.toFixed(1)} ${my.toFixed(1)} ${p2.x.toFixed(1)} ${p2.y.toFixed(1)}`;
        const dimArr = (focusId && p.srcId !== focusId && p.dstId !== focusId) ? ' df-dim' : '';
        const drawCls = fresh && !still ? ' fresh df-draw-in' : '';
        const pathLenAttr = drawCls ? ' pathLength="1"' : '';
        const arrowColor = isDf ? (p.kind === 'counter' ? 'var(--df-cnt)' : (dfColors.get(p.srcId) || 'var(--df-atk)')) : '';
        const strokeAttr = arrowColor ? ` style="stroke:${arrowColor}"` : '';
        const headStyle = arrowColor ? ` style="fill:${arrowColor}"` : '';
        const headKind = p.kind === 'counter' ? 'counter' : 'attack';
        attacksSvg += `<path class="hv-atk-line${drawCls}${dimArr}"${pathLenAttr} d="${d}"${strokeAttr}/>` +
          _arrowHead(mx, my, p2.x, p2.y, `${headKind}${dimArr}`, headStyle);
        if (!isDf && p.defended) {
          const sh = _buildHexShield(gb, ga.cx, ga.cy, 6);
          if (sh.path) shieldsSvg += `<path class="hv-shield" d="${sh.path}"/>`;
          if (sh.bbox) shieldBoxes.push(sh.bbox);
        }
        if (p.count > 1) plannedArrows.push({ p, p1, p2, mx, my, dx, dy, len });
      }
      if (isDf) {
        for (const ds of defenseShields.values()) {
          const gDef = geomById[ds.defId];
          if (!gDef) continue;
          const dimSh = (focusId && ds.defId !== focusId && ds.attackerId !== focusId) ? ' df-dim' : '';
          if (ds.attackerId && geomById[ds.attackerId]) {
            const gAtk = geomById[ds.attackerId];
            const sh = _buildHexShield(gDef, gAtk.cx, gAtk.cy, 6);
            if (sh.path) shieldsSvg += `<path class="hv-shield${dimSh}" d="${sh.path}"/>`;
            if (sh.bbox) shieldBoxes.push(sh.bbox);
          } else {
            shieldsSvg += `<path class="hv-shield${dimSh}" d="${gDef.hullPath}"/>`;
          }
        }
      }
      DF.geomById = geomById;

      const allObs = obstacles.concat(shieldBoxes);
      for (const ar of plannedArrows) {
        const { p, p1, p2, mx, my, dx, dy, len } = ar;
        const txt = `×${p.count}`;
        const bw = Math.max(26, txt.length * 7.5 + 12);
        const bh = 18;
        const nx = -dy / len, ny = dx / len;
        const ts = [0.50, 0.36, 0.64, 0.28, 0.72];
        const offsets = [0, -16, 16, -28, 28];
        let best = null;
        for (const off of offsets) {
          for (const t of ts) {
            const cxB = (1 - t) * (1 - t) * p1.x + 2 * (1 - t) * t * mx + t * t * p2.x + nx * off;
            const cyB = (1 - t) * (1 - t) * p1.y + 2 * (1 - t) * t * my + t * t * p2.y + ny * off;
            const box = { x: cxB - bw / 2, y: cyB - bh / 2, w: bw, h: bh };
            const inBounds = box.x >= 4 && box.x + box.w <= W - 4 && box.y >= 4 && box.y + box.h <= stageH - 4;
            if (!inBounds) continue;
            const hit = allObs.some((o) => _rectsOverlap(box, o, 3)) || badgeBoxes.some((o) => _rectsOverlap(box, o, 3));
            if (!hit) { best = { cxB, cyB, box }; break; }
          }
          if (best) break;
        }
        // R3-COND-01: never emit an unverified overlapping fallback badge.
        if (!best) continue;
        badgeBoxes.push(best.box);
        badgesSvg += `<rect class="hv-atk-badge-bg" x="${(best.cxB - bw / 2).toFixed(1)}" y="${(best.cyB - bh / 2).toFixed(1)}" width="${bw}" height="${bh}" rx="9"/>`;
        labelsSvg += `<text class="hv-atk-badge-tx" x="${best.cxB.toFixed(1)}" y="${best.cyB.toFixed(1)}">${txt}</text>`;
      }
      DF.badgeBoxes = badgeBoxes;
    } else {
      DF.geomById = {};
      DF.badgeBoxes = [];
      // L1 Cluster Zoom or L2 Team Honeycomb Zoom (unified hexagonal language across L0 -> L1 -> L2).
      const isl = focusIsland;
      const dead = isl.status === 'annihilated';
      const pend = isl.status === 'pending_disposition';
      const portW = W < 520 ? 84 : 112;
      const padSide = portW + 14;
      const innerW = Math.max(180, W - padSide * 2);
      const centerCx = padSide + innerW / 2;
      const headerH = 54;

      const allTeams = _clusterTeamList(isl, agentById, 'Members', 'Unassigned');
      const activeTeams = (HV.level === 'L2' && HV.focusTeamId)
        ? allTeams.filter((t) => t.team_id === HV.focusTeamId)
        : allTeams;
      const shownTeams = activeTeams.length ? activeTeams : allTeams;

      // Track actual rendered focus body bounding box so L1/L2 Edge Port connectors reach it cleanly.
      let focusLeft = centerCx - 48;
      let focusRight = centerCx + 48;
      let focusMidY = headerH + 64;

      if (HV.level === 'L2' && shownTeams.length === 1) {
        // L2: Pointy-top interlocking honeycomb grid where EVERY member occupies its own R=36 hex cell (2x pixel bees).
        const tm = shownTeams[0];
        const tBees = _membersForClusterTeam(isl, tm.team_id, agentById);
        const cellR = W < 520 ? 28 : 36;
        const beeSize = cellR >= 32 ? 'm' : 'xs';
        const cellW = SQRT3 * cellR;
        const rowStep = 1.5 * cellR;
        const perRow = Math.max(2, Math.min(6, Math.floor((innerW - cellW * 0.5) / cellW)));
        const gridTop = headerH + 22;
        const hexGrid = computeL2HexCells(tBees.length, cellR, perRow, centerCx, gridTop);
        stageH = Math.max(240, Math.round(gridTop + hexGrid.gridH + 28));
        focusMidY = gridTop + hexGrid.gridH / 2;

        labelsSvg += `<text class="hv-t${dead ? ' dead' : ''}" x="${centerCx}" y="22">${esc(isl.name)} · ${esc(tm.name)}</text>`;
        labelsSvg += `<text class="hv-n${dead ? ' bad' : ''}" x="${centerCx}" y="38">${esc(isl.subLabel)} · ${tBees.length} member(s)</text>`;

        let cellsHtml = '';
        if (tBees.length === 0) {
          cellsHtml = `<path class="hv-cell structural" d="${_hexPath(centerCx, gridTop + cellR, cellR, -90)}"/>`;
        } else {
          for (const c of hexGrid.cells) {
            const aid = tBees[c.index];
            cellsHtml += `<path class="hv-cell occupied${dead ? ' husk' : ''}" d="${_hexPath(c.x, c.y, cellR - 1, -90)}"/>`;
            if (!dead) beePositions[aid] = { x: c.x, y: c.y, size: beeSize };
          }
        }
        focusLeft = hexGrid.minX - 4; focusRight = hexGrid.maxX + 4;
        hivesSvg += `<g class="hv-hive ${esc(dead ? 'annihilated' : pend ? 'pending_disposition' : isl.verificationStatus)} sel" data-isl="${esc(isl.id)}">${cellsHtml}</g>`;
      } else {
        // L1 Cluster Zoom: team hex honeycomb surrounded by clickable Edge Ports.
        const count = Math.max(1, shownTeams.length);
        const colsRing = count === 1 ? 1 : (count <= 3 ? 2 : 3);
        const teamR = Math.min(54, Math.max(36, Math.floor((innerW - 24) / (colsRing * SQRT3 + 0.6))));
        const tSlots = hiveSlots(count);
        let minY = Infinity, maxY = -Infinity, minX = Infinity, maxX = -Infinity;
        const placed = tSlots.map(([q, r], idx) => {
          const p = _axialToPx(q, r, teamR + 3);
          minY = Math.min(minY, p.y - teamR);
          maxY = Math.max(maxY, p.y + teamR);
          minX = Math.min(minX, p.x - (SQRT3 * teamR) / 2);
          maxX = Math.max(maxX, p.x + (SQRT3 * teamR) / 2);
          return { tm: shownTeams[idx], q, r, px: p.x, py: p.y };
        });
        const gridH = maxY - minY;
        const originY = headerH + 18 - minY;
        stageH = Math.max(250, Math.round(headerH + 18 + gridH + 28));
        focusLeft = centerCx + minX - 4;
        focusRight = centerCx + maxX + 4;
        focusMidY = originY + (minY + maxY) / 2;

        labelsSvg += `<text class="hv-t${dead ? ' dead' : ''}" x="${centerCx}" y="22">${esc(isl.name)}</text>`;
        labelsSvg += `<text class="hv-n${dead ? ' bad' : ''}" x="${centerCx}" y="38">${esc(isl.subLabel)} · ${isl.bees.length} agent(s)</text>`;

        let cellsHtml = '';
        placed.forEach(({ tm, px, py }) => {
          const tx = centerCx + px;
          const ty = originY + py;
          const tBees = _membersForClusterTeam(isl, tm.team_id, agentById);
          cellsHtml += `<path class="hv-team-hex" data-isl="${esc(isl.id)}" data-team="${esc(tm.team_id)}" d="${_hexPath(tx, ty, teamR, -90)}"/>`;
          labelsSvg += `<text class="hv-t sm" x="${tx.toFixed(1)}" y="${(ty - teamR * 0.36).toFixed(1)}">${esc(_clipText(tm.name, 11))}</text>`;
          const show = dead ? [] : tBees.slice(0, 4);
          const sz = 'xs';
          const sp = show.length > 1 ? Math.min(24, (teamR * 1.25) / show.length) : 0;
          show.forEach((aid, bi) => {
            const ox = (bi - (show.length - 1) / 2) * sp;
            beePositions[aid] = { x: tx + ox, y: ty + teamR * 0.14, size: sz };
          });
          if (!dead && tBees.length > show.length) {
            labelsSvg += `<text class="hv-n sm" x="${tx.toFixed(1)}" y="${(ty + teamR * 0.56).toFixed(1)}">+${tBees.length - show.length}</text>`;
          }
        });
        hivesSvg += `<g class="hv-hive ${esc(dead ? 'annihilated' : pend ? 'pending_disposition' : isl.verificationStatus)} sel" data-isl="${esc(isl.id)}">${cellsHtml}</g>`;
      }

      // Clickable Edge Ports for remote clusters with active findings (and declared relations when toggled ON)
      const remotes = new Map();
      for (const fnd of openFindingsList) {
        if (fnd.target_cluster_id === isl.id && fnd.reporter_cluster_id && fnd.reporter_cluster_id !== isl.id) {
          const cur = remotes.get(fnd.reporter_cluster_id) || { id: fnd.reporter_cluster_id, kind: 'attack', dir: 'in', count: 0 };
          cur.kind = 'attack'; cur.count++; remotes.set(fnd.reporter_cluster_id, cur);
        }
        if (fnd.reporter_cluster_id === isl.id && fnd.target_cluster_id && fnd.target_cluster_id !== isl.id) {
          const cur = remotes.get(fnd.target_cluster_id) || { id: fnd.target_cluster_id, kind: 'attack', dir: 'out', count: 0 };
          cur.kind = 'attack'; cur.count++; remotes.set(fnd.target_cluster_id, cur);
        }
      }
      if (HV.showRelations) {
        for (const r of activeRelations) {
          if (r.source_cluster_id === isl.id && r.target_cluster_id !== isl.id && !remotes.has(r.target_cluster_id)) {
            remotes.set(r.target_cluster_id, { id: r.target_cluster_id, kind: r.relation, dir: 'out', count: 0 });
          }
        }
      }
      const nextPortRow = { left: 0, right: 0 };
      [...remotes.values()].forEach((rm) => {
        const remoteIsl = islandById.get(rm.id);
        const side = rm.dir === 'in' ? 'left' : 'right';
        const row = nextPortRow[side]++;
        const px = side === 'left' ? 6 : W - portW - 6;
        const py = 54 + row * 38;
        const portEdgeX = side === 'left' ? px + portW : px;
        const targetEdgeX = side === 'left' ? focusLeft : focusRight;
        const portMidY = py + 14;
        const cpx = (portEdgeX + targetEdgeX) / 2;
        const label = side === 'left'
          ? `◀ ${_clipText(remoteIsl?.name || rm.id, 8)}${rm.count ? ` ×${rm.count}` : ''}`
          : `${_clipText(remoteIsl?.name || rm.id, 8)}${rm.count ? ` ×${rm.count}` : ''} ▶`;
        const pCls = rm.kind === 'attack' ? 'attack' : rm.kind === 'allied' ? 'allied' : '';
        shieldsSvg += `<g class="hv-port ${pCls}" data-port="${esc(rm.id)}"><rect class="hv-port-bg" x="${px}" y="${py}" width="${portW}" height="28" rx="14"/>` +
          `<text class="hv-port-tx" x="${px + portW / 2}" y="${portMidY}">${esc(label)}</text></g>`;
        const lnCls = rm.kind === 'attack' ? 'hv-atk-line' : 'hv-rel allied';
        attacksSvg += `<path class="${lnCls}" d="M${portEdgeX.toFixed(1)} ${portMidY.toFixed(1)} C${cpx.toFixed(1)} ${portMidY.toFixed(1)} ${cpx.toFixed(1)} ${focusMidY.toFixed(1)} ${targetEdgeX.toFixed(1)} ${focusMidY.toFixed(1)}"/>`;
      });
      const maxPortRows = Math.max(nextPortRow.left, nextPortRow.right);
      if (maxPortRows > 0) stageH = Math.max(stageH, 54 + maxPortRows * 38 + 20);
    }

    sum.hidden = islands.length <= 1;
    if (!sum.hidden) {
      sum.innerHTML = `<span><b>${islands.length}</b> hives</span>` +
        (totalClusters ? `<span class="ok"><i></i>${aliveClusters} active</span>` : '') +
        (openFindingsList.length ? `<span class="warn"><i></i>${openFindingsList.length} open finding${openFindingsList.length === 1 ? '' : 's'}</span>` : '');
    }

    const prevVb = svg.getAttribute('viewBox') || '';
    const nextVb = `0 0 ${W} ${stageH}`;
    const prevFxNode = (
      isDf && HV.level === 'L0' &&
      DF.activeEvent &&
      DF.activeEvent.seq === DF.renderedFxSeq &&
      prevVb === nextVb &&
      DF.renderedFxLayout === nextVb
    ) ? svg.querySelector('.df-effects') : null;

    stage.style.width = W + 'px';
    stage.style.height = stageH + 'px';
    svg.setAttribute('viewBox', nextVb);
    svg.innerHTML = defsSvg +
      `<g class="hv-relations">${relationsSvg}</g>` +
      `<g class="hv-attacks">${attacksSvg}</g>` +
      `<g class="hv-islands">${hivesSvg}</g>` +
      `<g class="hv-status">${shieldsSvg}</g>` +
      `<g class="df-effects" aria-hidden="true"></g>` +
      `<g class="hv-badges">${badgesSvg}</g>` +
      `<g class="hv-labels">${labelsSvg}</g>`;
    DF.agentPos = beePositions;
    if (isDf && HV.level === 'L0') {
      if (prevFxNode) {
        const placeholder = svg.querySelector('.df-effects');
        if (placeholder) placeholder.replaceWith(prevFxNode);
      } else {
        _dfDrawEffects();
      }
      _dfRenderHud();
    } else {
      DF.renderedFxSeq = null;
      DF.renderedFxLayout = '';
      const hud = root.querySelector('.df-hud');
      if (hud) hud.hidden = true;
    }

    // Reconcile pixel bee buttons (strict integer scale 1x/2x/3x)
    const have = new Map([...layer.children].map((b) => [b.dataset.n, b]));
    Object.keys(beePositions).forEach((aid) => {
      const a = agentById.get(aid);
      if (!a) return;
      const ast = rs.agents.get(aid) || { status: 'idle', alive: true, eliminated: false, retired: false, born: true };
      const hvSt = !ast.born ? 'unborn' : ast.eliminated ? 'eliminated' : ast.retired ? 'retired' : ast.status === 'working' ? 'working' : ast.status === 'waiting' ? 'wait' : 'idle';
      const art = hvSt === 'working' ? 'working' : hvSt === 'wait' ? 'waiting_on' : 'landed';
      const size = beePositions[aid].size;
      let b = have.get(aid);
      if (!b) {
        b = document.createElement('button');
        b.type = 'button'; b.className = 'hv-bee'; b.dataset.n = aid;
        b.innerHTML = `${spriteTag(aid, art, false)}<i class="hv-dot"></i><span class="hv-nm">${esc(a.display_name || aid)}</span>`;
        layer.appendChild(b);
      }
      have.delete(aid);
      if (b.dataset.art !== art) {
        b.dataset.art = art;
        b.querySelectorAll('.beebox, .beewrap').forEach((e) => { e.dataset.state = art; });
        paintSprites(b);
      }
      b.className = `hv-bee ${hvSt} sz-${size}`;
      b.dataset.status = hvSt;
      const [bw, bh] = { q: [66, 54], m: [44, 36], xs: [22, 18] }[size];
      b.style.transform = `translate(${Math.round(beePositions[aid].x - bw / 2)}px,${Math.round(beePositions[aid].y - bh / 2)}px)`;
      const tip = `@${a.display_name || aid} · ${a.role} · ${hvSt}`;
      b.title = tip; b.setAttribute('aria-label', tip);
    });
    have.forEach((b) => b.remove());

    // Operational 4-Tab Inspect Drawer ([data-hv-drawer]) scoped accurately to L0/L1/L2.
    _renderInspectDrawer(root.querySelector('[data-hv-drawer]'), scope, snap, rs);
  }

  function setSemanticView(level, clusterId = null, teamId = null) {
    HV.level = level;
    HV.focusClusterId = clusterId;
    HV.focusTeamId = teamId;
    HV.selClusterId = clusterId;
    HV.selTeamId = teamId;
    HV.inspect.closedScopeKey = '';
    if (level === 'L2') HV.inspect.tab = 'overview';
    hiveDraw();
  }

  function map(snap, el, opts = {}, hooks = {}) {
    if (!snap || !el) return;
    const sid = snap.active_session_id || '';
    if (HV.host !== el || !HV.root || !HV.root.isConnected || HV.sessionId !== sid) {
      el.innerHTML = `<div class="pane embedded"><div class="o2 hv">` +
        `<div class="hv-coordbar" data-testid="agora-hive-coordbar"></div>` +
        `<div class="df-hud" hidden></div>` +
        `<div class="hv-bar"><div class="hv-sum" hidden></div></div>` +
        `<div class="hv-kpis" data-testid="agora-context-kpis" hidden></div>` +
        `<div class="hv-org" data-testid="agora-org-chart" hidden></div>` +
        `<div class="hv-view"><div class="hv-stage"><svg class="hv-svg" role="img" aria-label="Agora Multi-Hive top-down map"></svg><div class="hv-bees"></div></div></div>` +
        `<div class="hv-focus-conns" hidden></div>` +
        `<div class="hv-key" aria-hidden="true"></div>` +
        `<section class="hv-card hv-drawer" data-hv-drawer aria-live="polite" hidden></section></div></div>`;
      Object.assign(HV, {
        host: el, root: el.firstElementChild, key: '', sessionId: sid, beam: null,
        level: 'L0', focusClusterId: null, focusTeamId: null, selClusterId: null, selTeamId: null,
        cardHtml: null, dragged: false,
      });
      _dfCancelAnim();
      _orgCancelAnim();
      Object.assign(ORG, {
        sessionId: sid, seenSeq: -1, activeEvent: null, structSig: '', layoutSig: '',
        contentHtml: '', renderedLiveKey: '', renderedHistKey: '', hoverNodeKey: '',
      });
      DF.sessionId = sid;
      DF.seenSeq = -1;
      DF.activeEvent = null;
      DF.renderedFxSeq = null;
      DF.renderedFxLayout = '';
      DF.focusFactionId = null;
      DF.inspectSeq = null;
      HV.inspect.closedScopeKey = '';
      HV.inspect.scopeKey = '';
      HV.inspect.tab = 'overview';
      HV.inspect.reviewOpen = false;
      HV.root.addEventListener('input', (e) => {
        if (e.target?.id === 'hv-drawer-msearch') {
          HV.inspect.memberQuery = e.target.value;
          hiveDraw();
        }
      });
      HV.root.addEventListener('click', (e) => {
        const dfFocus = e.target.closest('[data-df-focus]');
        if (dfFocus) {
          const cid = dfFocus.dataset.dfFocus;
          DF.focusFactionId = DF.focusFactionId === cid ? null : cid;
          HV.args?.hooks?.onDogfightFocus?.(DF.focusFactionId);
          hiveDraw();
          return;
        }
        const dfLive = e.target.closest('[data-df-live]');
        if (dfLive) {
          DF.inspectSeq = null;
          _dfCancelAnim();
          HV.args?.hooks?.onDogfightLive?.();
          hiveDraw();
          return;
        }
        const crumb = e.target.closest('[data-crumb]');
        if (crumb) {
          const lv = crumb.dataset.crumb;
          if (lv === 'L0') setSemanticView('L0', null, null);
          else if (lv === 'L1') setSemanticView('L1', HV.focusClusterId, null);
          return;
        }
        const ltog = e.target.closest('[data-ltog]');
        if (ltog) {
          const k = ltog.dataset.ltog;
          if (k === 'rel') HV.showRelations = !HV.showRelations;
          else if (k === 'dep') HV.showDeps = !HV.showDeps;
          else if (k === 'men') HV.showMentions = !HV.showMentions;
          hiveDraw();
          return;
        }
        const dtab = e.target.closest('[data-dtab]');
        if (dtab) { HV.inspect.tab = dtab.dataset.dtab; hiveDraw(); return; }
        const dmf = e.target.closest('[data-dmf]');
        if (dmf) { HV.inspect.memberFilter = dmf.dataset.dmf; hiveDraw(); return; }
        const dsf = e.target.closest('[data-dsf]');
        if (dsf) { HV.inspect.signalFilter = dsf.dataset.dsf; hiveDraw(); return; }
        const dAct = e.target.closest('[data-d-act]');
        if (dAct?.dataset.dAct === 'toggle-review') { HV.inspect.reviewOpen = !HV.inspect.reviewOpen; hiveDraw(); return; }
        const dRes = e.target.closest('[data-d-resolve]');
        if (dRes && !dRes.disabled) { HV.args?.hooks?.onResolveDecision?.(dRes.dataset.dResolve, dRes.dataset.res); return; }
        const dCh = e.target.closest('[data-d-open-ch]');
        if (dCh) { HV.args?.hooks?.onOpenChannel?.(dCh.dataset.dOpenCh); return; }
        const jump = e.target.closest('[data-jump-seq]');
        if (jump) { HV.args?.hooks?.onJumpSeq?.(Number(jump.dataset.jumpSeq)); return; }
        const ceoBtn = e.target.closest('[data-org-ceo]');
        if (ceoBtn) { HV.args?.hooks?.onSelectTab?.('overview'); return; }
        const orgMem = e.target.closest('[data-org-member]');
        if (orgMem) { uiState.selectedAgentId = orgMem.dataset.orgMember; HV.args?.hooks?.onOpenMember?.(orgMem.dataset.orgMember); return; }
        const orgTeam = e.target.closest('[data-org-team]');
        if (orgTeam) { setSemanticView('L2', orgTeam.dataset.orgDept, orgTeam.dataset.orgTeam); return; }
        const orgDept = e.target.closest('[data-org-dept]');
        if (orgDept) {
          const did = orgDept.dataset.orgDept;
          if (HV.selClusterId === did) setSemanticView('L1', did, null);
          else { HV.selClusterId = did; HV.inspect.closedScopeKey = ''; hiveDraw(); }
          return;
        }
        const zBtn = e.target.closest('[data-zoom-cluster]');
        if (zBtn) { setSemanticView('L1', zBtn.dataset.zoomCluster, null); return; }
        const port = e.target.closest('[data-port]');
        if (port) { setSemanticView('L1', port.dataset.port, null); return; }
        if (e.target.closest('[data-hvx]')) {
          HV.inspect.closedScopeKey = HV.inspect.scopeKey;
          HV.selClusterId = null;
          hiveDraw();
          return;
        }
        const row = e.target.closest('.hv-row, .hv-mrow');
        if (row) { uiState.selectedAgentId = row.dataset.n; HV.args?.hooks?.onOpenMember?.(row.dataset.n); return; }
        const bee = e.target.closest('.hv-bee');
        if (bee) { uiState.selectedAgentId = bee.dataset.n; HV.args?.hooks?.onOpenMember?.(bee.dataset.n); return; }
        const tHex = e.target.closest('.hv-team-hex');
        if (tHex && HV.level !== 'L0') {
          setSemanticView('L2', tHex.dataset.isl, tHex.dataset.team);
          return;
        }
        const islEl = e.target.closest('[data-isl]');
        if (islEl) {
          const id = islEl.dataset.isl;
          HV.inspect.closedScopeKey = '';
          if (HV.level === 'L0') {
            if (HV.selClusterId === id) setSemanticView('L1', id, null);
            else { HV.selClusterId = id; hiveDraw(); }
          } else {
            HV.selClusterId = id;
            hiveDraw();
          }
        }
      });
      HV.root.addEventListener('pointerover', (e) => {
        const oh = e.target.closest('.hv-org');
        if (!oh) return;
        const node = e.target.closest('[data-org-dept],[data-org-team],[data-org-member],[data-org-ceo],[data-org-role="root"]');
        let key = '';
        if (node) {
          if (node.dataset.orgCeo) key = 'ceo';
          else if (node.dataset.orgRole === 'root') key = HV.level === 'L0' ? 'coord' : 'root';
          else if (node.dataset.orgDept && HV.level === 'L0') key = `dept:${node.dataset.orgDept}`;
          else if (node.dataset.orgTeam && HV.level === 'L1') key = `team:${node.dataset.orgTeam}`;
          else if (node.dataset.orgMember) key = `member:${node.dataset.orgMember}`;
        }
        if (key && key !== ORG.hoverNodeKey) {
          ORG.hoverNodeKey = key;
          _orgApplyHoverHighlight(oh);
        }
      });
      HV.root.addEventListener('pointerout', (e) => {
        const oh = e.target.closest('.hv-org');
        if (!oh || !ORG.hoverNodeKey) return;
        const to = e.relatedTarget?.closest?.('[data-org-dept],[data-org-team],[data-org-member],[data-org-ceo],[data-org-role="root"]');
        if (!to) {
          ORG.hoverNodeKey = '';
          _orgApplyHoverHighlight(oh);
        }
      });
      if (HV.ro) HV.ro.disconnect();
      HV.ro = new ResizeObserver(() => {
        hiveDraw();
        const oh = HV.root?.querySelector('.hv-org');
        if (oh && !oh.hidden) {
          _drawOrgLines(oh);
          ORG.renderedHistKey = '';
          ORG.renderedLiveKey = '';
          _orgDrawFx(oh, { forceStatic: true, forceLive: true });
        }
      });
      HV.ro.observe(HV.root);
    }
    HV.args = { snap, replayIdx: opts.replayIdx ?? null, posts: opts.posts || snap.posts || [], hooks };
    if (String(snap.session?.preset || '').toLowerCase() === 'dogfight') {
      const allP = opts.posts || snap.posts || [];
      const am = new Map((snap.agents || []).map((a) => [a.agent_id, a]));
      if (DF.seenSeq < 0) {
        // Initial load: seed cursor, spotlight latest blow, and animate it once cleanly.
        DF.seenSeq = allP.length ? Number(allP[allP.length - 1].seq) || 0 : 0;
        let latestEv = null;
        for (let i = allP.length - 1; i >= 0; i--) {
          const ev = _dfExtractEvent(allP[i], am);
          if (ev) { latestEv = ev; break; }
        }
        DF.activeEvent = latestEv;
        DF.renderedFxSeq = null;
        hiveDraw();
        if (latestEv) {
          hooks?.onDogfightSpotlight?.(latestEv.seq, _dfIsLive());
        }
        return;
      } else if (opts.replayIdx == null && DF.inspectSeq == null) {
        const fresh = [];
        let maxSeq = DF.seenSeq;
        for (const p of allP) {
          const seq = Number(p.seq) || 0;
          if (seq > DF.seenSeq) {
            if (seq > maxSeq) maxSeq = seq;
            const ev = _dfExtractEvent(p, am);
            if (ev) fresh.push(ev);
          }
        }
        DF.seenSeq = maxSeq;
        if (fresh.length) {
          hiveDraw();
          for (const ev of fresh) _dfEnqueueEvent(ev, false);
          return;
        }
      }
    }
    if (String(snap.session?.preset || '').toLowerCase() === 'expert_system') {
      const allP = opts.posts || snap.posts || [];
      const am = new Map((snap.agents || []).map((a) => [a.agent_id, a]));
      const teams = snap.teams || [];
      if (ORG.seenSeq < 0) {
        // Initial load: seed cursor and spotlight the latest #public mention event once cleanly (no storm).
        ORG.seenSeq = allP.length ? Math.max(...allP.map((p) => Number(p.seq) || 0)) : 0;
        let latestEv = null;
        for (let i = allP.length - 1; i >= 0; i--) {
          const ev = _orgExtractMentionEvent(allP[i], am, teams);
          if (ev && !ev.isInternal) { latestEv = ev; break; }
        }
        if (opts.replayIdx != null) {
          const idx = Math.max(0, Math.min(Number(opts.replayIdx) || 0, allP.length));
          const curP = idx > 0 ? allP[idx - 1] : null;
          ORG.activeEvent = curP ? _orgExtractMentionEvent(curP, am, teams) : null;
        } else {
          ORG.activeEvent = latestEv;
        }
        ORG.renderedLiveKey = '';
      } else if (opts.replayIdx != null) {
        const idx = Math.max(0, Math.min(Number(opts.replayIdx) || 0, allP.length));
        const curP = idx > 0 ? allP[idx - 1] : null;
        _orgCancelAnim();
        ORG.activeEvent = curP ? _orgExtractMentionEvent(curP, am, teams) : null;
      } else {
        const fresh = [];
        let maxSeq = ORG.seenSeq;
        for (const p of allP) {
          const seq = Number(p.seq) || 0;
          if (seq > ORG.seenSeq) {
            if (seq > maxSeq) maxSeq = seq;
            const ev = _orgExtractMentionEvent(p, am, teams);
            if (ev) fresh.push(ev);
          }
        }
        ORG.seenSeq = maxSeq;
        if (fresh.length) {
          hiveDraw();
          for (const ev of fresh) _orgEnqueueEvent(ev, false);
          return;
        }
      }
    }
    hiveDraw();
  }

  window.AgoraHive = {
    esc,
    isSessionClosed,
    colorOf: (n, queen = false) => tcol(queen ? 'coordinator' : n),
    avatarHtml: (name, queen = false) =>
      `<span class="msg-av bee" style="${hexBG(name, queen)}" aria-hidden="true"><img src="${beeImg(name, queen)}" alt="" width="22" height="18"></span>`,
    beeSrc: (name, queen = false) => beeImg(name, queen),
    spriteTag,
    paintSprites,
    computeReplayState,
    computeWorldLayout,
    computeL2HexCells,
    setSemanticView,
    setLayerToggles: (opts = {}) => {
      if (opts.relations != null) HV.showRelations = Boolean(opts.relations);
      if (opts.deps != null) HV.showDeps = Boolean(opts.deps);
      if (opts.mentions != null) HV.showMentions = Boolean(opts.mentions);
      hiveDraw();
    },
    getSemanticView: () => ({ level: HV.level, focusClusterId: HV.focusClusterId, focusTeamId: HV.focusTeamId, selClusterId: HV.selClusterId }),
    renderOverview,
    renderMembers,
    map,
    setInspectTab: (tab) => { HV.inspect.tab = tab; hiveDraw(); },
    selectMember: (aid) => { uiState.selectedAgentId = aid; },
    triggerCombatPost: (post, { inspect = false } = {}) => {
      const am = new Map((HV.args?.snap?.agents || []).map((a) => [a.agent_id, a]));
      const ev = _dfExtractEvent(post, am);
      if (!ev) return;
      DF.inspectSeq = inspect ? ev.seq : null;
      _dfEnqueueEvent(ev, true);
    },
    syncDogfightReplay: (post) => {
      _dfCancelAnim();
      DF.inspectSeq = null;
      const am = new Map((HV.args?.snap?.agents || []).map((a) => [a.agent_id, a]));
      DF.activeEvent = post ? _dfExtractEvent(post, am) : null;
      DF.renderedFxSeq = null;
      _dfDrawEffects();
      _dfRenderHud();
    },
    setDogfightFocus:(cid)=>{DF.focusFactionId=cid||null;hiveDraw();},
    getDogfightFocus:()=>DF.focusFactionId,
    resetDogfightLive:()=>{
      DF.inspectSeq=null;
      _dfCancelAnim();
      const allP = HV.args?.posts || HV.args?.snap?.posts || [];
      const am = new Map((HV.args?.snap?.agents || []).map((a) => [a.agent_id, a]));
      let latestEv = null;
      for (let i = allP.length - 1; i >= 0; i--) {
        const ev = _dfExtractEvent(allP[i], am);
        if (ev) { latestEv = ev; break; }
      }
      DF.activeEvent = latestEv;
      DF.renderedFxSeq = null;
      HV.args?.hooks?.onDogfightSpotlight?.(latestEv?.seq || null, true);
      hiveDraw();
    },
    isLive:_dfIsLive,
    dfFactionColor:_dfFC,
    dfExtractEvent:_dfEx,
    extractOrgMentionEvent: _orgExtractMentionEvent,
    resolveOrgRoutes: _orgResolveRoutes,
    computeOrgArcPath: _orgComputeArcPath,
    aggregateOrgMentionHistory: _orgAggregateHistory,
    syncOrgReplay: _orgSyncReplay,
    resetOrgLive: _orgResetLive,
    triggerOrgMentionPost: (post) => {
      const snap = HV.args?.snap;
      const am = new Map((snap?.agents || []).map((a) => [a.agent_id, a]));
      const ev = _orgExtractMentionEvent(post, am, snap?.teams || []);
      if (!ev) return;
      _orgEnqueueEvent(ev, true);
    },
  };
})();
