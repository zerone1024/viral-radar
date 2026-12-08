-- Viral Radar SQLite Schema (Exact 10 Business Tables, No AUTOINCREMENT / No sqlite_sequence)

-- 1. 对标创作者表
CREATE TABLE IF NOT EXISTS creators (
    id INTEGER PRIMARY KEY,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    platform TEXT NOT NULL CHECK (platform IN ('douyin', 'xhs', 'youtube')),
    platform_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    profile_url TEXT NOT NULL DEFAULT '',
    followers INTEGER NOT NULL DEFAULT 0 CHECK (followers >= 0),
    tier TEXT CHECK (tier IN ('S', 'A', 'B', 'C') OR tier IS NULL),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    notes TEXT NOT NULL DEFAULT '',
    last_scanned_at TEXT,
    last_observed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (is_demo, platform, platform_id)
);

-- 2. 创作者每日粉丝快照表
CREATE TABLE IF NOT EXISTS creator_snapshots (
    id INTEGER PRIMARY KEY,
    creator_id INTEGER NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
    snapshot_date TEXT NOT NULL,
    followers INTEGER NOT NULL CHECK (followers >= 0),
    tier TEXT CHECK (tier IN ('S', 'A', 'B', 'C') OR tier IS NULL),
    observed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (creator_id, snapshot_date)
);

-- 3. 作品与三信号评分/证据冻结主表
CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    is_protected_asset INTEGER NOT NULL DEFAULT 0 CHECK (is_protected_asset IN (0, 1)),
    creator_id INTEGER REFERENCES creators(id) ON DELETE SET NULL,
    platform TEXT NOT NULL CHECK (platform IN ('douyin', 'xhs', 'youtube')),
    platform_work_id TEXT NOT NULL,
    author_name_snapshot TEXT NOT NULL DEFAULT '',
    author_platform_id_snapshot TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT '视频',
    create_time INTEGER NOT NULL DEFAULT 0,
    cover_url TEXT NOT NULL DEFAULT '',
    work_url TEXT NOT NULL DEFAULT '',
    likes INTEGER NOT NULL DEFAULT 0 CHECK (likes >= 0),
    comments INTEGER NOT NULL DEFAULT 0 CHECK (comments >= 0),
    collects INTEGER NOT NULL DEFAULT 0 CHECK (collects >= 0),
    shares INTEGER NOT NULL DEFAULT 0 CHECK (shares >= 0),
    views INTEGER CHECK (views IS NULL OR views >= 0),
    metric_name TEXT CHECK (metric_name IN ('likes', 'likes_plus_collects', 'views') OR metric_name IS NULL),
    r_value REAL NOT NULL DEFAULT 0.0,
    m_value REAL NOT NULL DEFAULT 0.0,
    tier TEXT CHECK (tier IN ('S', 'A', 'B', 'C') OR tier IS NULL),
    m_base REAL,
    grade TEXT NOT NULL DEFAULT 'ordinary' CHECK (grade IN ('T3', 'T2', 'T1', 'low_quality', 'ordinary')),
    cold_start INTEGER NOT NULL DEFAULT 0 CHECK (cold_start IN (0, 1)),
    metric_missing_warning INTEGER NOT NULL DEFAULT 0 CHECK (metric_missing_warning IN (0, 1)),
    is_frozen INTEGER NOT NULL DEFAULT 0 CHECK (is_frozen IN (0, 1)),
    frozen_metric_name TEXT CHECK (frozen_metric_name IN ('likes', 'likes_plus_collects', 'views') OR frozen_metric_name IS NULL),
    frozen_baseline REAL,
    frozen_followers INTEGER,
    frozen_tier TEXT CHECK (frozen_tier IN ('S', 'A', 'B', 'C') OR frozen_tier IS NULL),
    frozen_m_base REAL,
    frozen_sample_json TEXT,
    scored_at TEXT,
    last_observed_at TEXT NOT NULL,
    last_batch_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (is_demo, platform, platform_work_id)
);

