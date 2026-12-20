export type Role = "admin" | "editor" | "viewer";
export interface User { id: number; email: string; role: Role; created_at?: string }

export interface Project {
  id: number; name: string; topic: string; topic_aspects: string[]; language: string; tone: string; max_length: number;
  prompt_template: string; prompt_version: number; generation_mode: "llm" | "extractive" | "auto"; publish_mode: "review" | "auto" | "full_auto";
  window_hours: number; sim_threshold: number; topic_threshold: number; weights: Record<string, number>;
  context_items: number; context_sentences: number; min_items: number; auto_retry_unknown: boolean; show_sources: boolean; active: boolean;
  content_profile: ContentProfile; curated_window_hours: number; source_cooldown_hours: number;
  instant_interest: number | null; instant_daily_limit: number; single_min_interest: number | null; slot_min_interest: number | null;
  interest_criteria: string; interest_mode?: "llm" | "hybrid" | "local";
  reference_tg_channels: string[];
  reply_related_days: number;
  /** Аспекты темы составила модель; правка вручную это отключает. Только для чтения. */
  topic_aspects_auto: boolean;
}
export type ContentProfile = "news" | "curated" | "mixed";
export type ContentMode = "news" | "curated";
export type ContentKind = "article" | "video" | "post";
export type ProjectInput = Omit<Project, "id" | "prompt_version" | "topic_aspects_auto">;

export interface ScorePart { value: number; weight: number; contribution: number; neutral?: boolean }
export type ClusterState = "open" | "drafted" | "published" | "closed" | "excluded";
export interface Cluster {
  id: number; title: string; state: ClusterState; item_count: number; source_count: number;
  first_seen: string; last_seen: string; score: number | null; score_breakdown: Record<string, ScorePart> | null;
  published_at: string | null; arrivals: string[] | null; image_item_id: number | null;
  interest?: number | null; interest_reason?: string | null;
  mode?: ContentMode; kind?: ContentKind | null;
}
export interface ClusterDetail extends Omit<Cluster, "arrivals"> {
  project_id: number;
  interest: number | null; interest_reason: string | null;
  image_item_id: number | null;
  items: { id: number; title: string; url: string; published_at: string; source_name: string | null; has_image: boolean; kind?: ContentKind; meta?: Record<string, unknown> }[];
  drafts: { id: number; title: string; status: DraftStatus; created_at: string }[];
}

export type DraftStatus = "generating" | "pending_review" | "approved" | "rejected" | "failed";
export interface Citation { n: number; item_id: number; title: string; url: string; source: string; excerpt: string; image_url?: string | null }
export interface DraftChecks {
  mode?: string; invalid_citations?: number[]; citation_coverage?: number;
  length?: number; edited?: boolean; fallback?: string;
  automatic_review?: { passed: boolean; reasons: string[]; overridden?: boolean; auto_publish_enabled?: boolean; instant?: boolean };
  /** Прежний пост, на который новый выйдет ответом: update — тот же сюжет, link — тот же репозиторий, origin — тот же первоисточник, similar — близкая тема. */
  related?: { draft_id: number; title: string; reason: "update" | "link" | "origin" | "similar"; similarity: number };
}
export interface DraftListItem {
  id: number; kind: "post" | "digest"; title: string; status: DraftStatus; model: string | null;
  checks: DraftChecks; error: string | null; created_at: string; updated_at: string; cluster_ids: number[]; has_image: boolean;
}
export interface GenerationJob {
  id: number; status: "queued"; created_at: string; kind: "post" | "digest"; title: string;
}
export interface Draft extends DraftListItem {
  project_id: number; image_url: string | null; video_url: string | null; video_kind: "video" | "animation"; extra_images: string[];
  reply_to_draft_id: number | null; body: string; citations: Citation[]; params: Record<string, unknown>;
  publications: { id: number; status: PubStatus; error: string | null; sent_at: string | null; channel_name: string }[];
}

export type PubStatus = "pending" | "sending" | "sent" | "failed" | "unknown" | "cancelled";
export interface Publication {
  id: number; status: PubStatus; due_at: string; attempts: number; external_id: string | null; error: string | null;
  sent_at: string | null; draft_id: number; draft_title: string; channel_name: string; channel_type: string;
}

export type SourceType = "rss" | "manual" | "youtube" | "web_search" | "site" | "reddit" | "telegram";
export type ConnectorType = Exclude<SourceType, "rss" | "manual">;
export interface SourceConfig {
  kind?: "channel" | "playlist" | "search"; query?: string; channel_id?: string; playlist_id?: string; feed_url?: string;
  subreddit?: string; sort?: string; period?: string; channel?: string; time_range?: string | null; category?: string; mode?: ContentMode;
}
export interface ConnectorPreview {
  name: string; url: string; mode: ContentMode; feed_url: string | null; count: number; new_count: number;
  sample: { title: string; publisher: string | null; kind: ContentKind; url: string }[];
}
export interface Source {
  id: number; project_id: number; type: SourceType; name: string; url: string; config: SourceConfig; authority: number; poll_minutes: number;
  enabled: boolean; last_fetched_at: string | null; last_ok_at: string | null; last_error: string | null; item_count: number;
  last_entry_count: number; last_new_count: number;
}
export interface Channel {
  id: number; project_id: number; type: "telegram" | "webhook" | "console" | "vk" | "discord"; name: string; config: Record<string, string>;
  enabled: boolean; has_secret: boolean;
}
export type SlotKind = "news" | ContentKind;
export interface Schedule {
  id: number; project_id: number; name: string; cron: string; tz: string; kind: "post" | "digest"; top_n: number;
  enabled: boolean; last_fired_at: string | null; next_fire: string | null; content_kinds: SlotKind[]; lead_minutes: number;
}
export interface PlanSlot {
  schedule_id: number; schedule_name: string; at: string; prepare_at: string; kind: "post" | "digest"; top_n: number;
  content_kinds: SlotKind[]; lead_minutes: number; outcome: "queued" | "drafted" | "empty" | "failed" | null; candidates: number;
  drafts: { id: number; title: string; status: DraftStatus; kind: "post" | "digest"; publications: { status: PubStatus; sent_at: string | null }[] }[];
}
export interface ContentPlan {
  now: string; slots: PlanSlot[]; backlog: { id: number; title: string; kind: "post" | "digest"; created_at: string }[];
}

