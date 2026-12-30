import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
SIDECAR_DIR = ROOT / "sidecars" / "agora_board"


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        cwd=str(ROOT),
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestUiAnimations(unittest.TestCase):
    def test_js_syntax_check_modified_files(self):
        for name in ("hive.js", "app.js"):
            p = SIDECAR_DIR / name
            proc = subprocess.run(
                ["node", "--check", str(p)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"node --check failed for {name}: {proc.stderr}")

    def test_css_tokens_and_reduced_motion_rules(self):
        styles = (SIDECAR_DIR / "styles.css").read_text(encoding="utf-8")
        hive_css = (SIDECAR_DIR / "hive.css").read_text(encoding="utf-8")
        app_js = (SIDECAR_DIR / "app.js").read_text(encoding="utf-8")

        # Light & dark theme yellow mention tokens
        self.assertIn("--org-mention: #eab308", styles)
        self.assertIn("--org-mention: #facc15", styles)
        self.assertIn("--org-mention-glow:", styles)
        self.assertIn("--org-mention-trail:", styles)

        # Org FX overlay & animation classes
        for cls in (
            ".org-fx",
            ".org-mention-bar",
            ".org-arc-live",
            ".org-comet-trail",
            ".org-comet-dot",
            ".org-target-ping",
            ".org-dep-edge",
            ".org-rel-edge",
            ".org-hist-arc",
            ".org-flash-out",
            ".org-flash-in",
        ):
            self.assertIn(cls, hive_css, f"Missing CSS rule for {cls}")

        # Reduced-motion disables animation and shows static arrow + endpoint dot
        rm_idx = hive_css.find("@media (prefers-reduced-motion: reduce)")
        self.assertGreater(rm_idx, -1)
        rm_block = hive_css[rm_idx : rm_idx + 1200]
        self.assertIn(".org-arc-live", rm_block)
        self.assertIn(".org-comet-trail", rm_block)
        self.assertIn(".org-comet-dot", rm_block)
        self.assertIn("display: none !important", rm_block)

        # Replay integration in app.js
        self.assertIn("syncOrgReplay", app_js)
        self.assertIn("resetOrgLive", app_js)

    def test_org_mention_routing_arc_geometry_and_history_in_node(self):
        hive_js_path = (SIDECAR_DIR / "hive.js").as_posix()
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(hive_js_path)}, 'utf8');

const sandbox = {{
  window: {{
    addEventListener: () => {{}},
    devicePixelRatio: 1,
    matchMedia: () => ({{ matches: false }}),
  }},
  document: {{
    createElement: () => ({{ width: 0, height: 0, getContext: () => ({{ clearRect(){{}}, fillRect(){{}}, drawImage(){{}}, imageSmoothingEnabled: false }}), toDataURL: () => '' }}),
    querySelectorAll: () => [],
  }},
  requestAnimationFrame: (cb) => cb(),
  ResizeObserver: class {{ observe(){{}} disconnect(){{}} }},
  setTimeout,
  clearTimeout,
  console,
}};
vm.runInNewContext(code, sandbox);
const H = sandbox.window.AgoraHive;

const agents = new Map([
  ['coord', {{ agent_id: 'coord', role: 'coordinator', display_name: 'Coord' }}],
  ['a1', {{ agent_id: 'a1', role: 'worker', cluster_id: 'c_ui', team_id: 't_ui', display_name: 'UI Coder' }}],
  ['b1', {{ agent_id: 'b1', role: 'worker', cluster_id: 'c_qa', team_id: 't_qa', display_name: 'QA Eng' }}],
  ['b2', {{ agent_id: 'b2', role: 'reviewer', cluster_id: 'c_qa', team_id: 't_qa', display_name: 'QA Lead' }}],
  ['d1', {{ agent_id: 'd1', role: 'worker', cluster_id: 'c_opt', team_id: 't_opt', display_name: 'Opt' }}],
  ['e1', {{ agent_id: 'e1', role: 'worker', cluster_id: 'c_orch', team_id: 't_orch', display_name: 'Orch' }}],
  ['f1', {{ agent_id: 'f1', role: 'worker', cluster_id: 'c_cl', team_id: 't_cl', display_name: 'Claude' }}],
  ['g1', {{ agent_id: 'g1', role: 'worker', cluster_id: 'c_aud', team_id: 't_aud', display_name: 'Audit' }}],
]);
const teams = [{{ team_id: 't_qa', cluster_id: 'c_qa' }}, {{ team_id: 't_ui', cluster_id: 'c_ui' }}];

