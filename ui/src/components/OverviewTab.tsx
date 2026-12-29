import type { HiveSnapshot } from '../types';

interface Props {
  snap: HiveSnapshot;
  onAnnihilateCluster: (clusterId: string) => void;
  onVoteCluster: (clusterId: string, vote: 'eliminate' | 'spare') => void;
  onOpenTab: (tab: string) => void;
}

export function OverviewTab({ snap, onAnnihilateCluster, onVoteCluster, onOpenTab }: Props) {
  const { session, clusters, relations, agents, attacks, wakeup_plan } = snap;
  if (!session) {
    return (
      <div className="empty-state">
        <p><strong>No active Agora session yet.</strong></p>
        <p className="muted">Ask the coordinator to run <code>/agora</code> or create a session from the Roster tab.</p>
      </div>
    );
  }

  const aliveClusters = clusters.filter((c) => c.status !== 'annihilated');
  const openAttacks = attacks.filter((a) => a.status === 'open');
  const pendingManual = clusters.filter((c) => Boolean(c.metadata?.pending_annihilation) && c.status !== 'annihilated');
  const alerts = wakeup_plan?.alerts || [];

  return (
    <div>
      {(alerts.length > 0 || snap.unavailable_providers.length > 0 || pendingManual.length > 0) && (
        <div className="attention-strip">
          <strong>Attention:</strong>
          {pendingManual.map((c) => (
            <span key={c.cluster_id} className="badge badge-closed">
              Pending manual annihilation: {c.name}
            </span>
          ))}
          {alerts.map((a, idx) => (
            <span key={idx} className="badge badge-warn">
              {a.kind}: {(a.agents || []).join(', ')} ({a.count_in_window})
            </span>
          ))}
          {snap.unavailable_providers.length > 0 && (
            <button className="btn btn-xs" onClick={() => onOpenTab('providers')}>
              {snap.unavailable_providers.length} provider(s) disconnected
            </button>
          )}
        </div>
      )}

      <div className="card">
        <div className="card-title">
          <span>{session.title}</span>
          <div className="btn-group">
            <span className="badge badge-info">{session.preset}</span>
            {Boolean(session.allow_adversarial) && (
              <span className="badge badge-closed">Adversarial: {session.elimination_mode}</span>
            )}
            <span className="badge badge-neutral">{session.revision}</span>
          </div>
        </div>
        <div className="muted">{session.goal || 'No session goal recorded.'}</div>
        <div className="meta-stats" style={{ marginTop: 8 }}>
          <span>Surviving clusters: <strong>{aliveClusters.length}/{clusters.length}</strong></span>
          <span>Active agents: <strong>{agents.filter((a) => !['eliminated', 'retired', 'killed'].includes(a.status)).length}/{agents.length}</strong></span>
          <span>Open attacks: <strong>{openAttacks.length}</strong></span>
          <span>Unread mentions: <strong>{wakeup_plan?.pending_total || 0}</strong></span>
          <span>Tokens: <strong>{session.tokens_used.toLocaleString()}{session.token_budget ? ` / ${session.token_budget.toLocaleString()}` : ''}</strong></span>
        </div>
      </div>

      {clusters.length > 0 && (
        <div className="card">
          <div className="card-title">
            <span>Cluster Matrix ({clusters.length})</span>
            <span className="muted">{session.allow_adversarial ? 'N-Way Arena' : 'Collaborative / Isolated'}</span>
          </div>
          <div className="grid-auto">
            {clusters.map((c) => {
              const hpPct = c.max_integrity_hp > 0 ? Math.max(0, Math.min(100, (c.integrity_hp / c.max_integrity_hp) * 100)) : 0;
              const hpColor = c.status === 'annihilated' ? '#64748b' : hpPct > 60 ? '#0f766e' : hpPct > 30 ? '#d97706' : '#dc2626';
              const cAgents = agents.filter((a) => a.cluster_id === c.cluster_id);
              const outRels = relations.filter((r) => r.source_cluster_id === c.cluster_id);
              return (
                <div key={c.cluster_id} className="card" style={{ marginBottom: 0, opacity: c.status === 'annihilated' ? 0.72 : 1 }}>
                  <div className="card-title" style={{ marginBottom: 4 }}>
                    <span>{c.name}</span>
                    <span className={`badge ${c.status === 'annihilated' ? 'badge-annihilated' : c.status === 'breached' ? 'badge-warn' : 'badge-active'}`}>
                      {c.status}
                    </span>
                  </div>
                  <div className="muted">{c.mission || c.posture_mode}</div>
                  <div className="meta-stats" style={{ marginTop: 6 }}>
                    <span className="mono">@cluster:{c.cluster_id}</span>
                    <span>{cAgents.length} agent(s)</span>
                    <span>posture={c.posture_mode}</span>
                  </div>
                  {Boolean(session.allow_adversarial) && (
                    <>
                      <div className="meta-stats" style={{ marginTop: 6, justifyContent: 'space-between' }}>
                        <span>Integrity HP</span>
                        <strong>{c.integrity_hp} / {c.max_integrity_hp}</strong>
                      </div>
                      <div className="hp-track">
                        <div className="hp-fill" style={{ width: `${hpPct}%`, background: hpColor }} />
                      </div>
                    </>
                  )}
                  {outRels.length > 0 && (
                    <div className="btn-group" style={{ marginTop: 7 }}>
                      {outRels.map((r) => (
                        <span key={r.target_cluster_id} className={`badge ${r.relation === 'hostile' ? 'badge-closed' : r.relation === 'allied' || r.relation === 'collaborative' ? 'badge-active' : 'badge-neutral'}`}>
                          {r.target_cluster_id}: {r.relation}
                        </span>
                      ))}
                    </div>
                  )}
                  {Boolean(session.allow_adversarial) && c.status !== 'annihilated' && (
                    <div className="btn-group" style={{ marginTop: 8 }}>
                      <button className="btn btn-xs" onClick={() => onVoteCluster(c.cluster_id, 'eliminate')}>Vote Elim</button>
                      <button className="btn btn-xs" onClick={() => onVoteCluster(c.cluster_id, 'spare')}>Vote Spare</button>
                      <button className="btn btn-xs btn-danger" onClick={() => onAnnihilateCluster(c.cluster_id)}>Annihilate</button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {openAttacks.length > 0 && (
        <div className="card">
          <div className="card-title"><span>Open Attacks ({openAttacks.length})</span></div>
          {openAttacks.map((a) => (
            <div key={a.attack_id} style={{ padding: '6px 0', borderTop: '1px solid var(--color-border-primary, #e2e8f0)' }}>
              <div className="btn-group">
                <span className="badge badge-closed">{a.attack_type}</span>
                <span className="mono">{a.attacker_cluster_id} → {a.target_cluster_id}</span>
                <span className="muted">({a.attack_id})</span>
              </div>
              <div style={{ marginTop: 3 }}>{a.evidence}</div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
