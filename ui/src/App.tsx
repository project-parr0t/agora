import { useCallback, useEffect, useRef, useState } from 'react';
import { App, applyDocumentTheme, applyHostStyleVariables } from '@modelcontextprotocol/ext-apps';
import type { HiveSnapshot } from './types';
import { OverviewTab } from './components/OverviewTab';
import { BoardTab } from './components/BoardTab';
import { RosterTab } from './components/RosterTab';
import { HiveGraphTab } from './components/HiveGraphTab';
import { ProvidersTab } from './components/ProvidersTab';

type TabKey = 'overview' | 'board' | 'roster' | 'graph' | 'providers';

export function AppRoot() {
  const [snap, setSnap] = useState<HiveSnapshot | null>(null);
  const [tab, setTab] = useState<TabKey>('overview');
  const [selectedSessionId, setSelectedSessionId] = useState<string>('');
  const [toast, setToast] = useState<string>('');
  const [connError, setConnError] = useState<string>('');
  const appRef = useRef<App | null>(null);
  const pollRef = useRef<number | null>(null);
  const activeSessionRef = useRef<string>('');
  const mainBodyRef = useRef<HTMLElement | null>(null);

  activeSessionRef.current = selectedSessionId;

  useEffect(() => {
    if (mainBodyRef.current) {
      mainBodyRef.current.scrollTop = 0;
    }
  }, [tab]);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast((cur) => (cur === msg ? '' : cur)), 2800);
  }, []);

  const callAppTool = useCallback(async (name: string, args: Record<string, unknown>) => {
    const app = appRef.current;
    if (!app) return null;
    const res = await app.callServerTool({ name, arguments: args });
    if (res?.isError) {
      const msg = (res.content?.[0] as { text?: string } | undefined)?.text || `Tool error: ${name}`;
      showToast(msg);
    }
    return res;
  }, [showToast]);

  const refreshSnap = useCallback(async (sessionOverride?: string, refreshProviders = false) => {
    const sid = sessionOverride !== undefined ? sessionOverride : activeSessionRef.current;
    const res = await callAppTool('agora_app_sync', {
      session_id: sid || undefined,
      refresh_providers: refreshProviders,
    });
    const sc = res?.structuredContent as HiveSnapshot | undefined;
    if (sc && sc.hive) {
      setSnap(sc);
      if (!sid && sc.active_session_id) {
        setSelectedSessionId(sc.active_session_id);
      }
    }
  }, [callAppTool]);

  useEffect(() => {
    const app = new App({ name: 'Agora', version: '0.1.0' }, {});
    appRef.current = app;

    app.ontoolresult = (result) => {
      const sc = result?.structuredContent as HiveSnapshot | undefined;
      if (sc && sc.hive) {
        setSnap(sc);
        if (sc.active_session_id) setSelectedSessionId(sc.active_session_id);
      }
    };

    app.onhostcontextchanged = (ctx) => {
      if (ctx.theme) applyDocumentTheme(ctx.theme);
      if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
    };

    let cancelled = false;
    (async () => {
      try {
        await app.connect();
        if (cancelled) return;
        const ctx = app.getHostContext();
        if (ctx?.theme) applyDocumentTheme(ctx.theme);
        if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
        await refreshSnap();
        pollRef.current = window.setInterval(() => {
          void refreshSnap();
        }, 2500);
      } catch (err) {
        if (!cancelled) {
          setConnError(err instanceof Error ? err.message : String(err));
        }
      }
    })();

    return () => {
      cancelled = true;
      if (pollRef.current !== null) window.clearInterval(pollRef.current);
    };
  }, [refreshSnap]);

  const notifyCoordinator = useCallback(async (text: string) => {
    const app = appRef.current;
    if (!app) return;
    const caps = app.getHostCapabilities();
    if (!caps?.message) return;
    try {
      await app.sendMessage({ role: 'user', content: [{ type: 'text', text }] });
    } catch {
      // Ignore if host surface does not allow sending messages (e.g. global view).
    }
  }, []);

  const handleResolveReset = async (requestId: string, scope: 'one_time' | 'session' | 'deny') => {
    await callAppTool('agora_app_resolve_reset', {
      request_id: requestId || undefined,
      conversation_id: snap?.conversation_id,
      scope,
    });
    const label = scope === 'one_time' ? 'One time' : scope === 'session' ? 'At this session' : 'Denied';
    showToast(`Hive Reset grant: ${label}`);
    await refreshSnap();
    if (scope !== 'deny') {
      await notifyCoordinator(`[Agora] User updated Hive Reset grant: ${label}${requestId ? ` (${requestId})` : ''}.`);
    }
  };

  const handleRevokeReset = async () => {
    await callAppTool('agora_app_revoke_reset_grant', { conversation_id: snap?.conversation_id });
    showToast('Revoked Hive Reset grants.');
    await refreshSnap();
  };

  const handleSessionControl = async (action: 'pause' | 'resume' | 'clear' | 'close') => {
    if (!snap?.active_session_id) return;
    await callAppTool('agora_app_control_session', {
      action,
      session_id: snap.active_session_id,
      payload: action === 'clear' ? { scope: 'board_only' } : {},
    });
    showToast(`Session ${action} complete.`);
    await refreshSnap();
  };

  const handlePostUser = async (channel: string, body: string) => {
    if (!snap?.active_session_id) return;
    await callAppTool('agora_app_post_user', {
      session_id: snap.active_session_id,
      channel,
      body,
    });
    showToast('Message posted.');
    await refreshSnap();
  };

  const handleManageEntity = async (action: string, payload: Record<string, unknown>) => {
    await callAppTool('agora_app_manage_entity', { action, payload });
    await refreshSnap();
  };

  const handleAnnihilateCluster = async (clusterId: string) => {
    if (!snap?.active_session_id) return;
    await callAppTool('agora_app_control_session', {
      action: 'annihilate',
      session_id: snap.active_session_id,
      payload: { cluster_id: clusterId, disposition: 'archive' },
    });
    showToast(`Cluster ${clusterId} annihilated (archived).`);
    await refreshSnap();
  };

  const handleVoteCluster = async (clusterId: string, vote: 'eliminate' | 'spare') => {
    if (!snap?.active_session_id) return;
    await handleManageEntity('vote_eliminate', {
      session_id: snap.active_session_id,
      target_cluster_id: clusterId,
      voter_id: 'user',
      vote,
      reason: 'Voted from Agora UI',
    });
    showToast(`Voted ${vote} on ${clusterId}`);
  };

  const handleProbeAll = async () => {
    await callAppTool('agora_app_configure_provider', { action: 'probe_all' });
    showToast('Probed all model providers.');
    await refreshSnap();
  };

  const handleConfigureProvider = async (
    providerId: string,
    enabled?: boolean,
    config?: Record<string, unknown>,
  ) => {
    await callAppTool('agora_app_configure_provider', {
      action: 'configure',
      provider_id: providerId,
      enabled,
      config,
    });
    showToast(`Updated ${providerId}`);
    await refreshSnap();
  };

  if (connError) {
    return (
      <div className="empty-state">
        <p><strong>Agora UI connection error</strong></p>
        <p className="muted mono">{connError}</p>
      </div>
    );
  }

  if (!snap) {
    return <div className="empty-state">Loading Agora Hive...</div>;
  }

  const session = snap.session;
  const pendingReq = snap.reset_auth.pending_requests[0];
  const resetBadge =
    snap.reset_auth.mode === 'session'
      ? { label: 'Reset: Session Allowed', cls: 'badge-warn' }
      : snap.reset_auth.mode === 'one_time'
        ? { label: 'Reset: One time Armed', cls: 'badge-info' }
        : { label: 'Reset: Locked', cls: 'badge-neutral' };

  return (
    <div className="agora-shell">
      <header className="cmd-strip">
        <div className="cmd-row">
          <div className="brand-group">
            <span className="brand-mark">A</span>
            <strong>Agora</strong>
            <select
              className="session-select"
              value={snap.active_session_id}
              onChange={(e) => {
                setSelectedSessionId(e.target.value);
                void refreshSnap(e.target.value);
              }}
            >
              {snap.sessions.length === 0 ? (
                <option value="">No sessions</option>
              ) : (
                snap.sessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {s.title}
                  </option>
                ))
              )}
            </select>
            {session && (
              <span className={`badge ${session.status === 'active' ? 'badge-active' : session.status === 'paused' ? 'badge-paused' : 'badge-closed'}`}>
                {session.status}
              </span>
            )}
          </div>
          <div className="btn-group">
            <span className={`badge ${resetBadge.cls}`}>{resetBadge.label}</span>
            {snap.reset_auth.mode !== 'none' && (
              <button className="btn btn-xs" onClick={handleRevokeReset}>Revoke</button>
            )}
            {session && session.status === 'active' && (
              <button className="btn btn-xs" onClick={() => handleSessionControl('pause')}>Pause</button>
            )}
            {session && session.status === 'paused' && (
              <button className="btn btn-xs btn-primary" onClick={() => handleSessionControl('resume')}>Resume</button>
            )}
            {session && session.status !== 'closed' && (
              <>
                <button className="btn btn-xs" onClick={() => handleSessionControl('clear')}>Clear</button>
                <button className="btn btn-xs btn-danger" onClick={() => handleSessionControl('close')}>Close</button>
              </>
            )}
          </div>
        </div>

        <div className="cmd-row">
          <div className="provider-dots">
            {snap.providers.map((p) => {
              const ready = p.enabled && p.status === 'connected';
              return (
                <span key={p.provider_id} className="provider-dot" title={p.detail}>
                  <span className={`dot ${ready ? 'dot-on' : p.status === 'auth_expired' ? 'dot-err' : 'dot-off'}`} />
                  <span>{p.display_name}</span>
                  {ready && <span className="muted">({p.active_model_count})</span>}
                </span>
              );
            })}
          </div>
          <div className="meta-stats">
            <span>Epoch <strong>{snap.hive.reset_epoch}</strong></span>
            <span>Models <strong>{snap.active_models.length}</strong></span>
          </div>
        </div>
      </header>

      {pendingReq && (
        <div className="reset-banner">
          <div className="reset-banner-text">
            <strong>Hive Reset Approval Requested ({pendingReq.request_id})</strong>
            <span className="muted">
              Mode: {pendingReq.mode} · Reason: {pendingReq.reason || 'Coordinator requested Hive reset'}
            </span>
          </div>
          <div className="btn-group">
            <button className="btn btn-xs btn-warn" onClick={() => handleResolveReset(pendingReq.request_id, 'one_time')}>
              Allow Once (One time)
            </button>
            <button className="btn btn-xs btn-danger" onClick={() => handleResolveReset(pendingReq.request_id, 'session')}>
              Allow At this session
            </button>
            <button className="btn btn-xs" onClick={() => handleResolveReset(pendingReq.request_id, 'deny')}>
              Deny
            </button>
          </div>
        </div>
      )}

      <nav className="tab-bar">
        <button className={`tab-btn ${tab === 'overview' ? 'active' : ''}`} onClick={() => setTab('overview')}>
          Overview
        </button>
        <button className={`tab-btn ${tab === 'board' ? 'active' : ''}`} onClick={() => setTab('board')}>
          Board ({snap.posts.length})
        </button>
        <button className={`tab-btn ${tab === 'roster' ? 'active' : ''}`} onClick={() => setTab('roster')}>
          Roster ({snap.agents.length})
        </button>
        <button className={`tab-btn ${tab === 'graph' ? 'active' : ''}`} onClick={() => setTab('graph')}>
          Hive Graph
        </button>
        <button className={`tab-btn ${tab === 'providers' ? 'active' : ''}`} onClick={() => setTab('providers')}>
          Providers
        </button>
      </nav>

      {tab === 'board' ? (
        <BoardTab snap={snap} onPost={handlePostUser} />
      ) : (
        <main className="tab-body" ref={mainBodyRef}>
          {tab === 'overview' && (
            <OverviewTab
              snap={snap}
              onAnnihilateCluster={handleAnnihilateCluster}
              onVoteCluster={handleVoteCluster}
              onOpenTab={(t) => setTab(t as TabKey)}
            />
          )}
          {tab === 'roster' && <RosterTab snap={snap} onManageEntity={handleManageEntity} />}
          {tab === 'graph' && <HiveGraphTab snap={snap} />}
          {tab === 'providers' && (
            <ProvidersTab
              snap={snap}
              onProbeAll={handleProbeAll}
              onConfigureProvider={handleConfigureProvider}
              onGrantReset={(scope) => handleResolveReset('', scope)}
              onRevokeReset={handleRevokeReset}
            />
          )}
        </main>
      )}

      {toast && <div className="toast">{toast}</div>}
    </div>
  );
}
