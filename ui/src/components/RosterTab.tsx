import { useState } from 'react';
import type { AgoraAgent, HiveSnapshot } from '../types';

interface Props {
  snap: HiveSnapshot;
  onManageEntity: (action: string, payload: Record<string, unknown>) => Promise<void>;
}

const BUILTIN_PERMS = [
  'workspace_read',
  'workspace_write',
  'shell_exec',
  'network_access',
  'board_post',
  'board_mention_team',
  'board_mention_cluster',
  'board_mention_all',
  'cluster_attack',
  'spawn_subworker',
];

export function RosterTab({ snap, onManageEntity }: Props) {
  const [viewMode, setViewMode] = useState<'tree' | 'flat'>('tree');
  const [selectedAgentId, setSelectedAgentId] = useState<string>('');
  const [customKey, setCustomKey] = useState('');
  const [customVal, setCustomVal] = useState('true');
  const [newClusterName, setNewClusterName] = useState('');
  const [newTeamName, setNewTeamName] = useState('');
  const [newTeamCluster, setNewTeamCluster] = useState('');

  const selectedAgent: AgoraAgent | undefined = snap.agents.find((a) => a.agent_id === selectedAgentId);

  const togglePerm = async (agent: AgoraAgent, key: string, current: boolean) => {
    await onManageEntity('manage_permissions', {
      session_id: snap.active_session_id,
      target_kind: 'agent',
      target_id: agent.agent_id,
      action: current ? 'revoke' : 'grant',
      permissions: { [key]: !current },
      actor: 'user_ui',
      reason: 'Toggled from Agora Roster UI',
    });
  };

  const addCustomPerm = async (agent: AgoraAgent) => {
    if (!customKey.trim()) return;
    const parsedVal = customVal === 'true' ? true : customVal === 'false' ? false : customVal;
    await onManageEntity('manage_permissions', {
      session_id: snap.active_session_id,
      target_kind: 'agent',
      target_id: agent.agent_id,
      action: 'create_custom',
      permissions: { [customKey.trim()]: parsedVal },
      actor: 'user_ui',
      reason: 'Custom permission created in UI',
    });
    setCustomKey('');
  };

  const deleteCustomPerm = async (agent: AgoraAgent, key: string) => {
    await onManageEntity('manage_permissions', {
      session_id: snap.active_session_id,
      target_kind: 'agent',
      target_id: agent.agent_id,
      action: 'delete_custom',
      permissions: { [key]: true },
      actor: 'user_ui',
      reason: 'Custom permission removed in UI',
    });
  };

  const renderAgentRow = (a: AgoraAgent) => (
    <div
      key={a.agent_id}
      className={`agent-row ${selectedAgentId === a.agent_id ? 'selected' : ''}`}
      onClick={() => setSelectedAgentId(a.agent_id)}
    >
      <div className="btn-group">
        <strong>{a.display_name}</strong>
        <span className="badge badge-neutral">{a.role}</span>
        <span className="badge badge-info">{a.provider_id}:{a.model_id}</span>
        {a.unread_mentions > 0 && <span className="badge badge-warn">{a.unread_mentions} unread</span>}
      </div>
      <div className="btn-group">
        <span className="muted">{a.tokens_used.toLocaleString()} tok</span>
        <span className={`badge ${a.status === 'eliminated' || a.status === 'killed' ? 'badge-closed' : a.status === 'working' ? 'badge-active' : 'badge-neutral'}`}>
          {a.status}
        </span>
      </div>
    </div>
  );

  const orphanTeams = snap.teams.filter((t) => !t.cluster_id);
  const flatAgents = snap.agents.filter((a) => !a.cluster_id && !a.team_id);

  return (
    <div>
      <div className="card">
        <div className="card-title" style={{ marginBottom: 6 }}>
          <span>Hive Roster ({snap.agents.length} agents)</span>
          <div className="btn-group">
            <button className={`chip ${viewMode === 'tree' ? 'active' : ''}`} onClick={() => setViewMode('tree')}>
              Cluster → Team Tree
            </button>
            <button className={`chip ${viewMode === 'flat' ? 'active' : ''}`} onClick={() => setViewMode('flat')}>
              Flat Swarm View
            </button>
          </div>
        </div>
        {snap.session && (
          <div className="btn-group">
            <input
              className="input-inline"
              placeholder="New cluster name..."
              value={newClusterName}
              onChange={(e) => setNewClusterName(e.target.value)}
            />
            <button
              className="btn btn-xs btn-primary"
              disabled={!newClusterName.trim()}
              onClick={async () => {
                await onManageEntity('create_cluster', {
                  session_id: snap.active_session_id,
                  name: newClusterName.trim(),
                  posture_mode: snap.session?.allow_adversarial ? 'adversarial' : 'collaborative',
                });
                setNewClusterName('');
              }}
            >
              + Cluster
            </button>
            <input
              className="input-inline"
              placeholder="New team name..."
              value={newTeamName}
              onChange={(e) => setNewTeamName(e.target.value)}
            />
            <select className="input-inline" value={newTeamCluster} onChange={(e) => setNewTeamCluster(e.target.value)}>
              <option value="">(no cluster)</option>
              {snap.clusters.map((c) => (
                <option key={c.cluster_id} value={c.cluster_id}>{c.name}</option>
              ))}
            </select>
            <button
              className="btn btn-xs"
              disabled={!newTeamName.trim()}
              onClick={async () => {
                await onManageEntity('create_team', {
                  session_id: snap.active_session_id,
                  name: newTeamName.trim(),
                  cluster_id: newTeamCluster || null,
                });
                setNewTeamName('');
              }}
            >
              + Team
            </button>
          </div>
        )}
      </div>

      {viewMode === 'flat' ? (
        <div className="tree-cluster">
          {snap.agents.length === 0 ? (
            <div className="empty-state">No agents registered in this session.</div>
          ) : (
            snap.agents.map(renderAgentRow)
          )}
        </div>
      ) : (
        <>
          {snap.clusters.map((c) => {
            const cTeams = snap.teams.filter((t) => t.cluster_id === c.cluster_id);
            const cDirectAgents = snap.agents.filter((a) => a.cluster_id === c.cluster_id && !a.team_id);
            return (
              <div key={c.cluster_id} className={`tree-cluster ${c.status === 'annihilated' ? 'annihilated' : ''}`}>
                <div className="tree-cluster-head">
                  <div className="btn-group">
                    <strong>{c.name}</strong>
                    <span className="mono muted">@cluster:{c.cluster_id}</span>
                    <span className="badge badge-purple">{c.posture_mode}</span>
                    <span className={`badge ${c.status === 'annihilated' ? 'badge-annihilated' : 'badge-active'}`}>{c.status}</span>
                  </div>
                  <span className="muted">HP {c.integrity_hp}/{c.max_integrity_hp} · dispatch={c.dispatch_policy}</span>
                </div>
                {cTeams.map((t) => (
                  <div key={t.team_id} className="tree-team">
                    <div className="tree-team-head">
                      <div className="btn-group">
                        <span>{t.name}</span>
                        <span className="mono muted">@team:{t.team_id}</span>
                        <span className="badge badge-neutral">mention={t.mention_policy}</span>
                        {t.alignment?.cooperation_style && (
                          <span className="badge badge-info">{t.alignment.cooperation_style}</span>
                        )}
                      </div>
                      <span className="muted">{t.status}</span>
                    </div>
                    {snap.agents.filter((a) => a.team_id === t.team_id).map(renderAgentRow)}
                  </div>
                ))}
                {cDirectAgents.map(renderAgentRow)}
              </div>
            );
          })}

          {orphanTeams.map((t) => (
            <div key={t.team_id} className="tree-cluster">
              <div className="tree-cluster-head">
                <div className="btn-group">
                  <strong>{t.name}</strong>
                  <span className="mono muted">@team:{t.team_id}</span>
                  <span className="badge badge-active">standalone team</span>
                </div>
                <span className="muted">mention={t.mention_policy}</span>
              </div>
              {snap.agents.filter((a) => a.team_id === t.team_id).map(renderAgentRow)}
            </div>
          ))}

          {flatAgents.length > 0 && (
            <div className="tree-cluster">
              <div className="tree-cluster-head"><strong>Flat Swarm Agents</strong></div>
              {flatAgents.map(renderAgentRow)}
            </div>
          )}
        </>
      )}

      {selectedAgent && (
        <div className="card">
          <div className="card-title">
            <span>{selectedAgent.display_name} — Permissions & Prompt Layers</span>
            <button className="btn btn-xs" onClick={() => setSelectedAgentId('')}>Close</button>
          </div>
          <div className="muted">
            Model: <span className="mono">{selectedAgent.provider_id}:{selectedAgent.model_id}</span> · Topology: <strong>{selectedAgent.topology_kind}</strong> · Prompt SHA: <span className="mono">{selectedAgent.prompt_sha256.slice(0, 12)}</span>
          </div>

          <div className="perm-grid">
            {BUILTIN_PERMS.map((key) => {
              const val = Boolean((selectedAgent.effective_permissions as unknown as Record<string, unknown>)[key]);
              return (
                <div key={key} className="perm-toggle">
                  <span className="mono" title={key}>{key}</span>
                  <button
                    className={`btn btn-xs ${val ? 'btn-primary' : ''}`}
                    onClick={() => togglePerm(selectedAgent, key, val)}
                  >
                    {val ? 'ON' : 'OFF'}
                  </button>
                </div>
              );
            })}
          </div>

          <div style={{ marginTop: 10 }}>
            <strong>Custom Permissions</strong>
            <div className="btn-group" style={{ marginTop: 5 }}>
              {Object.entries(selectedAgent.effective_permissions.custom || {}).map(([k, v]) => (
                <span key={k} className="badge badge-info">
                  {k}={String(v)}{' '}
                  <button
                    className="btn btn-xs"
                    style={{ padding: '0 4px', marginLeft: 3 }}
                    onClick={() => deleteCustomPerm(selectedAgent, k)}
                  >
                    ×
                  </button>
                </span>
              ))}
              {Object.keys(selectedAgent.effective_permissions.custom || {}).length === 0 && (
                <span className="muted">None</span>
              )}
            </div>
            <div className="btn-group" style={{ marginTop: 6 }}>
              <input
                className="input-inline"
                placeholder="custom_key"
                value={customKey}
                onChange={(e) => setCustomKey(e.target.value)}
              />
              <input
                className="input-inline"
                placeholder="true / value"
                value={customVal}
                onChange={(e) => setCustomVal(e.target.value)}
                style={{ width: 90 }}
              />
              <button className="btn btn-xs btn-primary" onClick={() => addCustomPerm(selectedAgent)}>
                + Custom
              </button>
            </div>
          </div>

          <div style={{ marginTop: 10 }}>
            <strong>Compiled Prompt Layers (L0 Swarm → L1 Team/Cluster → L2 Role → L3 Brief)</strong>
            {Object.entries(selectedAgent.prompt_layers || {}).map(([layer, text]) => (
              <details key={layer} style={{ marginTop: 4 }}>
                <summary className="mono" style={{ cursor: 'pointer', fontWeight: 600 }}>{layer}</summary>
                <pre className="code-box">{text}</pre>
              </details>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