// 1. Multi-agent mention to same dept collapses to 1 L0 arc with aggregated targetAgentIds.
const pCross = {{
  seq: 10, channel: '#public', post_type: 'message', author_agent_id: 'a1', author_kind: 'agent',
  body: 'Review please @agent:b1 @agent:b2',
  mentions: [
    {{ mention_kind: 'agent', target_agent_id: 'b1', raw_token: '@agent:b1' }},
    {{ mention_kind: 'agent', target_agent_id: 'b2', raw_token: '@agent:b2' }},
    {{ mention_kind: 'agent', target_agent_id: 'a1', raw_token: '@agent:a1' }}, // self ignored
  ],
}};
const evCross = H.extractOrgMentionEvent(pCross, agents, teams);
const rCross = H.resolveOrgRoutes(evCross, 'L0');

// 2. Internal #cluster:* room MUST NOT draw cross-dept arcs on L0.
const pInt = {{
  seq: 11, channel: '#cluster:c_ui', post_type: 'message', author_agent_id: 'a1', author_kind: 'agent',
  body: 'Internal ping @agent:b1',
  mentions: [{{ mention_kind: 'agent', target_agent_id: 'b1', raw_token: '@agent:b1' }}],
}};
const evInt = H.extractOrgMentionEvent(pInt, agents, teams);
const rInt = H.resolveOrgRoutes(evInt, 'L0');

// 3. @all broadcast capped to 4 arcs, prioritizing direct mention ahead of broadcast targets.
const pAll = {{
  seq: 12, channel: '#public', post_type: 'message', author_agent_id: 'coord', author_kind: 'agent',
  body: '@all @cluster:c_aud update',
  mentions: [
    {{ mention_kind: 'all', target_agent_id: 'a1', raw_token: '@all' }},
    {{ mention_kind: 'all', target_agent_id: 'b1', raw_token: '@all' }},
    {{ mention_kind: 'all', target_agent_id: 'd1', raw_token: '@all' }},
    {{ mention_kind: 'all', target_agent_id: 'e1', raw_token: '@all' }},
    {{ mention_kind: 'all', target_agent_id: 'f1', raw_token: '@all' }},
    {{ mention_kind: 'cluster', raw_token: '@cluster:c_aud' }},
  ],
}};
const evAll = H.extractOrgMentionEvent(pAll, agents, teams);
const rAll = H.resolveOrgRoutes(evAll, 'L0');

// 4. CEO post + system post ignored
const pCeo = {{ seq: 13, channel: '#public', post_type: 'message', author_kind: 'user', body: '@cluster:c_ui go', mentions: [{{ mention_kind: 'cluster', raw_token: '@cluster:c_ui' }}] }};
const evCeo = H.extractOrgMentionEvent(pCeo, agents, teams);
const rCeo = H.resolveOrgRoutes(evCeo, 'L0');
const evSys = H.extractOrgMentionEvent({{ seq: 14, post_type: 'system', author_kind: 'system', mentions: [{{ mention_kind: 'cluster', raw_token: '@cluster:c_ui' }}] }}, agents, teams);

// 5. L2 member-to-member route
const pPeer = {{ seq: 15, channel: '#team:t_qa', post_type: 'message', author_agent_id: 'b1', author_kind: 'agent', body: '@agent:b2 check', mentions: [{{ mention_kind: 'agent', target_agent_id: 'b2', raw_token: '@agent:b2' }}] }};
const evPeer = H.extractOrgMentionEvent(pPeer, agents, teams);
const rL2 = H.resolveOrgRoutes(evPeer, 'L2', 'c_qa', 't_qa');