export interface Dashboard {
  metrics: { items: number; items_prev: number; open_clusters: number; pending_drafts: number; published: number };
  daily: { date: string; items: number }[];
  top_clusters: { id: number; title: string; score: number | null; item_count: number; source_count: number; last_seen: string }[];
  review: { id: number; title: string; created_at: string }[];
  generating: { id: number; kind: "post" | "digest"; title: string; created_at: string }[];
  generation_queue: GenerationJob[];
  queue: { id: number; status: PubStatus; due_at: string; title: string }[];
  upcoming: { id: number; name: string; kind: string; at: string }[];
  pipeline: { worker_seen_seconds: number | null; last_ingest_ok: string | null; failing_sources: number; rss_enabled: number; jobs_queued: number; jobs_failed_24h: number };
  llm: { calls: number; avg_chat_ms: number; prompt_tokens: number; completion_tokens: number; errors: number; provider: string; chat_model: string; embed_model: string };
}

export interface AuditEntry { id: number; user_email: string | null; action: string; entity: string; entity_id: number | null; detail: Record<string, unknown>; created_at: string }
export interface Health { db: boolean; worker_seen_seconds: number | null; provider: string; model?: { ok: boolean; provider: string; error?: string; embed_dim?: number; chat_model?: string; embed_model?: string } }
export interface SystemConfig {
  llm_provider: string; llm_base_url: string | null; llm_model: string; embed_model: string;
  llm_model_env?: string; embed_model_env?: string; runtime_override?: boolean;
  telegram_token_configured: boolean; allow_private_urls: boolean; retention_days: number; worker_concurrency: number;
}

export type SuggestionType = "youtube" | "site" | "reddit" | "telegram";
export interface SourceSuggestion {
  id: number; type: SuggestionType; value: string; name: string; reason: string; score: number; hits: number; samples: string[]; created_at: string;
}
export interface DiscoveryState {
  run: { status: "queued" | "running" | "done" | "failed"; started_at?: string; finished_at?: string; queries?: string[]; found?: number; error?: string } | null;
  suggestions: SourceSuggestion[];
}

export interface EditorialExampleItem {
  cluster_id: number | null;
  title: string;
  decided_at: string | null;
  kind: "draft" | "cluster" | "manual";
}

export interface SourceAffinity {
  source_id: number;
  name: string;
  bonus: number;
}

export interface EditorialModelState {
  stage: string;
  interest_mode?: "llm" | "hybrid" | "local";
  blend_weight?: number;
  thresholds_ready?: boolean;
  recommend_local?: boolean;
  n_pos: number;
  n_neg: number;
  trained_n_pos?: number;
  trained_n_neg?: number;
  n_gold: number;
  trained_at: string | null;
  min_per_class?: number;
  auto_approved_count?: number;
  readiness_pct?: number;
  quality_level?: "collecting" | "learning" | "ready";
  shrink_factor?: number;
  model_type?: string | null;
  roc_auc?: number | null;
  fold_mean_roc_auc?: number | null;
  cv_split?: string | null;
  last_retrain_rejected?: {
    at?: string;
    reason?: string;
    challenger_roc_auc?: number | null;
    challenger_model_type?: string | null;
  } | null;
  actions_since_train?: number;
  actions_until_retrain?: number;
  training_status?: "idle" | "queued" | "running";
  recent_approved?: EditorialExampleItem[];
  recent_rejected?: EditorialExampleItem[];
  source_affinities?: SourceAffinity[];
}

export interface PipelineProgress {
  stage: "idle" | "dedup" | "embedding" | "clustering" | "scoring" | string;
  updated_at?: string;
  done?: number;
  total?: number;
  items_per_sec?: number;
  model?: string;
  last_run?: {
    embedded: number;
    clustered: number;
    new_clusters: number;
    merged: number;
    duplicates: number;
    scored: number;
    duration_sec: number;
    finished_at: string;
  };
}

export interface PipelineStatus {
  progress: PipelineProgress;
  queue: { new: number; enriching: number; embedded: number; clustered: number; duplicate: number };
  active_jobs: { id: number; kind: string; status: string; created_at: string }[];
  clustering_stats: {
    open_clusters: number;
    multi_item_clusters: number;
    multi_source_clusters: number;
    avg_cluster_size: number;
    recent_merges: {
      id: number;
      title: string;
      item_count: number;
      source_count: number;
      last_seen: string;
      cohesion: number | null;
    }[];
  };
  embed_model: string;
  worker_online: boolean;
}
