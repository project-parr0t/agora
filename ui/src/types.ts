export interface AgoraSession {
  session_id: string;
  title: string;
  goal: string;
  preset: string;
  status: string;
  revision: string;
  workspace_root: string;
  max_concurrent_active: number;
  max_mentions_per_post: number;
  allow_adversarial: number;
  elimination_mode: string;
  defense_window_turns: number;
  vote_quorum_ratio: number;
  read_only: number;
  token_budget: number;
  tokens_used: number;
  summary: string;
  created_at: string;
  updated_at: string;
}

export interface AgoraCluster {
  cluster_id: string;
  session_id: string;
  name: string;
  mission: string;
  lead_agent_id: string;
  workspace_policy: string;
  workspace_path: string;
  posture_mode: string;
  dispatch_policy: string;
  integrity_hp: number;
  max_integrity_hp: number;
  token_budget: number;
  tokens_used: number;
  status: string;
  permissions: Record<string, unknown>;
  artifacts: Array<Record<string, unknown>>;
  metadata: Record<string, unknown>;
}

export interface ClusterRelation {
  session_id: string;
  source_cluster_id: string;
  target_cluster_id: string;
  relation: string;
  notes: string;
}

export interface AgoraTeam {
  team_id: string;
  session_id: string;
  cluster_id: string | null;
  name: string;
  lead_agent_id: string;
  alignment: {
    cooperation_style?: string;
    risk_posture?: string;
    communication_norm?: string;
    charter?: string;
  };
  mention_policy: string;
  quorum_k: number;
  private_room_enabled: number;
  status: string;
  permissions: Record<string, unknown>;
}

export interface EffectivePermissions {
  workspace_read: boolean;
  workspace_write: boolean;
  shell_exec: boolean;
  network_access: boolean;
  board_post: boolean;
  board_mention_team: boolean;
  board_mention_cluster: boolean;
  board_mention_all: boolean;
  cluster_attack: boolean;
  spawn_subworker: boolean;
  custom: Record<string, unknown>;
}

export interface AgoraAgent {
  agent_id: string;
  session_id: string;
  cluster_id: string | null;
  team_id: string | null;
  display_name: string;
  role: string;
  provider_id: string;
  model_id: string;
  effort: string;
  brief: string;
  runtime_handle: string;
  workspace_mode: string;
  workspace_path: string;
  status: string;
  tokens_used: number;
  unread_mentions: number;
  last_active_at: string;
  permission_overrides: Record<string, unknown>;
  effective_permissions: EffectivePermissions;
  prompt_layers: Record<string, string>;
  prompt_sha256: string;
  topology_kind: string;
}

export interface AgoraPost {
  seq: number;
  session_id: string;
  channel: string;
  author_agent_id: string;
  author_kind: string;
  author_display: string;
  post_type: string;
  reply_to_seq: number | null;
  body: string;
  citations: number[];
  mentions: Array<{
    target_agent_id: string;
    raw_token: string;
    mention_kind: string;
    status: string;
  }>;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface AgoraAttack {
  attack_id: string;
  attacker_cluster_id: string;
  target_cluster_id: string;
  attacker_agent_id: string;
  attack_type: string;
  target_ref: string;
  evidence: string;
  defense_text: string;
  verdict: string;
  damage: number;
  rationale: string;
  status: string;
  post_seq: number | null;
}

export interface AgoraVote {
  vote_id: number;
  target_cluster_id: string;
  voter_id: string;
  voter_kind: string;
  vote: string;
  reason: string;
  created_at: string;
}

export interface AgoraEvent {
  event_seq: number;
  session_id: string;
  event_type: string;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface ProviderModel {
  full_id: string;
  provider_id: string;
  model_id: string;
  display_name: string;
  efforts: string[];
  supports_vision: boolean;
  supports_tools: boolean;
  available: boolean;
  unavailable_reason: string;
}

export interface ProviderStatus {
  provider_id: string;
  display_name: string;
  status: string;
  enabled: boolean;
  detail: string;
  endpoint: string;
  active_model_count: number;
  capabilities: Record<string, boolean>;
  models: ProviderModel[];
  config: Record<string, unknown>;
}

export interface ResetRequest {
  request_id: string;
  conversation_id: string;
  mode: string;
  reason: string;
  requested_by: string;
  status: string;
  created_at: string;
}

export interface ResetAuthState {
  conversation_id: string;
  mode: 'none' | 'one_time' | 'session';
  grant_id: string;
  expires_at: string | null;
  granted_via: string;
  pending_requests: ResetRequest[];
}

export interface HiveBackup {
  filename: string;
  path: string;
  size_bytes: number;
  created_at: string;
}

export interface HiveSnapshot {
  hive: {
    reset_epoch: number;
    last_reset_at: string;
    last_event_seq: number;
    data_dir: string;
    backups: HiveBackup[];
  };
  conversation_id: string;
  reset_auth: ResetAuthState;
  sessions: AgoraSession[];
  active_session_id: string;
  session: AgoraSession | null;
  clusters: AgoraCluster[];
  relations: ClusterRelation[];
  teams: AgoraTeam[];
  agents: AgoraAgent[];
  posts: AgoraPost[];
  attacks: AgoraAttack[];
  votes: AgoraVote[];
  events: AgoraEvent[];
  wakeup_plan: {
    max_concurrent_active?: number;
    currently_working?: number;
    available_slots?: number;
    pending_total?: number;
    alerts?: Array<{ kind: string; agents?: string[]; count_in_window?: number }>;
  };
  permission_audit: Array<{
    audit_id: number;
    target_kind: string;
    target_id: string;
    action: string;
    permissions: Record<string, unknown>;
    actor: string;
    reason: string;
    created_at: string;
  }>;
  provider_runs: Array<{
    run_id: string;
    agent_id: string;
    provider_id: string;
    model_id: string;
    status: string;
    receipt_sha256: string;
    input_tokens: number;
    output_tokens: number;
    elapsed_ms: number;
    error: string;
    created_at: string;
  }>;
  providers: ProviderStatus[];
  active_models: ProviderModel[];
  unavailable_providers: Array<{
    provider_id: string;
    display_name: string;
    status: string;
    reason: string;
  }>;
  default_permissions: EffectivePermissions;
  immutable_denied_targets: string[];
}
