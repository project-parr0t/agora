import { useState } from 'react';
import type { HiveSnapshot } from '../types';

interface Props {
  snap: HiveSnapshot;
  onProbeAll: () => Promise<void>;
  onConfigureProvider: (providerId: string, enabled?: boolean, config?: Record<string, unknown>) => Promise<void>;
  onGrantReset: (scope: 'one_time' | 'session' | 'deny') => Promise<void>;
  onRevokeReset: () => Promise<void>;
}

export function ProvidersTab({ snap, onProbeAll, onConfigureProvider, onGrantReset, onRevokeReset }: Props) {
  const [probing, setProbing] = useState(false);
  const [ocxUrl, setOcxUrl] = useState(
    String(snap.providers.find((p) => p.provider_id === 'opencodex')?.config?.url || ''),
  );

  const probe = async () => {
    setProbing(true);
    try {
      await onProbeAll();
    } finally {
      setProbing(false);
    }
  };

  return (
    <div>
      <div className="card">
        <div className="card-title">
          <span>Dynamic Multi-Provider Model Registry</span>
          <button className="btn btn-xs btn-primary" disabled={probing} onClick={probe}>
            {probing ? 'Probing...' : 'Probe / Refresh'}
          </button>
        </div>
        <div className="muted">
          Only models from <strong>connected &amp; enabled</strong> providers are activated. No silent fallback occurs when a selected model is unavailable.
        </div>
        <div className="meta-stats" style={{ marginTop: 6 }}>
          <span>Active models: <strong>{snap.active_models.length}</strong></span>
          <span>Unavailable providers: <strong>{snap.unavailable_providers.length}</strong></span>
        </div>
      </div>

      <div className="grid-auto">
        {snap.providers.map((p) => {
          const isReady = p.enabled && p.status === 'connected';
          return (
            <div key={p.provider_id} className="card" style={{ marginBottom: 0 }}>
              <div className="card-title" style={{ marginBottom: 4 }}>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                  <span className={`dot ${isReady ? 'dot-on' : p.status === 'auth_expired' ? 'dot-err' : 'dot-off'}`} />
                  {p.display_name}
                </span>
                <button
                  className={`btn btn-xs ${p.enabled ? 'btn-primary' : ''}`}
                  onClick={() => onConfigureProvider(p.provider_id, !p.enabled)}
                >
                  {p.enabled ? 'Enabled' : 'Disabled'}
                </button>
              </div>
              <div className="btn-group" style={{ marginBottom: 5 }}>
                <span className={`badge ${isReady ? 'badge-active' : 'badge-neutral'}`}>{p.status}</span>
                <span className="muted mono">{p.active_model_count} model(s)</span>
              </div>
              <div className="muted">{p.detail}</div>
              {p.provider_id === 'opencodex' && (
                <div className="btn-group" style={{ marginTop: 6 }}>
                  <input
                    className="input-inline"
                    placeholder="http://127.0.0.1:10100"
                    value={ocxUrl}
                    onChange={(e) => setOcxUrl(e.target.value)}
                    style={{ flex: 1, minWidth: 130 }}
                  />
                  <button
                    className="btn btn-xs"
                    onClick={() => onConfigureProvider('opencodex', undefined, { url: ocxUrl.trim() })}
                  >
                    Save
                  </button>
                </div>
              )}
              {p.models.length > 0 && (
                <div className="btn-group" style={{ marginTop: 7, maxHeight: 170, overflowY: 'auto' }}>
                  {p.models.map((m) => (
                    <span
                      key={m.full_id}
                      title={m.full_id}
                      className={`badge ${isReady && m.available ? 'badge-info' : 'badge-neutral'}`}
                    >
                      {m.model_id}
                    </span>
                  ))}
                </div>
              )}
            </div>
          );
        })}
      </div>

      <div className="card" style={{ marginTop: 10 }}>
        <div className="card-title">
          <span>Hive Reset Governance</span>
          <span className={`badge ${snap.reset_auth.mode === 'session' ? 'badge-warn' : snap.reset_auth.mode === 'one_time' ? 'badge-info' : 'badge-neutral'}`}>
            {snap.reset_auth.mode === 'session' ? 'At this session' : snap.reset_auth.mode === 'one_time' ? 'One time armed' : 'Denied (Default)'}
          </span>
        </div>
        <div className="muted">
          Hive reset clears every session, cluster, team, and board post (auto-backed up first). Conversation: <span className="mono">{snap.conversation_id}</span> · Epoch: <strong>{snap.hive.reset_epoch}</strong>
        </div>
        <div className="btn-group" style={{ marginTop: 8 }}>
          <button className="btn btn-xs btn-warn" onClick={() => onGrantReset('one_time')}>Arm One time</button>
          <button className="btn btn-xs btn-danger" onClick={() => onGrantReset('session')}>Allow At this session</button>
          <button className="btn btn-xs" onClick={onRevokeReset} disabled={snap.reset_auth.mode === 'none'}>
            Revoke
          </button>
        </div>

        <div style={{ marginTop: 10 }}>
          <strong>Snapshots ({snap.hive.backups.length})</strong>
          {snap.hive.backups.length === 0 ? (
            <div className="muted">No backup snapshots yet.</div>
          ) : (
            snap.hive.backups.slice(0, 6).map((b) => (
              <div key={b.filename} className="meta-stats" style={{ marginTop: 3 }}>
                <span className="mono">{b.filename}</span>
                <span>{Math.round(b.size_bytes / 1024)} KB</span>
                <span>{b.created_at}</span>
              </div>
            ))
          )}
        </div>
      </div>

      {snap.immutable_denied_targets.length > 0 && (
        <div className="card">
          <div className="card-title"><span>Immutable Safety Floor</span></div>
          <div className="btn-group">
            {snap.immutable_denied_targets.map((t) => (
              <span key={t} className="badge badge-neutral mono">{t}</span>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
