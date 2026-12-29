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
  const isCoordAgent = (a) => Boolean(a && (a.role === 'coordinator' || a.agent_id === 'coordinator'));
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
    const closed = !session || session.status === 'closed' || session.status === 'archived';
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
      <p>${esc(session ? (session.goal || session.summary || 'Coordinate clusters, teams, and multi-provider workers through the shared board.') : 'Create a session via /agora or agora_session_create to begin.')}</p>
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
    if (openFindings.length) {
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

    el.innerHTML = `<div class="pane embedded"><div class="o2">${alertsHtml.join('')}${goalHtml}${runHtml}${findingsHtml}${progHtml}${threadsSection}${teamHtml}</div></div>`;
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
      const btn = e.target.closest('[data-act], [data-open-member], [data-open-channel]');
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
      if (btn.dataset.openChannel) { hooks.onOpenChannel?.(btn.dataset.openChannel); return; }
      if (btn.dataset.openMember) {
        uiState.selectedAgentId = btn.dataset.openMember;
        hooks.onOpenMember?.(btn.dataset.openMember);
      }
    };
  }

  /* ================= Members Tab + Member Inspector ================= */
  function renderInspector(snap, agent, hooks) {
    if (!agent) return '';
    const runs = (snap.provider_runs || []).filter((r) => r.agent_id === agent.agent_id);
    const posts = (snap.posts || []).filter((p) => p.author_agent_id === agent.agent_id).slice(-20).reverse();
    const eff = agent.effective_permissions || snap.default_permissions || {};
    const custom = eff.custom && typeof eff.custom === 'object' ? eff.custom : {};
    const layers = agent.prompt_layers || {};
    const tab = uiState.inspectorTab;

    let body = '';
    if (tab === 'transcript') {
      const runsHtml = runs.length
        ? runs.map((r) =>
          `<div class="ag-receipt-row" data-testid="agora-receipt-row">` +
          `<div class="ag-receipt-top"><span><b>${esc(r.provider_id)}:${esc(r.model_id)}</b> · <span class="o2-pill ${r.status === 'ok' ? 'ok' : 'bad'}">${esc(r.status)}</span></span>` +
          `<span class="o2-mts">${Number(r.elapsed_ms) || 0}ms · ${fmtTokens((r.input_tokens || 0) + (r.output_tokens || 0))} tok</span></div>` +
          `<div class="ag-receipt-hash" title="${esc(r.receipt_sha256 || '')}">SHA-256: ${esc(r.receipt_sha256 || '(none)')}</div>` +
          (r.error ? `<div class="o2-mstat bad">${esc(r.error)}</div>` : '') +
          `</div>`).join('')
        : `<p class="hv-re">No external provider runs recorded for this member.</p>`;

      const postsHtml = posts.length
        ? posts.map((p) =>
          `<div class="ag-receipt-row">` +
          `<div class="ag-receipt-top"><button type="button" class="ref seq-ref" data-jump-seq="${p.seq}">#${p.seq}</button>` +
          `<span class="o2-pill mono">${esc(p.channel)}</span><span class="spacer"></span><span class="o2-mts">${esc(String(p.created_at || '').slice(11, 19))}</span></div>` +
          `<div style="font-size:12px;color:var(--o2-fg2);overflow-wrap:anywhere">${esc(String(p.body || '').slice(0, 220))}</div></div>`,
        ).join('')
        : `<p class="hv-re">No board posts yet.</p>`;

      body = `<div><div class="ag-subh">Provider Runs &amp; Receipts (${runs.length})</div><div style="display:flex;flex-direction:column;gap:6px">${runsHtml}</div></div>` +
        `<div><div class="ag-subh">Recent Posts (${posts.length})</div><div style="display:flex;flex-direction:column;gap:6px">${postsHtml}</div></div>`;
    } else if (tab === 'permissions') {
      const toggles = BUILTIN_PERMS.map((k) => {
        const on = Boolean(eff[k]);
        return `<label class="ag-perm-row" title="${esc(k)}"><span class="ag-perm-name">${esc(k)}</span>` +
          `<span class="switch"><input type="checkbox" data-perm-toggle="${esc(k)}" ${on ? 'checked' : ''} ${agent._virtual ? 'disabled' : ''}><span class="switch-track"></span></span></label>`;
      }).join('');
      const customEntries = Object.entries(custom);
      const customHtml = customEntries.length
        ? customEntries.map(([k, v]) =>
          `<span class="o2-pill mono">${esc(k)}=${esc(String(v))} <button type="button" class="o2-btn ghost" style="height:16px;padding:0 3px" data-perm-del="${esc(k)}" title="Delete custom permission">×</button></span>`,
        ).join('')
        : '<span style="font-size:12px;color:var(--o2-muted)">None</span>';
      const immHtml = (snap.immutable_denied_targets || []).map((t) => `<span class="o2-pill mono">${esc(t)}</span>`).join('');
      body = `<div><div class="ag-subh">Effective Permissions (Coordinator Controls)</div><div class="ag-perm-grid">${toggles}</div></div>` +
        `<div><div class="ag-subh">Custom Permissions</div><div style="display:flex;flex-wrap:wrap;gap:5px;margin-bottom:8px">${customHtml}</div>` +
        (agent._virtual ? '' :
          `<div class="ag-inline-form"><input type="text" class="ag-input" id="ag-cperm-k" placeholder="custom_key" value="${esc(uiState.customKey)}">` +
          `<input type="text" class="ag-input sm" id="ag-cperm-v" placeholder="true" value="${esc(uiState.customVal)}">` +
          `<button type="button" class="o2-btn" data-act="perm-add">+ Add</button></div>`) + `</div>` +
        `<div><div class="ag-subh">Immutable Safety Floor (Locked)</div><div style="display:flex;flex-wrap:wrap;gap:5px">${immHtml}</div></div>`;
    } else {
      const sha = agent.prompt_sha256 || '';
      const layerKeys = ['L0', 'L1', 'L2', 'L3'];
      const layersHtml = layerKeys.map((k) => {
        const txt = layers[k] || '';
        return `<details class="ag-layer" open><summary><span>${esc(LAYER_LABELS[k] || k)}</span><span class="o2-mts">${txt.length} chars</span></summary>` +
          `<pre>${esc(txt || '(not compiled)')}</pre></details>`;
      }).join('');
      body = `<div class="ag-receipt-row"><div class="ag-receipt-top"><span>Topology: <b>${esc(agent.topology_kind || 'solo')}</b></span>` +
        `<span class="o2-mts">SHA-256: ${esc(sha ? sha.slice(0, 16) + '…' : 'n/a')}</span></div></div>` + layersHtml;
    }

    return `<section class="hv-card ag-inspector" data-testid="agora-member-inspector">
      <div class="hv-ch">
        <div class="hv-cht">
          <b>@${esc(agent.display_name || agent.agent_id)}</b>
          <span>${esc(agent.role)} · ${esc(agent.provider_id)}:${esc(agent.model_id)} · ${esc(agent.status)}</span>
        </div>
        <button type="button" class="icon-btn" data-act="close-ins" title="Close inspector" aria-label="Close inspector">
          <svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>
        </button>
      </div>
      <div class="ag-ins-bar">
        <div class="segmented" role="tablist" aria-label="Inspector sections">
          <button type="button" class="${tab === 'transcript' ? 'on' : ''}" data-ins-tab="transcript" aria-pressed="${tab === 'transcript'}">Transcript &amp; Receipts</button>
          <button type="button" class="${tab === 'permissions' ? 'on' : ''}" data-ins-tab="permissions" aria-pressed="${tab === 'permissions'}">Permissions</button>
          <button type="button" class="${tab === 'prompt' ? 'on' : ''}" data-ins-tab="prompt" aria-pressed="${tab === 'prompt'}">Prompt (L0–L3)</button>
        </div>
      </div>
      <div class="ag-ins-body">${body}</div>
    </section>`;
  }

  function renderMembers(snap, el, hooks = {}) {
    if (!snap || !el) return;
    const closed = !snap.session || snap.session.status === 'closed';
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
      if (del && selectedAgent) {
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
      const actEl = e.target.closest('[data-act]');
      if (actEl) {
        const act = actEl.dataset.act;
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

  /* ================= Honeycomb Hive Map (Graph tab) ================= */
  const HV = { host: null, root: null, key: '', sessionId: null, beam: null, ro: null, args: null, zoom: 1, zmax: 1, focus: null, geo: null, lastZoom: 1, dragged: false, sel: null, cellIds: [], cardHtml: null };
  const HV_RING = [[0, -1], [1, -1], [1, 0], [0, 1], [-1, 1], [-1, 0]];
  const HV_FEW = { 1: [0], 2: [5, 1], 3: [0, 2, 4], 4: [5, 1, 4, 2], 5: [5, 0, 1, 4, 2] };

  function hiveSlots(n) {
    if (n < 1) return [];
    if (n < 6) return HV_FEW[n].map((k) => HV_RING[k]);
    const out = [], D = [[1, 0], [0, 1], [-1, 1], [-1, 0], [0, -1], [1, -1]];
    for (let k = 1; out.length < n; k++) {
      let q = 0, r = -k;
      D.forEach(([dq, dr]) => { for (let j = 0; j < k; j++) { out.push([q, r]); q += dq; r += dr; } });
    }
    return out.slice(0, n);
  }

  function hiveDraw() {
    const { root, args } = HV;
    if (!root || !args || !args.snap) return;
    const { snap, replayIdx, posts, hooks } = args;
    const stage = root.querySelector('.hv-stage'), svg = root.querySelector('.hv-svg');
    const layer = root.querySelector('.hv-bees'), sum = root.querySelector('.hv-sum'), view = root.querySelector('.hv-view');
    const W = Math.floor(root.querySelector('.hv').clientWidth);
    if (W < 40) return;

    const rs = computeReplayState(snap, replayIdx, posts);
    const key = `${snap.etag || ''}|${snap.active_session_id || ''}|${replayIdx ?? 'live'}|${W}|${HV.zoom}|${HV.sel || ''}`;
    if (key === HV.key) return;
    HV.key = key;

    const coord = findCoordinator(snap);
    const workers = (snap.agents || []).filter((a) => !isCoordAgent(a));
    const agentById = new Map((snap.agents || []).map((a) => [a.agent_id, a]));
    agentById.set(coord.agent_id, coord);

    // Build cells from Clusters + Standalone Teams + Flat workers
    const cells = [];
    const homed = new Set();
    for (const c of snap.clusters || []) {
      const cst = rs.clusters.get(c.cluster_id) || { status: 'active', verificationStatus: 'unverified', openFindings: 0, openCritical: 0, passedGates: 0, totalGates: 0 };
      const bees = workers.filter((a) => a.cluster_id === c.cluster_id).map((a) => a.agent_id);
      bees.forEach((id) => homed.add(id));
      const aliveBees = bees.filter((id) => rs.agents.get(id)?.alive !== false).length;
      const vs = cst.verificationStatus || 'unverified';
      const subLabel = cst.status === 'annihilated'
        ? 'ANNIHILATED'
        : cst.status === 'pending_disposition'
          ? 'PENDING'
          : cst.openCritical > 0
            ? `◆ ${cst.openCritical} crit`
            : cst.totalGates > 0
              ? `${cst.passedGates}/${cst.totalGates} gates`
              : vs !== 'unverified'
                ? vs
                : `${aliveBees}/${bees.length} live`;
      cells.push({
        id: c.cluster_id,
        kind: 'cluster',
        title: c.name,
        goal: c.mission || `${c.posture_mode} · ${vs} · ${cst.status}`,
        status: cst.status,
        verificationStatus: vs,
        bees,
        frac: cst.status === 'annihilated' ? 0 : (cst.totalGates > 0 ? cst.passedGates / cst.totalGates : (bees.length ? aliveBees / bees.length : 1)),
        subLabel,
      });
    }
    for (const t of (snap.teams || []).filter((x) => !x.cluster_id)) {
      const bees = workers.filter((a) => a.team_id === t.team_id && !homed.has(a.agent_id)).map((a) => a.agent_id);
      bees.forEach((id) => homed.add(id));
      const aliveBees = bees.filter((id) => rs.agents.get(id)?.alive !== false).length;
      cells.push({
        id: `team:${t.team_id}`,
        kind: 'team',
        title: (t.private_room_enabled ? '🔒 ' : '') + t.name,
        goal: `Team · ${t.mention_policy}`,
        status: t.status || 'active',
        bees,
        frac: bees.length ? aliveBees / bees.length : 1,
        subLabel: `${aliveBees}/${bees.length} live`,
      });
    }
    const rest = workers.filter((a) => !homed.has(a.agent_id)).map((a) => a.agent_id);
    if (rest.length) {
      const aliveBees = rest.filter((id) => rs.agents.get(id)?.alive !== false).length;
      cells.push({
        id: '_flat',
        kind: 'flat',
        title: cells.length ? 'Unassigned' : 'Swarm',
        goal: 'Flat swarm workers',
        status: 'active',
        bees: rest,
        frac: aliveBees / rest.length,
        subLabel: `${aliveBees}/${rest.length} live`,
      });
    }

    const slots = hiveSlots(cells.length);
    const selC = cells.find((c) => c.id === HV.sel) || null;
    if (!selC) HV.sel = null;
    HV.cellIds = cells.map((c) => c.id);

    const K = Math.sqrt(3) / 2;
    const ux = (q) => 1.5 * q, uy = (q, r) => 2 * K * (r + q / 2);
    const xs = [0, ...slots.map(([q]) => ux(q))], ys = [0, ...slots.map(([q, r]) => uy(q, r))];
    const spanX = Math.max(...xs) - Math.min(...xs) + 2;
    const spanY = Math.max(...ys) - Math.min(...ys) + 2 * K;
    const fit = (W - 8) / spanX, gap = fit < 44 ? 3 : 7;
    const Rfit = Math.max(18, Math.min(108, fit - gap / 2));
    const zmax = Math.max(1, 108 / Rfit);
    HV.zmax = zmax;
    HV.zoom = Math.max(1, Math.min(zmax, HV.zoom));
    HV.key = `${snap.etag || ''}|${snap.active_session_id || ''}|${replayIdx ?? 'live'}|${W}|${HV.zoom}|${HV.sel || ''}`;
    const R = Math.min(108, Rfit * HV.zoom), G = R + gap / 2;
    const mode = R >= 76 ? 'full' : R >= 40 ? 'mid' : 'tiny';
    const CW = Math.max(W, Math.ceil(spanX * G + 8));
    const ox = CW / 2 - ((Math.max(...xs) + Math.min(...xs)) / 2) * G;
    const oy = 4 + K * R - Math.min(...ys) * G;
    const H = Math.ceil(spanY * G + 8);

    const hex = (x, y, r, a0) => {
      let d = '';
      for (let k = 0; k < 6; k++) {
        const a = ((a0 + 60 * k) * Math.PI) / 180;
        d += (k ? 'L' : 'M') + (x + r * Math.cos(a)).toFixed(1) + ' ' + (y + r * Math.sin(a)).toFixed(1);
      }
      return d + 'Z';
    };
    const clip = (t, max) => { const s = String(t); return s.length > max ? s.slice(0, Math.max(1, max - 1)).trimEnd() + '…' : s; };
    const names = R >= 88;
    const pos = {};
    const cellCenter = new Map();
    const tucked = new Set();

    let cellSvg = '', textSvg = '', selSvg = '';
    const drawCell = (x, y, frac, cls, progCls, tip, k, dataStatus = 'active', cellId = '') => {
      cellSvg += `<path class="hv-cell${cls ? ' ' + cls : ''}" data-c="${k}" data-cell-id="${esc(cellId)}" data-cell-status="${esc(dataStatus)}" d="${hex(x, y, R, 0)}"><title>${esc(tip)}</title></path>`;
      if (frac > 0 && mode !== 'tiny') {
        cellSvg += `<path class="hv-prog${progCls ? ' ' + progCls : ''}" pathLength="1" stroke-dasharray="${Math.min(1, frac).toFixed(3)} 1" d="${hex(x, y, R - 2, -120)}"/>`;
      }
    };

    const aliveClusters = cells.filter((c) => c.kind === 'cluster' && c.status !== 'annihilated').length;
    const totalClusters = cells.filter((c) => c.kind === 'cluster').length;
    const hubSub = totalClusters ? `${aliveClusters}/${totalClusters} alive` : `${workers.length} workers`;
    drawCell(ox, oy, totalClusters ? aliveClusters / totalClusters : 1, mode === 'tiny' ? 'hub' : '', '', `Coordinator · ${hubSub}`, -1, 'active', 'coordinator');
    cellCenter.set('coordinator', { x: ox, y: oy });

    if (mode === 'full') {
      pos[coord.agent_id] = { x: ox, y: oy - R * 0.14, size: 'q' };
      textSvg += `<text class="hv-t" x="${ox}" y="${(oy + R * 0.44).toFixed(1)}">Coordinator</text><text class="hv-n" x="${ox}" y="${(oy + R * 0.44 + 14).toFixed(1)}">${esc(hubSub)}</text>`;
    } else if (mode === 'mid') {
      pos[coord.agent_id] = { x: ox, y: oy - 6, size: 'm' };
      textSvg += `<text class="hv-n sm" x="${ox}" y="${(oy + R * 0.60).toFixed(1)}">${esc(hubSub)}</text>`;
    } else {
      pos[coord.agent_id] = { x: ox, y: oy, size: R >= 26 ? 'm' : 'xs' };
    }

    cells.forEach((c, k) => {
      const [q, r] = slots[k], x = ox + ux(q) * G, y = oy + uy(q, r) * G;
      cellCenter.set(c.id, { x, y });
      const dead = c.status === 'annihilated';
      const pendingDisp = c.status === 'pending_disposition';
      const vSt = c.verificationStatus || 'unverified';
      const cellCls = [dead ? 'annihilated' : pendingDisp ? 'pending_disposition' : vSt === 'blocked' ? 'blocked' : vSt === 'challenged' ? 'challenged' : (vSt === 'verified' ? 'full' : ''), c === selC ? 'sel' : ''].filter(Boolean).join(' ');
      const progCls = dead || vSt === 'blocked' ? 'zero' : (vSt === 'challenged' || pendingDisp ? 'low' : '');
      const tip = `${c.title} · ${c.subLabel} · ${c.bees.map((id) => '@' + (agentById.get(id)?.display_name || id)).join(', ')}`;
      drawCell(x, y, c.frac, cellCls, progCls, tip, k, c.status, c.id);
      if (c === selC) selSvg = `<path class="hv-selring" d="${hex(x, y, R + 1.5, 0)}"/>`;

      if (mode === 'tiny') {
        const pick = R >= 18 ? c.bees[0] : null;
        c.bees.forEach((id) => {
          if (id === pick) pos[id] = { x, y, size: 'xs' };
          else { pos[id] = { x, y, cell: true }; tucked.add(id); }
        });
        return;
      }
      if (mode === 'mid') {
        const ty = y - K * R + 15;
        const breached = vSt === 'challenged' || vSt === 'blocked' || pendingDisp;
        textSvg += `<text class="hv-t sm${dead ? ' dead' : ''}" x="${x.toFixed(1)}" y="${ty.toFixed(1)}">${esc(clip(c.title, Math.max(6, Math.floor((R + 8) / 6.2))))}</text>` +
          `<text class="hv-n sm${dead ? ' bad' : breached ? ' warn' : ''}" x="${x.toFixed(1)}" y="${(ty + 12).toFixed(1)}">${esc(c.subLabel)}</text>`;
        const show = c.bees.length > 3 ? c.bees.slice(0, 2) : c.bees, by = y + R * 0.34;
        show.forEach((id, j) => {
          pos[id] = { x: x + (j - (show.length - 1 + (show.length < c.bees.length ? 1 : 0)) / 2) * 24, y: by, size: 'xs' };
        });
        if (show.length < c.bees.length) {
          textSvg += `<text class="hv-n sm" x="${(x + 24).toFixed(1)}" y="${(by + 4).toFixed(1)}">+${c.bees.length - show.length}</text>`;
          c.bees.slice(show.length).forEach((id) => { pos[id] = { x: x + 24, y: by, size: 'xs' }; tucked.add(id); });
        }
        return;
      }
      const ty = y - K * R + 24;
      const breached = vSt === 'challenged' || vSt === 'blocked' || pendingDisp;
      textSvg += `<text class="hv-t${dead ? ' dead' : ''}" x="${x.toFixed(1)}" y="${ty.toFixed(1)}">${esc(clip(c.title, 15))}</text>` +
        `<text class="hv-n${dead ? ' bad' : breached ? ' warn' : ''}" x="${x.toFixed(1)}" y="${(ty + 14).toFixed(1)}">${esc(c.subLabel)}</text>`;
      const per = Math.max(2, Math.min(3, Math.floor((1.6 * R) / 50))), cap = per * 2;
      const show = c.bees.length > cap ? c.bees.slice(0, cap - 1) : c.bees;
      const sw = Math.min(56, (1.6 * R) / per);
      const rows = show.length > per ? [show.slice(0, per), show.slice(per)] : [show];
      const rg = names ? 50 : 38;
      const top = ty + 22, bot = y + K * R - (names ? 14 : 6);
      const y0 = (top + bot) / 2 - ((rows.length - 1) * rg) / 2 - (names ? 5 : 0);
      rows.forEach((rw, ri) => rw.forEach((id, j) => {
        pos[id] = { x: x + (j - (rw.length - 1) / 2) * sw, y: y0 + ri * rg, size: 'm' };
      }));
      if (show.length < c.bees.length) {
        const lr = rows[rows.length - 1], px = x + ((lr.length + 1) / 2) * sw - sw / 2 + 4, py = y0 + (rows.length - 1) * rg;
        textSvg += `<text class="hv-n" x="${px.toFixed(1)}" y="${(py + 4).toFixed(1)}">+${c.bees.length - show.length}</text>`;
        c.bees.slice(show.length).forEach((id) => { pos[id] = { x: px, y: py, size: 'xs' }; tucked.add(id); });
      }
    });

    // Beams: current post mentions + open adversarial attacks
    const curPost = rs.currentPost;
    const fresh = Boolean(curPost && HV.beam !== curPost.seq);
    const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const PAD = { q: 36, m: 24, xs: 13 };
    const hexBorderDist = (dx, dy) => {
      const a = ((Math.atan2(dy, dx) % (Math.PI / 3)) + Math.PI / 3) % (Math.PI / 3);
      return (K * R) / Math.cos(a - Math.PI / 6);
    };
    const padOf = (p, dx, dy, len) => {
      if (p.cellEdge) {
        const edge = hexBorderDist(dx, dy);
        return Math.min(edge, Math.max(8, (len - 18) / 2));
      }
      return p.cell ? R * 0.45 : (PAD[p.size] || 22);
    };
    const head = (fx, fy, x, y, cls) => {
      const l = Math.hypot(x - fx, y - fy) || 1, tx = (x - fx) / l, ty = (y - fy) / l, bx = x - tx * 10, by = y - ty * 10;
      return `<path class="hv-ah${cls ? ' ' + cls : ''}" d="M${x.toFixed(1)} ${y.toFixed(1)}L${(bx - ty * 3.8).toFixed(1)} ${(by + tx * 3.8).toFixed(1)}L${(bx + ty * 3.8).toFixed(1)} ${(by - tx * 3.8).toFixed(1)}Z"/>`;
    };
    const drawn = new Set();
    const link = (a, b, cls) => {
      if (!a || !b) return '';
      const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
      const pa = padOf(a, dx, dy, len), pb = padOf(b, -dx, -dy, len);
      if (len < pa + pb + 6) return '';
      const lid = `${cls}|${a.x.toFixed(0)},${a.y.toFixed(0)}|${b.x.toFixed(0)},${b.y.toFixed(0)}`;
      if (drawn.has(lid)) return '';
      drawn.add(lid);
      const vx = dx / len, vy = dy / len;
      const x1 = a.x + vx * pa, y1 = a.y + vy * pa, x2 = b.x - vx * pb, y2 = b.y - vy * pb;
      const bend = Math.min(26, (len - pa - pb) * 0.2);
      const mx = (x1 + x2) / 2 - vy * bend, my = (y1 + y2) / 2 + vx * bend;
      const cut = cls !== 'beam' ? 9 : 0, hl = Math.hypot(x2 - mx, y2 - my) || 1;
      const ex = x2 - ((x2 - mx) / hl) * cut, ey = y2 - ((y2 - my) / hl) * cut;
      const d = `M${x1.toFixed(1)} ${y1.toFixed(1)} Q${mx.toFixed(1)} ${my.toFixed(1)} ${ex.toFixed(1)} ${ey.toFixed(1)}`;
      const dot = cls !== 'beam' ? '' : (fresh && !still)
        ? `<circle class="hv-bd" r="2.5"><animateMotion class="hv-fly" dur="0.7s" begin="indefinite" fill="freeze" path="${d}"/></circle>`
        : `<circle class="hv-bd" r="2.5" cx="${x2.toFixed(1)}" cy="${y2.toFixed(1)}"/>`;
      return `<path class="hv-ln ${cls}" d="${d}"/>` + dot + (cls !== 'beam' ? head(mx, my, x2, y2, cls === 'attack' ? 'attack' : '') : '');
    };

    let lines = '';
    for (const fnd of (rs.openFindings || new Map()).values()) {
      const a = fnd.reporter_cluster_id && cellCenter.get(fnd.reporter_cluster_id);
      const b = fnd.target_cluster_id && cellCenter.get(fnd.target_cluster_id);
      if (a && b && fnd.reporter_cluster_id !== fnd.target_cluster_id) lines += link({ ...a, cellEdge: true }, { ...b, cellEdge: true }, 'attack');
    }
    if (curPost) {
      const fromPos = pos[curPost.author_agent_id] || pos[coord.agent_id];
      const targets = [...new Set((curPost.mentions || []).map((m) => m.target_agent_id).filter(Boolean))];
      for (const tid of targets) {
        if (pos[tid] && fromPos) lines += link(fromPos, pos[tid], curPost.post_type === 'attack' ? 'attack' : 'beam');
      }
    }

    sum.hidden = cells.length <= 12;
    if (!sum.hidden) sum.innerHTML = `<span><b>${cells.length}</b> cells</span><span class="ok"><i></i>${aliveClusters} alive</span>`;

    root.querySelector('.hv').dataset.size = mode;
    stage.style.height = H + 'px';
    stage.style.width = CW + 'px';
    svg.setAttribute('viewBox', `0 0 ${CW} ${H}`);

    const zoomed = HV.zoom > 1.001, f = HV.focus;
    HV.focus = null;
    view.classList.toggle('zoomed', zoomed);
    view.style.height = zoomed ? Math.max(300, Math.min(Math.ceil(spanY * (Rfit + gap / 2) + 8), window.innerHeight - 180)) + 'px' : '';
    if (zoomed && f) {
      view.scrollLeft = ox + f.u * G - (f.ax ?? view.clientWidth / 2);
      view.scrollTop = oy + f.v * G - (f.ay ?? view.clientHeight / 2);
    }
    HV.geo = { ox, oy, G, units: [[0, 0], ...slots.map(([q, r]) => [ux(q), uy(q, r)])] };
    const zg = root.querySelector('.hv-zoom'), [zOut, zIn, zFit] = zg.querySelectorAll('button');
    zg.hidden = zmax < 1.15; zOut.disabled = zFit.disabled = !zoomed; zIn.disabled = HV.zoom > zmax - 0.001;
    root.querySelector('.hv').classList.toggle('can-zoom', zmax >= 1.15 && mode !== 'full');

    if (HV.lastZoom !== HV.zoom) {
      const j = HV.jump = (HV.jump || 0) + 1;
      layer.classList.add('jump');
      requestAnimationFrame(() => requestAnimationFrame(() => { if (j === HV.jump) layer.classList.remove('jump'); }));
      HV.lastZoom = HV.zoom;
    }

    svg.classList.toggle('fresh', fresh);
    HV.beam = curPost ? curPost.seq : null;
    svg.innerHTML = cellSvg + selSvg + lines + textSvg;
    svg.querySelectorAll('.hv-fly').forEach((a) => {
      const c = a.parentNode; c.style.opacity = 0; a.beginElement?.();
      requestAnimationFrame(() => { c.style.opacity = ''; });
    });
    layer.classList.toggle('names', names);

    const have = new Map([...layer.children].map((b) => [b.dataset.n, b]));
    Object.keys(pos).forEach((aid) => {
      if (tucked.has(aid)) return;
      const a = agentById.get(aid);
      if (!a) return;
      const queen = isCoordAgent(a);
      const ast = queen ? { status: snap.session?.status === 'active' ? 'working' : 'idle', alive: true, eliminated: false, retired: false }
        : (rs.agents.get(aid) || { status: 'idle', alive: true, eliminated: false, retired: false });
      const hvSt = !ast.born ? 'unborn' : ast.eliminated ? 'eliminated' : ast.retired ? 'retired' : ast.status === 'working' ? 'working' : ast.status === 'waiting' ? 'wait' : 'idle';
      const art = hvSt === 'working' ? 'working' : hvSt === 'wait' ? 'waiting_on' : 'landed';
      const size = pos[aid].size;
      let b = have.get(aid);
      if (!b) {
        b = document.createElement('button');
        b.type = 'button'; b.className = 'hv-bee'; b.dataset.n = aid;
        b.innerHTML = `${spriteTag(aid, art, queen)}<i class="hv-dot"></i><span class="hv-nm">${esc(a.display_name || aid)}</span>`;
        layer.appendChild(b);
      }
      have.delete(aid);
      if (b.dataset.art !== art) {
        b.dataset.art = art;
        b.querySelectorAll('.beebox, .beewrap').forEach((e) => { e.dataset.state = art; });
        paintSprites(b);
      }
      b.className = `hv-bee ${hvSt} sz-${size}${queen ? ' q' : ''}`;
      b.dataset.status = hvSt;
      const [bw, bh] = { q: [66, 54], m: [44, 36], xs: [22, 18] }[size];
      b.style.transform = `translate(${Math.round(pos[aid].x - bw / 2)}px,${Math.round(pos[aid].y - bh / 2)}px)`;
      const tip = `@${a.display_name || aid} · ${a.role} · ${hvSt}`;
      b.title = tip; b.setAttribute('aria-label', tip);
    });
    have.forEach((b) => b.remove());

    const card = root.querySelector('.hv-card');
    card.hidden = !selC;
    const cardHtml = !selC ? '' : `<div class="hv-ch"><div class="hv-cht"><b>${esc(selC.title)}</b><span>${esc(selC.goal)}</span></div>` +
      `<span class="hv-cc">${esc(selC.subLabel)}</span>` +
      `<button type="button" class="icon-btn" data-hvx title="Close" aria-label="Close"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg></button></div>` +
      (selC.bees.length
        ? `<ul class="hv-rows">${selC.bees.map((aid) => {
            const a = agentById.get(aid) || { agent_id: aid, display_name: aid, role: 'worker', model_id: '' };
            const ast = rs.agents.get(aid) || { status: 'idle', eliminated: false };
            const stCls = ast.eliminated ? 'eliminated' : ast.status === 'working' ? 'working' : ast.status === 'waiting' ? 'wait' : '';
            return `<li><button type="button" class="hv-row" data-n="${esc(aid)}"><img src="${beeImg(aid, false)}" alt="" width="44" height="36">` +
              `<span class="hv-rb"><span class="hv-rh"><b>@${esc(a.display_name || aid)}</b><i>${esc(a.role)} · ${esc(a.model_id)}</i></span></span>` +
              `<span class="hv-rs ${stCls}">${esc(ast.status)}</span></button></li>`;
          }).join('')}</ul>`
        : `<p class="hv-re">No agents in this cell.</p>`);
    if (HV.cardHtml !== cardHtml) { HV.cardHtml = cardHtml; card.innerHTML = cardHtml; }
  }

  function hiveZoom(z, ax, ay, k) {
    const view = HV.root?.querySelector('.hv-view'), g = HV.geo;
    if (!view || !g) return;
    z = Math.max(1, Math.min(HV.zmax || 1, z));
    const unit = k != null && g.units[k + 1];
    const cx = ax ?? view.clientWidth / 2, cy = ay ?? view.clientHeight / 2;
    HV.focus = unit ? { u: unit[0], v: unit[1] } : { u: (view.scrollLeft + cx - g.ox) / g.G, v: (view.scrollTop + cy - g.oy) / g.G, ax, ay };
    if (z === HV.zoom) { HV.focus = null; return; }
    HV.zoom = z;
    hiveDraw();
  }

  function map(snap, el, opts = {}, hooks = {}) {
    if (!snap || !el) return;
    const sid = snap.active_session_id || '';
    if (HV.host !== el || !HV.root || !HV.root.isConnected || HV.sessionId !== sid) {
      el.innerHTML = `<div class="pane embedded"><div class="o2 hv"><div class="hv-bar"><div class="hv-sum" hidden></div>` +
        `<div class="btn-group hv-zoom" role="group" aria-label="Zoom" hidden>` +
        `<button type="button" class="icon-btn" data-hvz="out" title="Zoom out" aria-label="Zoom out"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8h9"/></svg></button>` +
        `<button type="button" class="icon-btn" data-hvz="in" title="Zoom in" aria-label="Zoom in"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8h9M8 3.5v9"/></svg></button>` +
        `<button type="button" class="icon-btn" data-hvz="fit" title="Fit Hive" aria-label="Fit Hive"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true"><path d="M3 6V3h3M10 3h3v3M13 10v3h-3M6 13H3v-3"/></svg></button></div></div>` +
        `<div class="hv-view"><div class="hv-stage"><svg class="hv-svg" role="img" aria-label="Agora Hive honeycomb"></svg><div class="hv-bees"></div></div></div>` +
        `<div class="hv-key" aria-hidden="true"><span><i class="hv-kd"></i>Verified / Alive</span><span><i></i>Mention beam</span><span><i class="hv-ka"></i>Open Finding</span></div>` +
        `<section class="hv-card" aria-live="polite" hidden></section></div></div>`;
      Object.assign(HV, { host: el, root: el.firstElementChild, key: '', sessionId: sid, beam: null, zoom: 1, zmax: 1, focus: null, geo: null, lastZoom: 1, dragged: false, sel: null, cellIds: [], cardHtml: null });
      const view = HV.root.querySelector('.hv-view');
      HV.root.addEventListener('click', (e) => {
        if (HV.dragged) { HV.dragged = false; return; }
        const zb = e.target.closest('[data-hvz]');
        if (zb) { hiveZoom(zb.dataset.hvz === 'fit' ? 1 : HV.zoom * (zb.dataset.hvz === 'in' ? 1.6 : 1 / 1.6)); return; }
        if (e.target.closest('[data-hvx]')) { HV.sel = null; hiveDraw(); return; }
        const row = e.target.closest('.hv-row');
        if (row) { uiState.selectedAgentId = row.dataset.n; HV.args?.hooks?.onOpenMember?.(row.dataset.n); return; }
        const b = e.target.closest('.hv-bee');
        if (b) { uiState.selectedAgentId = b.dataset.n; HV.args?.hooks?.onOpenMember?.(b.dataset.n); return; }
        const c = e.target.closest('.hv-cell');
        const id = c ? HV.cellIds[Number(c.dataset.c)] : null;
        if (id != null || (HV.sel && e.target.closest('.hv-view'))) {
          HV.sel = id != null && id !== HV.sel ? id : null;
          hiveDraw();
        }
      });
      view.addEventListener('wheel', (e) => {
        if (!e.ctrlKey && !e.metaKey) return;
        e.preventDefault();
        const b = view.getBoundingClientRect();
        hiveZoom(HV.zoom * Math.exp(-e.deltaY * 0.01), e.clientX - b.left, e.clientY - b.top);
      }, { passive: false });
      view.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 || !view.classList.contains('zoomed')) return;
        const x0 = e.clientX, y0 = e.clientY, sl = view.scrollLeft, st = view.scrollTop;
        let moved = false;
        const move = (ev) => {
          const dx = ev.clientX - x0, dy = ev.clientY - y0;
          if (!moved && Math.hypot(dx, dy) < 5) return;
          moved = true; view.classList.add('panning'); view.scrollLeft = sl - dx; view.scrollTop = st - dy;
        };
        const up = () => {
          window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); window.removeEventListener('pointercancel', up);
          view.classList.remove('panning');
          if (moved) { HV.dragged = true; setTimeout(() => { HV.dragged = false; }, 0); }
        };
        window.addEventListener('pointermove', move); window.addEventListener('pointerup', up); window.addEventListener('pointercancel', up);
      });
      if (HV.ro) HV.ro.disconnect();
      HV.ro = new ResizeObserver(() => hiveDraw());
      HV.ro.observe(HV.root);
    }
    HV.args = { snap, replayIdx: opts.replayIdx ?? null, posts: opts.posts || snap.posts || [], hooks };
    hiveDraw();
  }

  window.AgoraHive = {
    esc,
    colorOf: (n, queen = false) => tcol(queen ? 'coordinator' : n),
    avatarHtml: (name, queen = false) =>
      `<span class="msg-av bee" style="${hexBG(name, queen)}" aria-hidden="true"><img src="${beeImg(name, queen)}" alt="" width="22" height="18"></span>`,
    beeSrc: (name, queen = false) => beeImg(name, queen),
    spriteTag,
    paintSprites,
    computeReplayState,
    renderOverview,
    renderMembers,
    map,
    selectMember: (aid) => { uiState.selectedAgentId = aid; },
  };
})();