CREATE TRIGGER IF NOT EXISTS trg_works_same_domain_insert
BEFORE INSERT ON works
WHEN NEW.creator_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'cross_domain_creator_work_forbidden')
    WHERE (SELECT is_demo FROM creators WHERE id = NEW.creator_id) != NEW.is_demo;
END;

CREATE TRIGGER IF NOT EXISTS trg_works_same_domain_update
BEFORE UPDATE OF creator_id, is_demo ON works
BEGIN
    SELECT RAISE(ABORT, 'immutable_work_is_demo')
    WHERE NEW.is_demo != OLD.is_demo;
    SELECT RAISE(ABORT, 'cross_domain_creator_work_forbidden')
    WHERE NEW.creator_id IS NOT NULL
      AND (SELECT is_demo FROM creators WHERE id = NEW.creator_id) != NEW.is_demo;
END;

-- 4. 作品每日指标快照表
CREATE TABLE IF NOT EXISTS work_snapshots (
    id INTEGER PRIMARY KEY,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    snapshot_date TEXT NOT NULL,
    likes INTEGER NOT NULL DEFAULT 0 CHECK (likes >= 0),
    comments INTEGER NOT NULL DEFAULT 0 CHECK (comments >= 0),
    collects INTEGER NOT NULL DEFAULT 0 CHECK (collects >= 0),
    shares INTEGER NOT NULL DEFAULT 0 CHECK (shares >= 0),
    views INTEGER CHECK (views IS NULL OR views >= 0),
    r_value REAL NOT NULL DEFAULT 0.0,
    m_value REAL NOT NULL DEFAULT 0.0,
    grade TEXT NOT NULL CHECK (grade IN ('T3', 'T2', 'T1', 'low_quality', 'ordinary')),
    observed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (work_id, snapshot_date)
);

-- 5. L1 快评与 L2 深度拆解结果表
CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    level TEXT NOT NULL CHECK (level IN ('L1', 'L2')),
    result_json TEXT NOT NULL,
    life TEXT CHECK (life IN ('时效', '长青') OR life IS NULL),
    confidence REAL,
    model_name TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'live' CHECK (source IN ('live', 'mock', 'worker')),
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (work_id, level)
);

-- 6. 逐字稿表
CREATE TABLE IF NOT EXISTS transcripts (
    id INTEGER PRIMARY KEY,
    work_id INTEGER NOT NULL UNIQUE REFERENCES works(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'processing', 'completed', 'not_applicable', 'skipped_unconfigured', 'failed')),
    source TEXT NOT NULL DEFAULT 'none' CHECK (source IN ('none', 'paraformer', 'whisper', 'manual', 'mock')),
    content TEXT,
    language TEXT NOT NULL DEFAULT 'zh',
    duration_sec REAL,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 7. SOP 可复用选题模式库表
CREATE TABLE IF NOT EXISTS sop_patterns (
    id INTEGER PRIMARY KEY,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    source_analysis_id INTEGER UNIQUE REFERENCES analyses(id) ON DELETE SET NULL,
    primary_work_id INTEGER REFERENCES works(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '通用',
    platforms_json TEXT NOT NULL DEFAULT '[]',
    life TEXT NOT NULL DEFAULT '长青' CHECK (life IN ('时效', '长青')),
    hook_formula TEXT NOT NULL DEFAULT '',
    structure_template TEXT NOT NULL DEFAULT '',
    triggers_json TEXT NOT NULL DEFAULT '[]',
    checklist_json TEXT NOT NULL DEFAULT '[]',
    anti_patterns TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    source_works_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 8. 扫描与批量导入日志队列表
CREATE TABLE IF NOT EXISTS scan_log (
    id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL,
    trigger_type TEXT NOT NULL CHECK (trigger_type IN ('scheduled', 'manual', 'import', 'sync')),
    collector_mode TEXT NOT NULL DEFAULT 'auto',
    is_demo_domain INTEGER CHECK (is_demo_domain IN (0, 1) OR is_demo_domain IS NULL),
    external_batch_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'running', 'completed', 'completed_with_errors', 'failed')),
    total_creators INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    works_upserted INTEGER NOT NULL DEFAULT 0,
    booms_found INTEGER NOT NULL DEFAULT 0,
    error_details_json TEXT NOT NULL DEFAULT '[]',
    started_at TEXT,
    finished_at TEXT,
    created_at TEXT NOT NULL
);

