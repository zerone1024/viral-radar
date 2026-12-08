export type Platform = 'douyin' | 'xhs' | 'youtube'
export type Grade = 'T3' | 'T2' | 'T1' | 'low_quality' | 'ordinary'
export type LifeType = '长青' | '时效'

export interface WorkItem {
  id: number
  is_demo: boolean
  is_protected_asset: boolean
  creator_id: number | null
  platform: Platform
  platform_work_id: string
  author_name_snapshot: string
  author_platform_id_snapshot?: string
  title: string
  content_type: string
  create_time: number
  cover_url?: string
  cover_proxy_url: string
  work_url: string
  work_url_safe?: boolean
  likes: number
  comments: number
  collects: number
  shares: number
  views: number | null
  metric_name: string | null
  r_value: number
  m_value: number
  tier: string | null
  m_base?: number | null
  grade: Grade
  cold_start?: boolean
  metric_missing_warning?: boolean
  is_frozen?: boolean
  life?: LifeType | null
  has_l1?: boolean
  has_l2?: boolean
}

export interface PlatformStat {
  platform: Platform
  active_creators: number
  total_creators: number
  total_works: number
  total_booms: number
  last_scanned_at: string | null
}

export interface DashboardResponse {
  health: {
    status: 'healthy' | 'warning' | 'error' | 'running'
    message: string
    latest_scan: Record<string, any> | null
    l1_quota_exhausted: boolean
    l1_restore_hold: boolean
    l1_ledger_corrupted?: boolean
    l1_today_committed_usd: string
    l1_daily_budget_usd: string
  }
  platforms: PlatformStat[]
  summary: {
    total_creators: number
    total_works: number
    total_booms: number
    total_sops: number
    booms_this_week: number
  }
  recent_booms: WorkItem[]
}

export interface CreatorItem {
  id: number
  is_demo: boolean
  platform: Platform
  platform_id: string
  name: string
  avatar_url: string
  profile_url: string
  followers: number
  tier: string | null
  is_active: boolean
  notes: string
  last_scanned_at: string | null
  last_observed_at: string | null
  works_count?: number
  booms_count?: number
}

export interface CreatorDetailResponse {
  creator: CreatorItem
  current_baseline: {
    metric_name: string
    baseline: number
    cold_start: boolean
    sample_count: number
    window: number
  }
  snapshots: Array<{
    id: number
    snapshot_date: string
    followers: number
    tier: string | null
    observed_at: string
  }>
  works: WorkItem[]
}

export interface L1Result {
  summary: string
  factors: string[]
  confidence: number
  caveats: string[]
  life: LifeType
  life_reason: string
}

export interface L2Result {
  hook: string
  structure: string
  triggers: string[] | string
  replicable_elements: string[] | string
  non_replicable_context: string
  verdict_summary?: string
}

export interface SopSourceWork {
  work_id: number
  title_snapshot: string
  author_snapshot: string
  platform: Platform
  work_url: string
  work_available: boolean
}

export interface SopItem {
  id: number
  is_demo: boolean
  source_analysis_id: number | null
  primary_work_id: number | null
  title: string
  category: string
  platforms: Platform[]
  life: LifeType
  hook_formula: string
  structure_template: string
  triggers: string[]
  checklist: string[]
  anti_patterns: string
  notes: string
  source_works: SopSourceWork[]
  created_at: string
  updated_at: string
}

export interface WorkDetailResponse {
  work: WorkItem
  metric_unit_label: string
  frozen_snapshot: {
    is_frozen: boolean
    frozen_metric_name: string | null
    frozen_metric_label: string
    frozen_baseline: number | null
    frozen_followers: number | null
    frozen_tier: string | null
    frozen_m_base: number | null
    scored_at: string | null
    life: LifeType | null
    sample: {
      metric_name: string
      baseline: number
      cold_start: boolean
      window: number
      samples: Array<{
        work_id: number
        platform_work_id: string
        metric_value: number
        create_time: number
      }>
    } | null
  }
  l1_analysis: {
    id: number
    result: L1Result
    life: LifeType
    confidence: number
    model_name: string
    source: string
    cost_usd: number
    updated_at: string
  } | null
  l1_state: {
    code: string
    message: string
    queue: Record<string, any> | null
  }
  l2_analysis: {
    id: number
    result: L2Result
    life: LifeType
    model_name: string
    source: string
    updated_at: string
  } | null
  l2_state: {
    code: string
    message: string
    queue: Record<string, any> | null
  }
  transcript: {
    id: number
    status: string
    source: string
    content: string | null
    language: string
    duration_sec: number | null
    error_message: string | null
    updated_at: string
  } | null
  transcript_state: {
    code: string
    message: string
    queue: Record<string, any> | null
  }
  snapshots: Array<{
    snapshot_date: string
    likes: number
    comments: number
    collects: number
    shares: number
    views: number | null
    r_value: number
    m_value: number
    grade: Grade
    observed_at: string
  }>
  linked_sops: SopItem[]
}

export interface SettingsViewResponse {
  config: {
    scan_schedule: {
      douyin: string
      xhs: string
      youtube: string
      enabled: boolean
    }
    scoring: {
      youtube_core_metric: 'views' | 'likes'
      baseline_window: number
      tiers: {
        s_min_followers: number
        s_m_base: number
        a_min_followers: number
        a_m_base: number
        b_min_followers: number
        b_m_base: number
        c_m_base: number
      }
      grade_ladder: {
        t3_r: number
        t3_m_mult: number
        t2_r: number
        t2_m_mult: number
        t1_r: number
        t1_m_mult: number
      }
    }
    l1: {
      daily_budget_usd: string
      daily_max_count: number
      base_url: string
      model: string
      pricing_mode: 'token' | 'fixed'
      price_in_per_1m: string | null
      price_out_per_1m: string | null
      fixed_call_cost_usd: string | null
      max_output_tokens: number
      confirm_active_pricing?: boolean
      pricing_confirmed_for: {
        base_url: string
        model: string
        pricing_mode: 'token' | 'fixed'
      } | null
    }
    l2: {
      auto_enqueue_min_grade: 'T3' | 'T2' | 'T1'
      daily_max_count: number
      lease_minutes: number
    }
  }
  effective_l1_target: {
    base_url: string
    base_url_overridden_by_env?: boolean
    model: string
    model_overridden_by_env?: boolean
    pricing_mode: 'token' | 'fixed' | string
    price_in_per_1m?: string | null
    price_out_per_1m?: string | null
    fixed_call_cost_usd?: string | null
    max_output_tokens?: number
    pricing_confirmed: boolean
  }
  l1_today_ledger: {
    date: string
    daily_budget_usd: string
    total_committed_usd: string
    local_calls_usd: string
    reconciled_gap_usd: string
    completed_count: number
    in_flight_count: number
    daily_max_count: number
    reconciliation_hold: boolean
    ledger_corrupted?: boolean
    ledger_corruption_reason?: string | null
    usage_contract_violated: boolean
    calls_count: number
  }
  channels: {
    collector_mode: string
    effective_collector_driver: string
    l1_mode: string
    effective_l1_driver: string
    transcript_mode: string
  }
  credentials_ready: Record<string, boolean>
  next_scheduled_runs: Record<string, string | null>
}
