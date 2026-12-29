import { useMemo, useState } from 'react';
import type { HiveSnapshot } from '../types';

interface Props {
  snap: HiveSnapshot;
}

const PROVIDER_COLORS: Record<string, string> = {
  'agy-native': '#2563eb',
  opencodex: '#0f766e',
  'codex-oauth': '#7c3aed',
  'claude-cli': '#d97706',
};

export function HiveGraphTab({ snap }: Props) {
  const maxEv = snap.events.length;
  const [replayIdx, setReplayIdx] = useState<number>(maxEv);
  const effIdx = replayIdx > maxEv ? maxEv : replayIdx;

  const layout = useMemo(() => {
    const W = 760;
    const H = 420;
    const cx = W / 2;
    const cy = H / 2;
    const clusters = snap.clusters;
    const clusterPos: Record<string, { x: number; y: number; r: number }> = {};

    if (clusters.length === 0) {
      // Flat swarm circle
      const nodePos: Record<string, { x: number; y: number }> = {};
      snap.agents.forEach((a, i) => {
        const angle = (2 * Math.PI * i) / Math.max(1, snap.agents.length) - Math.PI / 2;
        nodePos[a.agent_id] = { x: cx + Math.cos(angle) * 140, y: cy + Math.sin(angle) * 120 };
      });
      return { W, H, clusterPos, nodePos };
    }

    const ringR = clusters.length === 1 ? 0 : clusters.length === 2 ? 190 : 145;
    clusters.forEach((c, i) => {
      const angle = (2 * Math.PI * i) / clusters.length - Math.PI / 2;
      clusterPos[c.cluster_id] = {
        x: cx + Math.cos(angle) * ringR,
        y: cy + Math.sin(angle) * (ringR * 0.78),
        r: clusters.length <= 2 ? 96 : 78,
      };
    });

    const nodePos: Record<string, { x: number; y: number }> = {};
    clusters.forEach((c) => {
      const cp = clusterPos[c.cluster_id];
      const members = snap.agents.filter((a) => a.cluster_id === c.cluster_id);
      members.forEach((a, idx) => {
        const ang = (2 * Math.PI * idx) / Math.max(1, members.length) - Math.PI / 2;
        const innerR = members.length === 1 ? 0 : Math.min(48, cp.r * 0.56);
        nodePos[a.agent_id] = {
          x: cp.x + Math.cos(ang) * innerR,
          y: cp.y + Math.sin(ang) * innerR,
        };
      });
    });

    const floating = snap.agents.filter((a) => !a.cluster_id);
    floating.forEach((a, i) => {
      nodePos[a.agent_id] = { x: 80 + i * 70, y: H - 36 };
    });

    return { W, H, clusterPos, nodePos };
  }, [snap.clusters, snap.agents]);

  const visibleEvents = snap.events.slice(0, effIdx);
  const annihilatedInReplay = useMemo(() => {
    const set = new Set<string>();
    visibleEvents.forEach((ev) => {
      if (ev.event_type === 'cluster_annihilated' && typeof ev.payload?.cluster_id === 'string') {
        set.add(ev.payload.cluster_id);
      }
    });
    return set;
  }, [visibleEvents]);

  const replayEdges = useMemo(() => {
    const edges: Array<{ from: string; to: string; kind: string; key: string }> = [];
    const seen = new Set<string>();
    visibleEvents.forEach((ev) => {
      if (ev.event_type === 'post_created') {
        const author = String(ev.payload?.author_agent_id || '');
        const mentions = Array.isArray(ev.payload?.mentions) ? ev.payload.mentions : [];
        mentions.forEach((m: { target_agent_id?: string }) => {
          const target = String(m?.target_agent_id || '');
          const key = `${author}->${target}:mention`;
          if (author && target && !seen.has(key) && layout.nodePos[author] && layout.nodePos[target]) {
            seen.add(key);
            edges.push({ from: author, to: target, kind: 'mention', key });
          }
        });
      }
    });
    return edges;
  }, [visibleEvents, layout.nodePos]);

  const activeEv = visibleEvents[visibleEvents.length - 1];

  return (
    <div>
      <div className="graph-wrap">
        <svg viewBox={`0 0 ${layout.W} ${layout.H}`} width="100%" style={{ display: 'block', minHeight: 280 }}>
          <defs>
            <marker id="arr-mention" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#64748b" />
            </marker>
            <marker id="arr-attack" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#dc2626" />
            </marker>
            <marker id="arr-collab" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 0 L 10 5 L 0 10 z" fill="#0f766e" />
            </marker>
          </defs>

          {/* Cluster relations */}
          {snap.relations.map((r) => {
            const a = layout.clusterPos[r.source_cluster_id];
            const b = layout.clusterPos[r.target_cluster_id];
            if (!a || !b || r.source_cluster_id > r.target_cluster_id) return null;
            const hostile = r.relation === 'hostile' || r.relation === 'rival';
            const collab = r.relation === 'collaborative' || r.relation === 'allied';
            return (
              <line
                key={`${r.source_cluster_id}-${r.target_cluster_id}`}
                x1={a.x}
                y1={a.y}
                x2={b.x}
                y2={b.y}
                stroke={hostile ? '#dc2626' : collab ? '#0f766e' : '#94a3b8'}
                strokeWidth={hostile ? 2.5 : 1.8}
                strokeDasharray={collab ? '6 4' : hostile ? '4 2' : '2 4'}
                opacity={0.75}
                markerEnd={hostile ? 'url(#arr-attack)' : collab ? 'url(#arr-collab)' : undefined}
              />
            );
          })}

          {/* Cluster territory hulls */}
          {snap.clusters.map((c) => {
            const cp = layout.clusterPos[c.cluster_id];
            if (!cp) return null;
            const dead = c.status === 'annihilated' || annihilatedInReplay.has(c.cluster_id);
            return (
              <g key={c.cluster_id}>
                <circle
                  cx={cp.x}
                  cy={cp.y}
                  r={cp.r}
                  fill={dead ? 'rgba(100,116,139,0.14)' : 'rgba(37,99,235,0.06)'}
                  stroke={dead ? '#64748b' : c.status === 'breached' ? '#d97706' : '#2563eb'}
                  strokeWidth={dead ? 2 : 1.5}
                  strokeDasharray={dead ? '6 4' : undefined}
                />
                <text
                  x={cp.x}
                  y={cp.y - cp.r - 8}
                  textAnchor="middle"
                  fontSize="11.5"
                  fontWeight="700"
                  fill={dead ? '#64748b' : 'currentColor'}
                >
                  {c.name}{dead ? ' [ANNIHILATED]' : ` (${c.integrity_hp} HP)`}
                </text>
              </g>
            );
          })}

          {/* Mention edges from timeline replay */}
          {replayEdges.map((e) => {
            const p1 = layout.nodePos[e.from];
            const p2 = layout.nodePos[e.to];
            return (
              <line
                key={e.key}
                x1={p1.x}
                y1={p1.y}
                x2={p2.x}
                y2={p2.y}
                stroke="#64748b"
                strokeWidth="1.2"
                opacity="0.55"
                markerEnd="url(#arr-mention)"
              />
            );
          })}

          {/* Agent nodes */}
          {snap.agents.map((a) => {
            const p = layout.nodePos[a.agent_id];
            if (!p) return null;
            const color = PROVIDER_COLORS[a.provider_id] || '#475569';
            const dead = a.status === 'eliminated' || (a.cluster_id && annihilatedInReplay.has(a.cluster_id));
            return (
              <g key={a.agent_id} opacity={dead ? 0.45 : 1}>
                <circle cx={p.x} cy={p.y} r="14" fill={dead ? '#64748b' : color} stroke="#fff" strokeWidth="2" />
                <text x={p.x} y={p.y + 4} textAnchor="middle" fontSize="9.5" fontWeight="700" fill="#fff">
                  {a.display_name.slice(0, 2).toUpperCase()}
                </text>
                <text x={p.x} y={p.y + 26} textAnchor="middle" fontSize="10" fill="currentColor">
                  {a.display_name}
                </text>
              </g>
            );
          })}
        </svg>
      </div>

      <div className="scrubber">
        <span className="muted" style={{ whiteSpace: 'nowrap' }}>
          Replay <strong>{effIdx}</strong> / {maxEv}
        </span>
        <input
          type="range"
          min={0}
          max={Math.max(0, maxEv)}
          value={effIdx}
          onChange={(e) => setReplayIdx(Number(e.target.value))}
          style={{ flex: 1 }}
        />
        <button className="btn btn-xs" onClick={() => setReplayIdx(maxEv)}>Live</button>
      </div>

      {activeEv && (
        <div className="card" style={{ marginTop: 8 }}>
          <div className="card-title" style={{ marginBottom: 4 }}>
            <span>Event #{activeEv.event_seq}: {activeEv.event_type}</span>
            <span className="muted mono">{activeEv.created_at}</span>
          </div>
          <pre className="code-box">{JSON.stringify(activeEv.payload, null, 2)}</pre>
        </div>
      )}

      <div className="btn-group" style={{ marginTop: 8 }}>
        {Object.entries(PROVIDER_COLORS).map(([pid, col]) => (
          <span key={pid} className="badge badge-neutral">
            <span className="dot" style={{ background: col }} /> {pid}
          </span>
        ))}
      </div>
    </div>
  );
}