-- 9. 异步分析任务队列表
CREATE TABLE IF NOT EXISTS analysis_queue (
    id INTEGER PRIMARY KEY,
    work_id INTEGER NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    task_type TEXT NOT NULL CHECK (task_type IN ('L1', 'L2', 'transcript')),
    enqueue_source TEXT NOT NULL DEFAULT 'auto' CHECK (enqueue_source IN ('auto', 'manual')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'processing', 'completed', 'failed', 'cancelled')),
    priority_grade TEXT NOT NULL DEFAULT 'T1' CHECK (priority_grade IN ('T3', 'T2', 'T1')),
    priority_rank INTEGER NOT NULL DEFAULT 1,
    work_create_time INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    blocked_reason TEXT,
    blocked_date TEXT,
    active_reservation_id TEXT,
    reservation_date TEXT,
    reserved_max_cost_pico_usd INTEGER NOT NULL DEFAULT 0,
    settled_cost_pico_usd INTEGER NOT NULL DEFAULT 0,
    claimed_by TEXT,
    lease_token TEXT,
    lease_expires_at TEXT,
    completed_lease_token TEXT,
    completed_analysis_id INTEGER,
    completed_sop_id INTEGER,
    completed_date TEXT,
    force_overwrite_manual INTEGER NOT NULL DEFAULT 0 CHECK (force_overwrite_manual IN (0, 1)),
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 10. 系统设置、单调序列高水位与 L1 每日持久化预扣账本表
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 性能与并发唯一约束索引
CREATE INDEX IF NOT EXISTS idx_creators_demo_active_platform
    ON creators(is_demo, is_active, platform);

CREATE INDEX IF NOT EXISTS idx_works_demo_grade_ctime
    ON works(is_demo, grade, create_time DESC);

CREATE INDEX IF NOT EXISTS idx_works_protected_ctime
    ON works(is_protected_asset, create_time DESC) WHERE is_protected_asset = 1;

CREATE INDEX IF NOT EXISTS idx_works_creator_demo_ctime
    ON works(creator_id, is_demo, create_time DESC, platform_work_id DESC);

CREATE INDEX IF NOT EXISTS idx_works_platform_grade_ctime
    ON works(platform, grade, create_time DESC);

CREATE INDEX IF NOT EXISTS idx_analyses_level_life
    ON analyses(level, life);

CREATE INDEX IF NOT EXISTS idx_sop_demo_life_updated
    ON sop_patterns(is_demo, life, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_scan_log_scope_status
    ON scan_log(scope, status);

DROP INDEX IF EXISTS idx_scan_log_external_batch;

CREATE UNIQUE INDEX IF NOT EXISTS idx_scan_log_unique_batch_claim
    ON scan_log(COALESCE(is_demo_domain, -1), scope, external_batch_id)
    WHERE external_batch_id IS NOT NULL
      AND status IN ('pending', 'running', 'completed');

CREATE UNIQUE INDEX IF NOT EXISTS idx_aq_unique_active_task
    ON analysis_queue(work_id, task_type) WHERE status IN ('pending', 'processing');

CREATE INDEX IF NOT EXISTS idx_aq_type_status_prio
    ON analysis_queue(task_type, status, priority_rank DESC, work_create_time DESC);

CREATE INDEX IF NOT EXISTS idx_aq_work_type_status
    ON analysis_queue(work_id, task_type, status);

CREATE INDEX IF NOT EXISTS idx_aq_type_completed_date
    ON analysis_queue(task_type, status, completed_date);
