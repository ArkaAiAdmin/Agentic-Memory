export interface AuthIdentity {
  principal_id: string;
  tenant_id: string;
  roles: string[];
  is_global_admin: boolean;
  auth_kind?: string;
  csrf_token?: string;
  expires_at?: string;
}

export interface SortSpec {
  field: string;
  dir: 'asc' | 'desc';
}

export interface ResponseMeta {
  tenant_id?: string;
  took_ms?: number;
}

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
  next_cursor?: string | null;
  sort?: SortSpec[];
  meta?: ResponseMeta;
}

export interface StructuredApiError {
  code?: string;
  message: string;
  required_permission?: string | { action: string; resource: string };
  request_id?: string;
  field?: string;
}

export interface ObservabilitySummary {
  corpus: {
    memories_active: number;
    memories_deleted: number;
    kg_facts: number;
    kg_entities: number;
    beliefs: number;
  };
  journal: { enabled: boolean; pending?: number; failed?: number };
  worker: { task_queue: Record<string, number> | null };
  siem: { drop_counters: Record<string, number> };
  backups: { count: number; last_backup_ts: number | null } | null;
  db_size_bytes: number | null;
  drift: {
    available: boolean;
    has_drift?: boolean;
    has_any_drift?: boolean;
    critical_count: number;
    total_flags: number;
  };
  errors_24h: number;
  meta?: ResponseMeta;
}

export interface MemoryRecord {
  id: string;
  content: string;
  category?: string;
  tags?: string[] | string;
  importance?: number;
  tier?: string;
  pinned?: boolean | number;
  is_global?: boolean | number;
  fitness_score?: number;
  access_count?: number;
  created_at?: string | number;
  updated_at?: string | number;
  deleted_at?: string | number | null;
  data_subject_sub?: string | null;
  title_slug?: string | null;
  metadata?: Record<string, unknown>;
}

export interface SearchHit {
  id: string;
  content: string;
  category?: string;
  tier?: string;
  score?: number;
  fts_score?: number;
  vector_score?: number;
  created_at?: string | number;
}

export interface QualityReport {
  staleness_buckets?: {
    lt_30d?: number;
    d30_90?: number;
    gt_90d?: number;
  };
  near_duplicates?: Array<{
    id_a: string;
    id_b: string;
    similarity?: number;
    preview?: string;
  }>;
  stale_count?: number;
  duplicate_groups?: Array<{
    ids: string[];
    similarity?: number;
    preview?: string;
  }>;
  summary?: Record<string, unknown>;
  items?: Array<Record<string, unknown>>;
}

export interface KgNode {
  id: string;
  name?: string;
  label?: string;
  entity_type?: string;
  type?: string;
  degree?: number;
  created_at?: string | number;
  metadata?: Record<string, unknown>;
}

export interface KgEdge {
  id?: string;
  source?: string;
  target?: string;
  relation?: string;
  predicate?: string;
  weight?: number;
  created_at?: string | number;
}

export interface KgFact {
  id: string;
  subject?: string;
  predicate?: string;
  object?: string;
  confidence?: number;
  valid_at?: string | number | null;
  invalid_at?: string | number | null;
  valid_from?: string | number;
  valid_until?: string | number | null;
  status?: string;
}

export interface BeliefRecord {
  id: string;
  content?: string;
  statement?: string;
  claim?: string;
  subject?: string;
  status?: string;
  confidence?: number;
  pinned?: boolean | number;
  conflict_group?: string | null;
  updated_at?: string | number;
}

export interface EmbeddingPoint {
  id: string;
  label?: string;
  x: number;
  y: number;
  category?: string;
  cluster?: string | number;
}

export interface ComplianceControl {
  id?: string;
  name?: string;
  control?: string;
  framework?: string;
  status?: string;
  detail?: string;
  message?: string;
}

export interface CompliancePosture {
  overall_status?: string;
  score?: number;
  pass_rate?: number;
  controls?: ComplianceControl[];
  summary?: Record<string, unknown>;
  failing_controls?: ComplianceControl[];
  meta?: ResponseMeta;
}

export interface GdprSubject {
  data_subject_sub?: string;
  subject_hash?: string;
  memories?: number;
  kg_facts?: number;
  entities?: number;
  beliefs?: number;
  audit_rows?: number;
  memories_count?: number;
  kg_facts_count?: number;
  kg_entities_count?: number;
  beliefs_count?: number;
  audit_rows_count?: number;
  legal_hold_active?: boolean | number;
}

export interface GdprRequestRow {
  request_id?: string;
  id?: string;
  request_type?: string;
  status?: string;
  data_subject_hash?: string;
  principal_id?: string;
  requested_at?: string | number;
  completed_at?: string | number | null;
  due_at?: string | number | null;
  certificate_hash?: string | null;
  certificate?: Record<string, unknown>;
}

export interface GdprHold {
  id?: string;
  hold_id?: string;
  data_subject_sub?: string;
  data_subject_hash?: string;
  reason?: string;
  status?: string;
  created_at?: string | number;
  created_by?: string;
}

export interface RbacPrincipal {
  id?: string;
  principal_id?: string;
  display_name?: string;
  kind?: string;
  tenant_id?: string;
  created_at?: string | number;
}

export interface RbacRole {
  id?: string;
  role_id?: string;
  name?: string;
  description?: string;
}

export interface RbacBinding {
  principal_id: string;
  role_id: string;
  tenant_id?: string;
  granted_at?: string | number;
}

export interface AclRule {
  id?: string;
  principal_id?: string;
  resource_id?: string;
  action?: string;
  effect?: string;
  tenant_id?: string;
}

export interface AuditLogRow {
  id?: string | number;
  ts?: string | number;
  tool?: string;
  principal_id?: string;
  tenant_id?: string;
  latency_ms?: number;
  results_count?: number;
  status?: string;
  error?: string | null;
  args?: unknown;
  request_id?: string;
  prev_hash?: string;
  entry_hash?: string;
}

export interface AuditSinkRow {
  name?: string;
  healthy?: boolean;
  target?: string;
  kind?: string;
  status?: string;
  drops?: number;
  queue_depth?: number;
  last_error?: string | null;
}

export interface AuditSinksResponse {
  sinks?: AuditSinkRow[];
  items?: AuditSinkRow[];
  drop_counters?: Record<string, number | Record<string, number>>;
  dead_letter_count?: number;
}

export interface JobRow {
  name: string;
  task_type: string;
  freq: string;
  timeout: number;
  description: string;
  run_count: number;
  error_count: number;
  last_run_at: string | number | null;
  last_status: string;
  pending_count: number;
  last_error: string | null;
  attempts: number;
}

export interface BackupRow {
  id: string;
  size_bytes: number;
  created_at: string;
  encrypted: boolean;
  sha256: string | null;
  checksum_file_present: boolean;
  valid: boolean;
  validation_status: string;
}

export interface ConfigResponse {
  config: Record<string, unknown>;
  flags: Record<string, unknown>;
  meta?: ResponseMeta;
}

export interface CloudDeploymentsResponse {
  active?: boolean;
  configured?: boolean;
  deployments?: Array<Record<string, unknown>>;
  items?: Array<Record<string, unknown>>;
}

export type WorkspaceId =
  | 'overview'
  | 'memories'
  | 'knowledge'
  | 'compliance'
  | 'audit'
  | 'operations'
  | 'system';
