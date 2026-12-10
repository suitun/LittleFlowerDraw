"""任务库 schema、列定义和 SQL 常量。"""

_SCHEMA_VERSION = 3
_STATS_COLUMNS = (
    "duration_ms",
    "role_count",
    "reference_count",
    "prompt_chars",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_tokens",
    "cost",
    "cost_currency",
    "error_code",
    "api_attempt_count",
)
_ROW_COLUMNS = (
    "id",
    "status",
    "stage",
    "command_id",
    "kind",
    "requester_id",
    "group_id",
    "account_id",
    "scope",
    "source_message_id",
    "source_key",
    "role_names_json",
    "extra_prompt",
    "final_prompt",
    "reference_path",
    "reference_paths_json",
    "api_model",
    "api_size",
    "quota_counted",
    "quota_window_start",
    "group_quota_window_start",
    "quota_refunded",
    "attempts",
    "error",
    "output_path",
    "created_at",
    "started_at",
    "finished_at",
    "requester_group_name",
    "requester_qq_name",
    "api_profile_id",
    "api_response_json",
    "api_request_json",
    "api_attempts_json",
    *_STATS_COLUMNS,
    "api_async_task_id",
    "api_async_status",
)
_SUMMARY_HIDDEN_COLUMNS = {
    "extra_prompt": "''",
    "final_prompt": "''",
    "reference_paths_json": "'[]'",
    "api_response_json": "'{}'",
    "api_request_json": "'{}'",
    "api_attempts_json": "'[]'",
}
_SUMMARY_COLUMNS_SQL = ", ".join(
    f"{alias} AS {column}" if column in _SUMMARY_HIDDEN_COLUMNS else column
    for column in _ROW_COLUMNS
    for alias in (_SUMMARY_HIDDEN_COLUMNS.get(column, column),)
)
_SELECT_TASK_SQL = f"SELECT {', '.join(_ROW_COLUMNS)} FROM drawing_tasks"
_SELECT_TASK_SUMMARY_SQL = f"SELECT {_SUMMARY_COLUMNS_SQL} FROM drawing_tasks"
_CREATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_sequence (
    name TEXT PRIMARY KEY,
    next_id INTEGER NOT NULL
);
INSERT OR IGNORE INTO task_sequence(name, next_id) VALUES ('drawing', 1);

CREATE TABLE IF NOT EXISTS drawing_tasks (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT '',
    command_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    requester_id TEXT NOT NULL,
    group_id TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    source_message_id TEXT NOT NULL DEFAULT '',
    source_key TEXT NOT NULL UNIQUE,
    role_names_json TEXT NOT NULL,
    extra_prompt TEXT NOT NULL DEFAULT '',
    final_prompt TEXT NOT NULL,
    reference_path TEXT NOT NULL,
    reference_paths_json TEXT NOT NULL DEFAULT '',
    api_model TEXT NOT NULL,
    api_size TEXT NOT NULL,
    quota_counted INTEGER NOT NULL DEFAULT 0,
    quota_window_start INTEGER NOT NULL DEFAULT 0,
    group_quota_window_start INTEGER NOT NULL DEFAULT 0,
    quota_refunded INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    output_path TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    started_at INTEGER NOT NULL DEFAULT 0,
    finished_at INTEGER NOT NULL DEFAULT 0,
    requester_group_name TEXT NOT NULL DEFAULT '',
    requester_qq_name TEXT NOT NULL DEFAULT '',
    api_profile_id TEXT NOT NULL DEFAULT '',
    api_response_json TEXT NOT NULL DEFAULT '{}',
    api_request_json TEXT NOT NULL DEFAULT '{}',
    api_attempts_json TEXT NOT NULL DEFAULT '[]',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    role_count INTEGER NOT NULL DEFAULT 0,
    reference_count INTEGER NOT NULL DEFAULT 0,
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    cost_currency TEXT NOT NULL DEFAULT 'USD',
    error_code TEXT NOT NULL DEFAULT '',
    api_attempt_count INTEGER NOT NULL DEFAULT 0,
    api_async_task_id TEXT NOT NULL DEFAULT '',
    api_async_status TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS task_roles (
    task_id INTEGER NOT NULL,
    role_name TEXT NOT NULL,
    position INTEGER NOT NULL,
    is_reference INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (task_id, role_name),
    FOREIGN KEY (task_id) REFERENCES drawing_tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS drawing_task_roles_name
ON task_roles(role_name, task_id);

CREATE TABLE IF NOT EXISTS task_api_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    attempt_no INTEGER NOT NULL,
    at INTEGER NOT NULL,
    status TEXT NOT NULL,
    status_code INTEGER,
    request_json TEXT NOT NULL DEFAULT '{}',
    response_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    cost_currency TEXT NOT NULL DEFAULT 'USD',
    FOREIGN KEY (task_id) REFERENCES drawing_tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS drawing_task_attempts_task
ON task_api_attempts(task_id, attempt_no);

CREATE TABLE IF NOT EXISTS task_role_stats (
    role_name TEXT PRIMARY KEY,
    success_count INTEGER NOT NULL DEFAULT 0,
    last_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS drawing_daily_stats (
    date TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    model TEXT NOT NULL,
    runs INTEGER NOT NULL DEFAULT 0,
    succeeded INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    cancelled INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, scope_type, scope_id, kind, model)
);

DROP INDEX IF EXISTS one_active_task_per_user;
CREATE INDEX IF NOT EXISTS drawing_task_requester_status
ON drawing_tasks(requester_id, status);
CREATE INDEX IF NOT EXISTS drawing_task_queue_order
ON drawing_tasks(status, id);
CREATE INDEX IF NOT EXISTS drawing_task_finished
ON drawing_tasks(status, finished_at);
CREATE INDEX IF NOT EXISTS drawing_task_group_finished
ON drawing_tasks(group_id, finished_at);
CREATE INDEX IF NOT EXISTS drawing_task_requester_finished
ON drawing_tasks(requester_id, finished_at);
CREATE INDEX IF NOT EXISTS drawing_task_kind_finished
ON drawing_tasks(kind, finished_at);
CREATE INDEX IF NOT EXISTS drawing_task_profile_finished
ON drawing_tasks(api_profile_id, finished_at);
CREATE INDEX IF NOT EXISTS drawing_task_created
ON drawing_tasks(created_at);
"""
_INSERT_TASK_SQL = """
INSERT INTO drawing_tasks (
    id, status, stage, command_id, kind, requester_id, group_id, account_id, scope,
    source_message_id, source_key, role_names_json, extra_prompt, final_prompt,
    reference_path, reference_paths_json, api_model, api_size, created_at, requester_group_name, requester_qq_name,
    api_profile_id, group_quota_window_start, role_count, reference_count, prompt_chars
) VALUES (?, 'queued', '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
"""
