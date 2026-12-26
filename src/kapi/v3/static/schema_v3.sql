
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS goals (
    goal_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL,
    objective TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    goal_branch TEXT NOT NULL,
    oracle_cmd TEXT NOT NULL,
    oracle_version TEXT NOT NULL DEFAULT '1',
    protected_paths_json TEXT NOT NULL DEFAULT '[]',
    protected_hashes_json TEXT NOT NULL DEFAULT '{}',
    metric_direction TEXT NOT NULL DEFAULT 'higher',
    target_metric REAL,
    phase TEXT NOT NULL DEFAULT 'active',
    blocked_code TEXT,
    blocked_message TEXT,
    total_budget_usd REAL NOT NULL DEFAULT 50.0,
    daily_budget_usd REAL NOT NULL DEFAULT 15.0,
    max_no_progress_rounds INTEGER NOT NULL DEFAULT 5,
    no_progress_streak INTEGER NOT NULL DEFAULT 0,
    max_rounds INTEGER NOT NULL DEFAULT 100,
    rounds_completed INTEGER NOT NULL DEFAULT 0,
    best_checkpoint_id TEXT,
    best_metric REAL,
    generator_profile TEXT NOT NULL DEFAULT 'deepseek',
    verifier_profile TEXT NOT NULL DEFAULT 'codex',
    holdout_dir TEXT NOT NULL DEFAULT '',
    holdout_hashes_json TEXT NOT NULL DEFAULT '{}',
    verifier_review_mode TEXT NOT NULL DEFAULT 'off',
    budget_policy TEXT NOT NULL DEFAULT 'hard',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
    goal_revision INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    subject TEXT NOT NULL,
    description TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'code',
    status TEXT NOT NULL DEFAULT 'pending',
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    write_scopes_json TEXT NOT NULL DEFAULT '[]',
    priority INTEGER NOT NULL DEFAULT 100,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    owner_attempt_id TEXT,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_goal_status ON tasks(goal_id, status, priority);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    goal_revision INTEGER NOT NULL,
    lease_token TEXT NOT NULL,
    lease_expires_at REAL NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    generator_vendor TEXT NOT NULL DEFAULT '',
    worktree_path TEXT,
    attempt_branch TEXT,
    base_commit TEXT,
    candidate_commit TEXT,
    artifact_hash TEXT,
    status TEXT NOT NULL DEFAULT 'reserved',
    reserved_usd REAL NOT NULL DEFAULT 0.0,
    actual_usd REAL,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    oracle_receipt_json TEXT,
    evidence_review_json TEXT,
    promote_old_sha TEXT,
    rejection_reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attempts_goal_status ON attempts(goal_id, status);
CREATE INDEX IF NOT EXISTS idx_attempts_lease ON attempts(status, lease_expires_at);

CREATE TABLE IF NOT EXISTS budget_ledger (
    entry_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
    attempt_id TEXT REFERENCES attempts(attempt_id) ON DELETE SET NULL,
    utc_day TEXT NOT NULL,
    entry_type TEXT NOT NULL, -- 'reserve' | 'settle' | 'release' | 'adjust'
    amount_usd REAL NOT NULL,
    provider TEXT,
    model TEXT,
    note TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_goal_day ON budget_ledger(goal_id, utc_day);

CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id) ON DELETE CASCADE,
    commit_sha TEXT NOT NULL,
    metric_value REAL,
    oracle_version TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    promoted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_checkpoints_goal ON checkpoints(goal_id, created_at);

CREATE TABLE IF NOT EXISTS evidence (
    evidence_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
    task_id TEXT,
    attempt_id TEXT,
    kind TEXT NOT NULL, -- 'falsified_route' | 'oracle_receipt' | 'scout_claim' | 'review_finding'
    summary TEXT NOT NULL,
    commit_sha TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_evidence_goal_kind ON evidence(goal_id, kind);

CREATE TABLE IF NOT EXISTS human_approvals (
    approval_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES goals(goal_id) ON DELETE CASCADE,
    kind TEXT NOT NULL, -- 'merge_main' | 'budget_increase' | 'scope_change' | 'blocked_escalation'
    title TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    decision_note TEXT,
    decided_at REAL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_approvals_goal_status ON human_approvals(goal_id, status);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    goal_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_goal ON events(goal_id, seq);