// 6. History aggregation respects upToSeq (zero future leakage) and excludes internal L0 posts
const posts = [pCross, pInt, {{ ...pCross, seq: 20 }}, {{ ...pCross, seq: 30 }}];
const hist15 = H.aggregateOrgMentionHistory(posts, 15, agents, teams, 'L0');
const hist25 = H.aggregateOrgMentionHistory(posts, 25, agents, teams, 'L0');

// 7. Arc geometry across desktop cross-col, same-col, and compact mobile gutter
const leftTop = {{ left: 20, right: 260, top: 100, bottom: 170, cx: 140, cy: 135 }};
const rightTop = {{ left: 340, right: 580, top: 100, bottom: 170, cx: 460, cy: 135 }};
const leftBot = {{ left: 20, right: 260, top: 280, bottom: 350, cx: 140, cy: 315 }};
const gCross = H.computeOrgArcPath(leftTop, rightTop, {{ stageW: 600, compact: false }});
const gSameCol = H.computeOrgArcPath(leftTop, leftBot, {{ stageW: 600, compact: false }});
const gCompact = H.computeOrgArcPath(leftTop, leftBot, {{ stageW: 360, compact: true }});

console.log(JSON.stringify({{
  rCross, rInt, rAll, rCeo, evSys, rL2, hist15, hist25, gCross, gSameCol, gCompact,
}}));
"""
        out = _run_node(script)

        # Collapsed cross-dept mention
        self.assertEqual(len(out["rCross"]), 1)
        self.assertEqual(out["rCross"][0]["kind"], "arc")
        self.assertEqual(out["rCross"][0]["from"]["key"], "dept:c_ui")
        self.assertEqual(out["rCross"][0]["to"]["key"], "dept:c_qa")
        self.assertEqual(out["rCross"][0]["targetAgentIds"], ["b1", "b2"])

        # Internal isolation on L0
        self.assertEqual(len(out["rInt"]), 1)
        self.assertEqual(out["rInt"][0]["kind"], "intra")

        # Broadcast cap & direct-first priority
        self.assertEqual(len(out["rAll"]), 4)
        self.assertEqual(out["rAll"][0]["to"]["key"], "dept:c_aud")
        self.assertFalse(out["rAll"][0]["isBroadcast"])
        self.assertTrue(out["rAll"][1]["isBroadcast"])

        # CEO & System handling
        self.assertEqual(out["rCeo"][0]["from"]["key"], "ceo")
        self.assertEqual(out["rCeo"][0]["to"]["key"], "dept:c_ui")
        self.assertIsNone(out["evSys"])

        # L2 member-to-member route
        self.assertEqual(len(out["rL2"]), 1)
        self.assertEqual(out["rL2"][0]["kind"], "arc")
        self.assertEqual(out["rL2"][0]["from"]["key"], "member:b1")
        self.assertEqual(out["rL2"][0]["to"]["key"], "member:b2")

        # Replay no future leak
        self.assertEqual(out["hist15"][0]["count"], 1)
        self.assertEqual(out["hist25"][0]["count"], 2)

        # Geometry sanity (no NaN, correct outer gutters)
        for key in ("gCross", "gSameCol", "gCompact"):
            self.assertNotIn("NaN", out[key]["d"])
            self.assertNotIn("NaN", out[key]["headD"])
        self.assertAlmostEqual(out["gCross"]["start"]["x"], 260.0)
        self.assertAlmostEqual(out["gCross"]["end"]["x"], 340.0)
        self.assertLess(out["gSameCol"]["ctrl"]["x"], 20.0)  # bowed into left outer margin
        self.assertGreater(out["gCompact"]["ctrl"]["x"], 260.0)  # bowed into right gutter

    def test_poll_redraw_survival_xss_escaping_toggles_and_reduced_motion(self):
        hive_js_path = (SIDECAR_DIR / "hive.js").as_posix()
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(hive_js_path)}, 'utf8');

function makeNode(tag = 'div', attrs = {{}}) {{
  const classes = new Set();
  let _html = '';
  const el = {{
    tagName: tag.toUpperCase(),
    dataset: {{ ...attrs }},
    style: {{ setProperty(){{}}, removeProperty(){{}}, transform: '' }},
    hidden: false,
    isConnected: true,
    clientWidth: 720,
    children: [],
    classList: {{
      add(...xs) {{ xs.forEach((x) => classes.add(x)); }},
      remove(...xs) {{ xs.forEach((x) => classes.delete(x)); }},
      toggle(x, f) {{ const on = f === undefined ? !classes.has(x) : Boolean(f); if (on) classes.add(x); else classes.delete(x); return on; }},
      contains(x) {{ return classes.has(x); }},
    }},
    get className() {{ return [...classes].join(' '); }},
    set className(v) {{ classes.clear(); String(v || '').split(/\\s+/).filter(Boolean).forEach((x) => classes.add(x)); }},
    attributes: {{}},
    setAttribute(k, v) {{ this.attributes[k] = String(v); }},
    getAttribute(k) {{ return this.attributes[k] ?? ''; }},
    addEventListener() {{}},
    appendChild(c) {{ this.children.push(c); return c; }},
    getBoundingClientRect() {{
      if (this.dataset._box) return this.dataset._box;
      return {{ left: 0, top: 0, right: 720, bottom: 420, width: 720, height: 420 }};
    }},
    get innerHTML() {{ return _html; }},
    set innerHTML(v) {{
      _html = String(v || '');
      this._htmlSets = (this._htmlSets || 0) + 1;
      if (this._onSetHtml) this._onSetHtml(_html);
    }},
    _htmlSets: 0,
    _map: new Map(),
    _all: new Map(),
    querySelector(sel) {{ return this._map.get(sel) || null; }},
    querySelectorAll(sel) {{ return this._all.get(sel) || []; }},
  }};
  return el;
}}

function runScenario(reducedMotion) {{
  let beginCount = 0;
  const timers = [];
  const makeOrgHost = () => {{
    const host = makeNode('div');
    const bar = makeNode('div');
    const stage = makeNode('div');
    stage.dataset._box = {{ left: 0, top: 0, right: 720, bottom: 420, width: 720, height: 420 }};
    const lines = makeNode('svg');
    const content = makeNode('div');
    const fx = makeNode('svg');
    const gDeps = makeNode('g');
    const gRels = makeNode('g');
    const gHist = makeNode('g');
    const gLive = makeNode('g');
    gLive._all.set('.org-dot-anim', [{{ beginElement: () => {{ beginCount++; }} }}]);
    fx._map.set('.org-fx-deps', gDeps);
    fx._map.set('.org-fx-rels', gRels);
    fx._map.set('.org-fx-history', gHist);
    fx._map.set('.org-fx-live', gLive);

    const nCeo = makeNode('button', {{ orgCeo: '1', _box: {{ left: 240, top: 10, right: 480, bottom: 72, width: 240, height: 62 }} }});
    const nRoot = makeNode('button', {{ orgRole: 'root', _box: {{ left: 240, top: 92, right: 480, bottom: 154, width: 240, height: 62 }} }});
    const nUi = makeNode('button', {{ orgDept: 'c_ui', _box: {{ left: 20, top: 190, right: 320, bottom: 266, width: 300, height: 76 }} }});
    const nQa = makeNode('button', {{ orgDept: 'c_qa', _box: {{ left: 400, top: 190, right: 700, bottom: 266, width: 300, height: 76 }} }});
    stage._map.set('[data-org-ceo="1"]', nCeo);
    stage._map.set('[data-org-role="root"]', nRoot);
    stage._all.set('[data-org-dept]', [nUi, nQa]);
    stage._all.set('[data-org-child="1"]', [nUi, nQa]);
    stage._all.set('.org-pair', []);
    stage._all.set('.org-flash-out, .org-flash-in', []);

    host._map.set('.org-mention-bar', bar);
    host._map.set('.org-stage', stage);
    host._map.set('.org-lines', lines);
    host._map.set('.org-content', content);
    host._map.set('.org-fx', fx);
    host._onSetHtml = () => {{}};
    return {{ host, bar, stage, content, fx, gDeps, gRels, gHist, gLive, nUi, nQa }};
  }};

  const org = makeOrgHost();
  const rootDiv = makeNode('div');
  const hvEl = makeNode('div');
  hvEl.clientWidth = 720;
  rootDiv._map.set('.hv', hvEl);
  rootDiv._map.set('.hv-view', makeNode('div'));
  rootDiv._map.set('.hv-org', org.host);
  rootDiv._map.set('.hv-kpis', makeNode('div'));
  rootDiv._map.set('.hv-focus-conns', makeNode('div'));
  rootDiv._map.set('.hv-key', makeNode('div'));
  rootDiv._map.set('.hv-stage', makeNode('div'));
  rootDiv._map.set('.hv-svg', makeNode('svg'));
  rootDiv._map.set('.hv-bees', makeNode('div'));
  rootDiv._map.set('.hv-sum', makeNode('div'));
  rootDiv._map.set('.hv-coordbar', makeNode('div'));
  rootDiv._map.set('[data-hv-drawer]', makeNode('section'));
  const mount = makeNode('div');
  mount.firstElementChild = rootDiv;

  const sandbox = {{
    window: {{
      addEventListener: () => {{}},
      devicePixelRatio: 1,
      matchMedia: () => ({{ matches: reducedMotion }}),
    }},
    document: {{
      createElement: () => ({{ width: 0, height: 0, getContext: () => ({{ clearRect(){{}}, fillRect(){{}}, drawImage(){{}}, imageSmoothingEnabled: false }}), toDataURL: () => '' }}),
      querySelectorAll: () => [],
    }},
    requestAnimationFrame: (cb) => cb(),
    ResizeObserver: class {{ observe(){{}} disconnect(){{}} }},
    setTimeout: (fn) => {{ timers.push(fn); return timers.length; }},
    clearTimeout: () => {{}},
    console,
  }};
  vm.runInNewContext(code, sandbox);
  const H = sandbox.window.AgoraHive;

  const baseSnap = {{
    etag: 'e1',
    active_session_id: 's1',
    session: {{ session_id: 's1', preset: 'expert_system', status: 'active' }},
    clusters: [
      {{ cluster_id: 'c_ui', name: 'UI <img src=x onerror=1>' }},
      {{ cluster_id: 'c_qa', name: 'QA Dept' }},
    ],
    teams: [],
    agents: [
      {{ agent_id: 'coord', role: 'coordinator', display_name: 'Coord', status: 'working' }},
      {{ agent_id: 'ui1', role: 'worker', cluster_id: 'c_ui', display_name: 'UI Coder', status: 'working' }},
      {{ agent_id: 'qa1', role: 'reviewer', cluster_id: 'c_qa', display_name: 'QA Lead', status: 'idle' }},
    ],
    work_items: [
      {{ work_id: 'w1', cluster_id: 'c_ui', status: 'in_progress' }},
      {{ work_id: 'w2', cluster_id: 'c_qa', status: 'blocked' }},
    ],
    work_dependencies: [{{ work_id: 'w2', depends_on_work_id: 'w1' }}],
    relations: [{{ source_cluster_id: 'c_ui', target_cluster_id: 'c_qa', relation: 'collaborative' }}],
    posts: [
      {{
        seq: 1, channel: '#public', post_type: 'message', author_agent_id: 'ui1', author_kind: 'agent',
        body: 'Ready <script>alert(1)</script> @agent:qa1',
        mentions: [{{ mention_kind: 'agent', target_agent_id: 'qa1', raw_token: '@agent:qa1' }}],
      }},
    ],
    events: [],
    findings: [],
    decisions: [],
  }};

  // 1. Initial mount
  H.map(baseSnap, mount);
  const liveAfterMount = org.gLive.innerHTML;
  const barAfterMount = org.bar.innerHTML;
  const orgSetsAfterMount = org.host._htmlSets;
  const gLiveSetsAfterMount = org.gLive._htmlSets;
  const beginAfterMount = beginCount;

  // 2. Poll redraw with bumped etag & NO new mention post -> ZERO teardown, ZERO live FX restart!
  const pollSnap = {{ ...baseSnap, etag: 'e2', agents: baseSnap.agents.map((a) => ({{ ...a, tokens_used: 99 }})) }};
  H.map(pollSnap, mount);
  const orgSetsAfterPoll = org.host._htmlSets;
  const gLiveSetsAfterPoll = org.gLive._htmlSets;
  const beginAfterPoll = beginCount;

  // 3. New mention post arrives -> triggers live update & animation
  const nextSnap = {{
    ...pollSnap,
    etag: 'e3',
    posts: [
      ...pollSnap.posts,
      {{
        seq: 2, channel: '#public', post_type: 'message', author_agent_id: 'qa1', author_kind: 'agent',
        body: 'Verified @agent:ui1',
        mentions: [{{ mention_kind: 'agent', target_agent_id: 'ui1', raw_token: '@agent:ui1' }}],
      }},
    ],
  }};
  H.map(nextSnap, mount);
  const gLiveSetsAfterNew = org.gLive._htmlSets;
  const beginAfterNew = beginCount;

  // 4. Enable Deps, Relations, Mentions toggles -> all 3 persistent SVG layers populate!
  H.setLayerToggles({{ deps: true, relations: true, mentions: true }});
  const depsHtml = org.gDeps.innerHTML;
  const relsHtml = org.gRels.innerHTML;
  const histHtml = org.gHist.innerHTML;

  return {{
    liveAfterMount, barAfterMount, orgSetsAfterMount, orgSetsAfterPoll,
    gLiveSetsAfterMount, gLiveSetsAfterPoll, gLiveSetsAfterNew,
    beginAfterMount, beginAfterPoll, beginAfterNew,
    depsHtml, relsHtml, histHtml,
  }};
}}

console.log(JSON.stringify({{ normal: runScenario(false), reduced: runScenario(true) }}));
"""
        out = _run_node(script)
        n = out["normal"]
        r = out["reduced"]

        # Normal mode emits comet dot + trail + animateMotion + ping + arc
        self.assertIn("org-arc-live", n["liveAfterMount"])
        self.assertIn("org-comet-trail", n["liveAfterMount"])
        self.assertIn("org-target-ping", n["liveAfterMount"])
        self.assertIn("<animateMotion", n["liveAfterMount"])
        self.assertIn("org-comet-dot", n["liveAfterMount"])
        self.assertEqual(n["beginAfterMount"], 1)

        # XSS escaping in mention bar
        self.assertNotIn("<script>", n["barAfterMount"])
        self.assertNotIn("<img", n["barAfterMount"])
        self.assertIn("&lt;script&gt;", n["barAfterMount"])
        self.assertIn("&lt;img", n["barAfterMount"])
        self.assertIn('data-jump-seq="1"', n["barAfterMount"])

        # Poll redraw survival: ZERO teardown of orgHost, ZERO rewrite of gLive, ZERO restart of animateMotion
        self.assertEqual(n["orgSetsAfterPoll"], n["orgSetsAfterMount"])
        self.assertEqual(n["gLiveSetsAfterPoll"], n["gLiveSetsAfterMount"])
        self.assertEqual(n["beginAfterPoll"], n["beginAfterMount"])

        # New mention post triggers fresh animation
        self.assertGreater(n["gLiveSetsAfterNew"], n["gLiveSetsAfterPoll"])
        self.assertGreater(n["beginAfterNew"], n["beginAfterPoll"])

        # Persistent toggles render on expert_system L0
        self.assertIn("org-dep-edge", n["depsHtml"])
        self.assertIn("org-rel-edge", n["relsHtml"])
        self.assertIn("org-hist-arc", n["histHtml"])

        # Reduced-motion mode: static arc + endpoint dot, ZERO animateMotion/trail/ping
        self.assertIn("org-arc-live", r["liveAfterMount"])
        self.assertIn("org-comet-dot", r["liveAfterMount"])
        self.assertIn('cx="400.0"', r["liveAfterMount"])
        self.assertNotIn("<animateMotion", r["liveAfterMount"])
        self.assertNotIn("org-comet-trail", r["liveAfterMount"])
        self.assertNotIn("org-target-ping", r["liveAfterMount"])
        self.assertEqual(r["beginAfterMount"], 0)


if __name__ == "__main__":
    unittest.main()
