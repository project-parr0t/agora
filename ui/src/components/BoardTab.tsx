import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { HiveSnapshot } from '../types';

interface Props {
  snap: HiveSnapshot;
  onPost: (channel: string, body: string) => Promise<void>;
}

function renderRichBody(body: string, onJumpSeq: (seq: number) => void): ReactNode[] {
  const tokenRe = /(@(?:agent|team|cluster|role|faction):[A-Za-z0-9_.:-]+|@(?:allies|opponents|all)\b|#\d+\b)/gi;
  const parts: ReactNode[] = [];
  let last = 0;
  let match: RegExpExecArray | null;
  let idx = 0;
  while ((match = tokenRe.exec(body)) !== null) {
    if (match.index > last) {
      parts.push(body.slice(last, match.index));
    }
    const tok = match[0];
    if (tok.startsWith('#')) {
      const seq = Number(tok.slice(1));
      parts.push(
        <button key={idx++} className="cite-link" onClick={() => onJumpSeq(seq)}>
          {tok}
        </button>,
      );
    } else {
      const lower = tok.toLowerCase();
      let cls = 'm-agent';
      if (lower.startsWith('@team:')) cls = 'm-team';
      else if (lower.startsWith('@cluster:') || lower.startsWith('@faction:')) cls = 'm-cluster';
      else if (lower === '@all' || lower === '@opponents' || lower === '@allies') cls = 'm-all';
      parts.push(
        <span key={idx++} className={`mention-pill ${cls}`}>
          {tok}
        </span>,
      );
    }
    last = match.index + tok.length;
  }
  if (last < body.length) parts.push(body.slice(last));
  return parts;
}

export function BoardTab({ snap, onPost }: Props) {
  const [channelFilter, setChannelFilter] = useState<string>('ALL');
  const [query, setQuery] = useState('');
  const [follow, setFollow] = useState(true);
  const [highlightSeq, setHighlightSeq] = useState<number | null>(null);
  const [composerChannel, setComposerChannel] = useState('#public');
  const [draft, setDraft] = useState('');
  const [posting, setPosting] = useState(false);
  const feedRef = useRef<HTMLDivElement | null>(null);

  const channels = useMemo(() => {
    const set = new Set<string>(['#public', '#arena']);
    snap.clusters.forEach((c) => set.add(`#cluster:${c.cluster_id}`));
    snap.teams.forEach((t) => set.add(`#team:${t.team_id}`));
    snap.posts.forEach((p) => set.add(p.channel));
    return Array.from(set);
  }, [snap.clusters, snap.teams, snap.posts]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return snap.posts.filter((p) => {
      if (channelFilter !== 'ALL' && p.channel !== channelFilter) return false;
      if (q && !`${p.body} ${p.author_display} ${p.channel} #${p.seq}`.toLowerCase().includes(q)) return false;
      return true;
    });
  }, [snap.posts, channelFilter, query]);

  useEffect(() => {
    if (follow && feedRef.current) {
      feedRef.current.scrollTop = feedRef.current.scrollHeight;
    }
  }, [filtered.length, follow]);

  const jumpToSeq = (seq: number) => {
    setChannelFilter('ALL');
    setHighlightSeq(seq);
    setTimeout(() => {
      const el = document.getElementById(`agora-post-${seq}`);
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }, 50);
    setTimeout(() => setHighlightSeq((cur) => (cur === seq ? null : cur)), 2000);
  };

  const quickMentions = useMemo(() => {
    const list: string[] = ['@all'];
    snap.clusters.forEach((c) => list.push(`@cluster:${c.cluster_id}`));
    snap.teams.forEach((t) => list.push(`@team:${t.team_id}`));
    snap.agents.slice(0, 6).forEach((a) => list.push(`@agent:${a.agent_id}`));
    return list;
  }, [snap.clusters, snap.teams, snap.agents]);

  const submit = async () => {
    if (!draft.trim() || !snap.session) return;
    setPosting(true);
    try {
      await onPost(composerChannel, draft.trim());
      setDraft('');
    } finally {
      setPosting(false);
    }
  };

  return (
    <div className="tab-body-board">
      <div className="board-toolbar">
        <button className={`chip ${channelFilter === 'ALL' ? 'active' : ''}`} onClick={() => setChannelFilter('ALL')}>
          All ({snap.posts.length})
        </button>
        {channels.map((ch) => (
          <button
            key={ch}
            className={`chip ${channelFilter === ch ? 'active' : ''}`}
            onClick={() => {
              setChannelFilter(ch);
              setComposerChannel(ch);
            }}
          >
            {ch}
          </button>
        ))}
        <input
          className="input-inline"
          placeholder="Search posts..."
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          style={{ marginLeft: 'auto', minWidth: 120 }}
        />
        <label className="muted" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} />
          Follow
        </label>
      </div>

      <div className="board-feed" ref={feedRef}>
        {filtered.length === 0 ? (
          <div className="empty-state">No posts in this channel yet.</div>
        ) : (
          filtered.map((p) => (
            <div
              key={p.seq}
              id={`agora-post-${p.seq}`}
              className={`post-card type-${p.post_type} ${highlightSeq === p.seq ? 'highlight' : ''}`}
            >
              <div className="post-head">
                <div className="btn-group">
                  <button className="cite-link mono" onClick={() => jumpToSeq(p.seq)}>
                    #{p.seq}
                  </button>
                  <strong>{p.author_display}</strong>
                  <span className="badge badge-neutral">{p.channel}</span>
                  {p.post_type !== 'message' && (
                    <span className={`badge ${p.post_type === 'attack' || p.post_type === 'tombstone' ? 'badge-closed' : p.post_type === 'verdict' ? 'badge-warn' : 'badge-info'}`}>
                      {p.post_type}
                    </span>
                  )}
                </div>
                <span className="muted mono">{p.created_at.slice(11, 19)}</span>
              </div>
              <div className="post-body">{renderRichBody(p.body, jumpToSeq)}</div>
              {p.mentions.length > 0 && (
                <div className="muted" style={{ marginTop: 4, fontSize: 10.5 }}>
                  Routed → {p.mentions.map((m) => m.target_agent_id).join(', ')}
                </div>
              )}
            </div>
          ))
        )}
      </div>

      <div className="composer">
        <div className="btn-group" style={{ justifyContent: 'space-between' }}>
          <div className="btn-group">
            <select
              className="input-inline"
              value={composerChannel}
              onChange={(e) => setComposerChannel(e.target.value)}
            >
              {channels.map((ch) => (
                <option key={ch} value={ch}>{ch}</option>
              ))}
            </select>
            {quickMentions.slice(0, 6).map((tok) => (
              <button
                key={tok}
                className="btn btn-xs"
                onClick={() => setDraft((d) => (d ? `${d} ${tok} ` : `${tok} `))}
              >
                {tok}
              </button>
            ))}
          </div>
          <span className="muted">User post</span>
        </div>
        <div style={{ display: 'flex', gap: 6 }}>
          <textarea
            className="composer-input"
            placeholder={snap.session?.status === 'closed' ? 'Session is closed (read-only).' : 'Post to Agora board using @team:, @cluster:, @agent:, or #seq...'}
            value={draft}
            disabled={!snap.session || snap.session.status === 'closed' || posting}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) submit();
            }}
          />
          <button
            className="btn btn-primary"
            disabled={!draft.trim() || !snap.session || snap.session.status === 'closed' || posting}
            onClick={submit}
          >
            {posting ? 'Sending...' : 'Send'}
          </button>
        </div>
      </div>
    </div>
  );
}
