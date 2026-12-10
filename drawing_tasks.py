"""绘图任务的本地持久化存储：排队顺序、状态流转与历史记录。"""

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import json
import shutil
import sqlite3
import time

from .drawing_task_schema import (
    _CREATE_SCHEMA_SQL,
    _INSERT_TASK_SQL,
    _SCHEMA_VERSION,
    _SELECT_TASK_SQL,
    _SELECT_TASK_SUMMARY_SQL,
)
from .violation_patterns import violation_like_patterns


ACTIVE_STATUSES = ("queued", "running")
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")
INTERRUPTED_ERROR = "插件重启导致任务中断"
_ERROR_LIMIT = 4000


@dataclass(frozen=True)
class TaskRecord:
    """一条绘图任务的完整快照。"""

    id: int
    status: str
    stage: str
    command_id: str
    kind: str
    requester_id: str
    group_id: str
    account_id: str
    scope: str
    source_message_id: str
    source_key: str
    role_names: List[str]
    extra_prompt: str
    final_prompt: str
    reference_path: str
    reference_paths: List[str]
    api_model: str
    api_size: str
    quota_counted: bool
    quota_window_start: int
    group_quota_window_start: int
    quota_refunded: bool
    attempts: int
    error: str
    output_path: str
    created_at: int
    started_at: int
    finished_at: int
    requester_group_name: str = ""
    requester_qq_name: str = ""
    api_profile_id: str = ""
    api_response: Dict[str, Any] = field(default_factory=dict)
    api_request: Dict[str, Any] = field(default_factory=dict)
    api_attempts: List[Dict[str, Any]] = field(default_factory=list)
    duration_ms: int = 0
    role_count: int = 0
    reference_count: int = 0
    prompt_chars: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    cost: float = 0.0
    cost_currency: str = "USD"
    error_code: str = ""
    api_attempt_count: int = 0
    api_async_task_id: str = ""
    api_async_status: str = ""


class TaskStoreError(RuntimeError):
    """绘图任务存储的统一异常基类。"""


class TaskNotFoundError(TaskStoreError):
    """指定的绘图任务不存在。"""


class DuplicateTaskError(TaskStoreError):
    """同一条来源消息已经提交过绘图任务。"""


class ActiveTaskError(TaskStoreError):
    """该用户已有排队或运行中的任务。"""


class QueueFullError(TaskStoreError):
    """排队中的任务数已达上限。"""


def _escape_like(value: str) -> str:
    """按 SQLite LIKE 的 ESCAPE 规则转义用户搜索词。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _decode_list(value: object) -> List[Any]:
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _decode_dict(value: object) -> Dict[str, Any]:
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _usage_values(response: Dict[str, Any]) -> Dict[str, Any]:
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    if not usage and isinstance(response.get("usageMetadata"), dict):
        usage = response["usageMetadata"]
    details = usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}
    billing = response.get("billing") if isinstance(response.get("billing"), dict) else {}

    def as_int(*values: object) -> int:
        for value in values:
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                continue
        return 0

    def as_float(*values: object) -> float:
        for value in values:
            try:
                return max(0.0, float(value))
            except (TypeError, ValueError):
                continue
        return 0.0

    cost_value = as_float(
        response.get("cost"),
        response.get("total_cost"),
        billing.get("cost"),
        usage.get("cost"),
    )
    currency = str(
        response.get("currency")
        or billing.get("currency")
        or usage.get("currency")
        or "USD"
    ).upper()
    return {
        "input_tokens": as_int(
            usage.get("input_tokens"),
            usage.get("prompt_tokens"),
            usage.get("promptTokenCount"),
        ),
        "output_tokens": as_int(
            usage.get("output_tokens"),
            usage.get("completion_tokens"),
            usage.get("candidatesTokenCount"),
        ),
        "total_tokens": as_int(usage.get("total_tokens"), usage.get("totalTokenCount")),
        "cached_tokens": as_int(
            usage.get("cached_tokens"),
            details.get("cached_tokens"),
            usage.get("cachedContentTokenCount"),
        ),
        "cost": cost_value,
        "cost_currency": currency,
    }


def _row_to_record(row: Sequence[object]) -> TaskRecord:
    return TaskRecord(
        id=int(row[0]),
        status=str(row[1]),
        stage=str(row[2]),
        command_id=str(row[3]),
        kind=str(row[4]),
        requester_id=str(row[5]),
        group_id=str(row[6]),
        account_id=str(row[7]),
        scope=str(row[8]),
        source_message_id=str(row[9]),
        source_key=str(row[10]),
        role_names=[str(name) for name in _decode_list(row[11])],
        extra_prompt=str(row[12]),
        final_prompt=str(row[13]),
        reference_path=str(row[14]),
        reference_paths=[
            str(path)
            for path in (_decode_list(row[15]) or ([str(row[14])] if row[14] else []))
        ],
        api_model=str(row[16]),
        api_size=str(row[17]),
        quota_counted=bool(row[18]),
        quota_window_start=int(row[19]),
        group_quota_window_start=int(row[20]),
        quota_refunded=bool(row[21]),
        attempts=int(row[22]),
        error=str(row[23]),
        output_path=str(row[24]),
        created_at=int(row[25]),
        started_at=int(row[26]),
        finished_at=int(row[27]),
        requester_group_name=str(row[28]),
        requester_qq_name=str(row[29]),
        api_profile_id=str(row[30]),
        api_response=_decode_dict(row[31]),
        api_request=_decode_dict(row[32]),
        api_attempts=_decode_list(row[33]),
        duration_ms=int(row[34]),
        role_count=int(row[35]),
        reference_count=int(row[36]),
        prompt_chars=int(row[37]),
        input_tokens=int(row[38]),
        output_tokens=int(row[39]),
        total_tokens=int(row[40]),
        cached_tokens=int(row[41]),
        cost=float(row[42]),
        cost_currency=str(row[43]),
        error_code=str(row[44]),
        api_attempt_count=int(row[45]),
        api_async_task_id=str(row[46]),
        api_async_status=str(row[47]),
    )


class DrawingTaskStore:
    """同步的绘图任务存储，调用方应放入 asyncio.to_thread 执行。"""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.database_path = self.data_dir / "drawing_tasks.sqlite3"
        self.tasks_dir = self.data_dir / "drawing_tasks"
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA foreign_keys = ON")
            old_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            connection.executescript(_CREATE_SCHEMA_SQL)
            self._ensure_columns(connection)
            if old_version < _SCHEMA_VERSION:
                self._migrate(connection, old_version)
            connection.execute(
                "UPDATE task_sequence SET next_id = 1 WHERE name = 'drawing' AND next_id < 1"
            )
            connection.commit()
            connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    @staticmethod
    def _ensure_columns(connection: sqlite3.Connection) -> None:
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(drawing_tasks)")}
        text_columns = (
            "requester_group_name",
            "requester_qq_name",
            "api_profile_id",
            "reference_paths_json",
            "api_response_json",
            "api_request_json",
            "api_attempts_json",
            "api_async_task_id",
            "api_async_status",
        )
        for column in text_columns:
            if column not in columns:
                connection.execute(
                    f"ALTER TABLE drawing_tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        integer_defaults = {
            "group_quota_window_start": 0,
            "duration_ms": 0,
            "role_count": 0,
            "reference_count": 0,
            "prompt_chars": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "api_attempt_count": 0,
        }
        for column, default in integer_defaults.items():
            if column not in columns:
                connection.execute(
                    f"ALTER TABLE drawing_tasks ADD COLUMN {column} INTEGER NOT NULL DEFAULT {default}"
                )
        if "cost" not in columns:
            connection.execute("ALTER TABLE drawing_tasks ADD COLUMN cost REAL NOT NULL DEFAULT 0")
        if "cost_currency" not in columns:
            connection.execute(
                "ALTER TABLE drawing_tasks ADD COLUMN cost_currency TEXT NOT NULL DEFAULT 'USD'"
            )
        if "error_code" not in columns:
            connection.execute(
                "ALTER TABLE drawing_tasks ADD COLUMN error_code TEXT NOT NULL DEFAULT ''"
            )

    def _migrate(self, connection: sqlite3.Connection, old_version: int) -> None:
        if old_version >= 2:
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute("DELETE FROM drawing_daily_stats")
            connection.execute("DELETE FROM task_role_stats")
            rows = connection.execute(
                "SELECT id, kind, status, requester_id, group_id, role_names_json, "
                "reference_paths_json, final_prompt, started_at, finished_at, api_response_json, api_attempts_json "
                "FROM drawing_tasks"
            ).fetchall()
            for row in rows:
                task_id = int(row[0])
                kind = str(row[1])
                role_names = self._json_list(row[5])
                reference_paths = self._json_list(row[6])
                started_at = int(row[8])
                finished_at = int(row[9])
                duration_ms = max(0, finished_at - started_at) * 1000 if started_at and finished_at else 0
                response = self._json_dict(row[10])
                tokens = _usage_values(response)
                connection.execute(
                    "UPDATE drawing_tasks SET role_count = ?, reference_count = ?, prompt_chars = ?, "
                    "duration_ms = ?, input_tokens = ?, output_tokens = ?, total_tokens = ?, "
                    "cached_tokens = ?, cost = ?, cost_currency = ?, api_attempt_count = ? WHERE id = ?",
                    (
                        len(role_names),
                        len(reference_paths),
                        len(str(row[7])),
                        duration_ms,
                        tokens["input_tokens"],
                        tokens["output_tokens"],
                        tokens["total_tokens"],
                        tokens["cached_tokens"],
                        tokens["cost"],
                        tokens["cost_currency"],
                        len(self._json_list(row[11])),
                        task_id,
                    ),
                )
                connection.executemany(
                    "INSERT OR IGNORE INTO task_roles(task_id, role_name, position, is_reference) "
                    "VALUES (?, ?, ?, 1)",
                    [(task_id, name, index) for index, name in enumerate(role_names)],
                )
                if not connection.execute(
                    "SELECT 1 FROM task_api_attempts WHERE task_id = ? LIMIT 1", (task_id,)
                ).fetchone():
                    for index, attempt in enumerate(self._json_list(row[11]), start=1):
                        self._insert_attempt(connection, task_id, index, attempt)
                if str(row[2]) == "succeeded" and kind != "free":
                    self._apply_role_stats(connection, task_id, finished_at)
            for row in connection.execute(
                "SELECT id, status, requester_id, group_id, kind, api_model, started_at, finished_at, "
                "input_tokens, output_tokens, total_tokens, cost FROM drawing_tasks "
                "WHERE status IN ('succeeded', 'failed', 'cancelled')"
            ).fetchall():
                self._record_daily(connection, row)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    @staticmethod
    def _json_list(value: object) -> List[Any]:
        try:
            parsed = json.loads(str(value))
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    @staticmethod
    def _json_dict(value: object) -> Dict[str, Any]:
        try:
            parsed = json.loads(str(value))
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        """每次操作独立连接，便于在线程池中调用并确保连接关闭。"""
        connection = sqlite3.connect(self.database_path, timeout=15)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA temp_store = MEMORY")
            yield connection
        finally:
            connection.close()

    def _load(self, connection: sqlite3.Connection, task_id: int) -> Optional[TaskRecord]:
        row = connection.execute(f"{_SELECT_TASK_SQL} WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        record = _row_to_record(row)
        attempts = self._attempts_for(connection, task_id)
        return replace(record, api_attempts=attempts) if attempts else record

    @staticmethod
    def _attempts_for(connection: sqlite3.Connection, task_id: int) -> List[Dict[str, Any]]:
        rows = connection.execute(
            "SELECT attempt_no, at, status, status_code, request_json, response_json, error, "
            "input_tokens, output_tokens, total_tokens, cached_tokens, cost, cost_currency "
            "FROM task_api_attempts WHERE task_id = ? ORDER BY attempt_no",
            (task_id,),
        ).fetchall()
        return [
            {
                "at": int(row[1]),
                "status": str(row[2]),
                "status_code": int(row[3]) if row[3] is not None else None,
                "request": DrawingTaskStore._json_dict(row[4]),
                "response": DrawingTaskStore._json_dict(row[5]),
                "error": str(row[6]),
                "input_tokens": int(row[7]),
                "output_tokens": int(row[8]),
                "total_tokens": int(row[9]),
                "cached_tokens": int(row[10]),
                "cost": float(row[11]),
                "cost_currency": str(row[12]),
            }
            for row in rows
        ]

    def _insert_attempt(
        self, connection: sqlite3.Connection, task_id: int, attempt_no: int, attempt: Dict[str, Any]
    ) -> None:
        if not isinstance(attempt, dict):
            return
        response = attempt.get("response") if isinstance(attempt.get("response"), dict) else {}
        usage = _usage_values(response)
        connection.execute(
            "INSERT INTO task_api_attempts(task_id, attempt_no, at, status, status_code, request_json, "
            "response_json, error, input_tokens, output_tokens, total_tokens, cached_tokens, cost, cost_currency) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                attempt_no,
                int(attempt.get("at") or time.time()),
                str(attempt.get("status") or "failed"),
                attempt.get("status_code"),
                json.dumps(attempt.get("request") or {}, ensure_ascii=False),
                json.dumps(response, ensure_ascii=False),
                str(attempt.get("error") or "")[:_ERROR_LIMIT],
                usage["input_tokens"],
                usage["output_tokens"],
                usage["total_tokens"],
                usage["cached_tokens"],
                usage["cost"],
                usage["cost_currency"],
            ),
        )

    def _require(self, connection: sqlite3.Connection, task_id: int) -> TaskRecord:
        record = self._load(connection, task_id)
        if record is None:
            raise TaskNotFoundError(f"绘图任务不存在: {task_id}")
        return record

    def _allocate_id(self, connection: sqlite3.Connection) -> int:
        """在事务内领取下一个任务 ID；删除历史不会让 ID 回退。"""
        row = connection.execute("SELECT next_id FROM task_sequence WHERE name = ?", ("drawing",)).fetchone()
        if row is None:
            raise TaskStoreError("绘图任务序号记录缺失")
        next_id = int(row[0])
        connection.execute("UPDATE task_sequence SET next_id = ? WHERE name = ?", (next_id + 1, "drawing"))
        return next_id

    def _task_dir(self, task_id: int) -> Path:
        return self.tasks_dir / str(task_id)

    def _remove_files(self, record: TaskRecord) -> None:
        """删除任务的参考图、生成图和任务目录。"""
        self._remove_paths(record.id, record.reference_path, record.reference_paths, record.output_path)

    def _remove_paths(
        self, task_id: int, reference_path: str, reference_paths: List[str], output_path: str
    ) -> None:
        for path in {reference_path, output_path, *reference_paths}:
            if path:
                Path(path).unlink(missing_ok=True)
        task_dir = self._task_dir(task_id)
        if task_dir.is_dir():
            shutil.rmtree(task_dir)

    @staticmethod
    def _file_record(
        connection: sqlite3.Connection, task_id: int
    ) -> Optional[Tuple[int, str, List[str], str]]:
        row = connection.execute(
            "SELECT id, reference_path, reference_paths_json, output_path FROM drawing_tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            reference_paths = json.loads(str(row[2])) if str(row[2]) else []
        except (TypeError, ValueError):
            reference_paths = []
        if not isinstance(reference_paths, list):
            reference_paths = []
        return int(row[0]), str(row[1]), [str(path) for path in reference_paths], str(row[3])

    def _apply_role_stats(
        self, connection: sqlite3.Connection, task_id: int, finished_at: int
    ) -> None:
        roles = connection.execute(
            "SELECT role_name FROM task_roles WHERE task_id = ?", (task_id,)
        ).fetchall()
        for (role_name,) in roles:
            connection.execute(
                "INSERT INTO task_role_stats(role_name, success_count, last_at) VALUES (?, 1, ?) "
                "ON CONFLICT(role_name) DO UPDATE SET "
                "success_count = success_count + 1, last_at = MAX(last_at, excluded.last_at)",
                (str(role_name), int(finished_at)),
            )

    def _record_daily(self, connection: sqlite3.Connection, row: Sequence[object]) -> None:
        finished_at = int(row[7])
        if finished_at <= 0:
            return
        started_at = int(row[6])
        date = time.strftime("%Y-%m-%d", time.localtime(finished_at))
        group_id = str(row[3])
        scope_type = "group" if group_id else "private"
        scope_id = group_id or str(row[2])
        status = str(row[1])
        success = 1 if status == "succeeded" else 0
        failed = 1 if status == "failed" else 0
        cancelled = 1 if status == "cancelled" else 0
        duration_ms = max(0, finished_at - started_at) * 1000 if started_at else 0
        connection.execute(
            "INSERT INTO drawing_daily_stats(date, scope_type, scope_id, kind, model, runs, succeeded, "
            "failed, cancelled, input_tokens, output_tokens, total_tokens, cost, duration_ms) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(date, scope_type, scope_id, kind, model) DO UPDATE SET "
            "runs = runs + 1, succeeded = succeeded + excluded.succeeded, "
            "failed = failed + excluded.failed, cancelled = cancelled + excluded.cancelled, "
            "input_tokens = input_tokens + excluded.input_tokens, "
            "output_tokens = output_tokens + excluded.output_tokens, "
            "total_tokens = total_tokens + excluded.total_tokens, "
            "cost = cost + excluded.cost, duration_ms = duration_ms + excluded.duration_ms",
            (
                date,
                scope_type,
                scope_id,
                str(row[4]),
                str(row[5]),
                success,
                failed,
                cancelled,
                int(row[8]),
                int(row[9]),
                int(row[10]),
                float(row[11]),
                duration_ms,
            ),
        )

    def _record_daily_for_task(self, connection: sqlite3.Connection, task_id: int) -> None:
        row = connection.execute(
            "SELECT id, status, requester_id, group_id, kind, api_model, started_at, finished_at, "
            "input_tokens, output_tokens, total_tokens, cost FROM drawing_tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is not None:
            self._record_daily(connection, row)

    def create_task(
        self,
        *,
        command_id: str,
        kind: str,
        requester_id: str,
        requester_group_name: str = "",
        requester_qq_name: str = "",
        group_id: str,
        account_id: str,
        scope: str,
        source_message_id: str,
        source_key: str,
        role_names: List[str],
        extra_prompt: str,
        final_prompt: str,
        reference_image: bytes,
        api_model: str,
        api_size: str,
        api_profile_id: str = "",
        max_waiting_tasks: int = 0,
        allow_multiple: bool = False,
        reference_images: Optional[List[bytes]] = None,
    ) -> TaskRecord:
        """查重、并发检查、配额容量、ID 分配、参考图写入与入库在同一事务内完成。"""
        if not command_id or not requester_id or not account_id:
            raise ValueError("指令、发起人和账号不能为空")
        if not source_key:
            raise ValueError("来源消息标识不能为空")
        if not isinstance(reference_image, bytes):
            raise ValueError("参考图数据必须是字节")
        images = list(reference_images) if reference_images is not None else ([reference_image] if reference_image else [])
        if any(not isinstance(image, bytes) for image in images):
            raise ValueError("参考图数据必须是字节")

        now = int(time.time())
        role_names_json = json.dumps(list(role_names), ensure_ascii=False)
        task_dir: Optional[Path] = None
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                duplicate = connection.execute(
                    "SELECT id FROM drawing_tasks WHERE source_key = ?", (source_key,)
                ).fetchone()
                if duplicate is not None:
                    raise DuplicateTaskError(f"该消息已提交过绘图任务: {source_key}")
                active = connection.execute(
                    "SELECT id FROM drawing_tasks WHERE requester_id = ? AND status IN ('queued', 'running')",
                    (requester_id,),
                ).fetchone()
                if active is not None and not allow_multiple:
                    raise ActiveTaskError(f"该用户已有进行中的绘图任务: {int(active[0])}")
                if max_waiting_tasks > 0:
                    queued = int(
                        connection.execute(
                            "SELECT COUNT(*) FROM drawing_tasks WHERE status = 'queued'"
                        ).fetchone()[0]
                    )
                    if queued >= max_waiting_tasks:
                        raise QueueFullError(f"绘图排队已满: {queued}/{max_waiting_tasks}")

                task_id = self._allocate_id(connection)
                task_dir = self._task_dir(task_id)
                reference_paths: List[str] = []
                if images:
                    task_dir.mkdir(parents=True, exist_ok=True)
                    for index, image in enumerate(images):
                        filename = "reference.png" if len(images) == 1 else f"reference-{index + 1}.png"
                        path = task_dir / filename
                        path.write_bytes(image)
                        reference_paths.append(str(path))
                reference_path = reference_paths[0] if reference_paths else ""
                connection.execute(
                    _INSERT_TASK_SQL,
                    (
                        task_id,
                        command_id,
                        kind,
                        requester_id,
                        group_id,
                        account_id,
                        scope,
                        source_message_id,
                        source_key,
                        role_names_json,
                        extra_prompt,
                        final_prompt,
                        reference_path,
                        json.dumps(reference_paths, ensure_ascii=False),
                        api_model,
                        api_size,
                        now,
                        requester_group_name.strip(),
                        requester_qq_name.strip(),
                        api_profile_id,
                        len(role_names),
                        len(reference_paths),
                        len(final_prompt),
                    ),
                )
                connection.executemany(
                    "INSERT OR IGNORE INTO task_roles(task_id, role_name, position, is_reference) "
                    "VALUES (?, ?, ?, 1)",
                    [(task_id, name, index) for index, name in enumerate(role_names)],
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                if task_dir is not None:
                    shutil.rmtree(task_dir, ignore_errors=True)
                raise

        return TaskRecord(
            id=task_id,
            status="queued",
            stage="",
            command_id=command_id,
            kind=kind,
            requester_id=requester_id,
            group_id=group_id,
            account_id=account_id,
            scope=scope,
            source_message_id=source_message_id,
            source_key=source_key,
            role_names=list(role_names),
            extra_prompt=extra_prompt,
            final_prompt=final_prompt,
            reference_path=str(reference_path),
            reference_paths=reference_paths,
            api_model=api_model,
            api_size=api_size,
            quota_counted=False,
            quota_window_start=0,
            group_quota_window_start=0,
            quota_refunded=False,
            attempts=0,
            error="",
            output_path="",
            created_at=now,
            started_at=0,
            finished_at=0,
            requester_group_name=requester_group_name.strip(),
            requester_qq_name=requester_qq_name.strip(),
            api_profile_id=api_profile_id,
            role_count=len(role_names),
            reference_count=len(reference_paths),
            prompt_chars=len(final_prompt),
        )

    def set_quota(self, task_id: int, window_start: int) -> None:
        """记录该任务已计入配额及其时间窗口。"""
        with self._connection() as connection, connection:
            cursor = connection.execute(
                "UPDATE drawing_tasks SET quota_counted = 1, quota_window_start = ? WHERE id = ?",
                (int(window_start), task_id),
            )
        if cursor.rowcount == 0:
            raise TaskNotFoundError(f"绘图任务不存在: {task_id}")

    def set_group_quota(self, task_id: int, window_start: int) -> None:
        """记录该任务已计入群共享额度及其时间窗口。"""
        with self._connection() as connection, connection:
            cursor = connection.execute(
                "UPDATE drawing_tasks SET group_quota_window_start = ? WHERE id = ?",
                (int(window_start), task_id),
            )
        if cursor.rowcount == 0:
            raise TaskNotFoundError(f"绘图任务不存在: {task_id}")

    def set_api_request(self, task_id: int, request: Dict[str, Any]) -> None:
        """记录实际发送给绘图 API 的请求元数据，不包含密钥。"""
        with self._connection() as connection, connection:
            cursor = connection.execute(
                "UPDATE drawing_tasks SET api_request_json = ? WHERE id = ?",
                (json.dumps(request, ensure_ascii=False), task_id),
            )
        if cursor.rowcount == 0:
            raise TaskNotFoundError(f"绘图任务不存在: {task_id}")

    def append_api_attempt(self, task_id: int, attempt: Dict[str, Any]) -> None:
        """追加一次 API 调用记录，并把成功调用的用量写入任务摘要。"""
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT api_attempt_count FROM drawing_tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise TaskNotFoundError(f"绘图任务不存在: {task_id}")
                attempt_no = int(row[0]) + 1
                self._insert_attempt(connection, task_id, attempt_no, attempt)
                usage = _usage_values(
                    attempt.get("response") if isinstance(attempt.get("response"), dict) else {}
                )
                if str(attempt.get("status")) == "succeeded":
                    connection.execute(
                        "UPDATE drawing_tasks SET api_attempt_count = ?, input_tokens = ?, "
                        "output_tokens = ?, total_tokens = ?, cached_tokens = ?, cost = ?, cost_currency = ?, "
                        "error_code = '' WHERE id = ?",
                        (
                            attempt_no,
                            usage["input_tokens"],
                            usage["output_tokens"],
                            usage["total_tokens"],
                            usage["cached_tokens"],
                            usage["cost"],
                            usage["cost_currency"],
                            task_id,
                        ),
                    )
                else:
                    status_code = attempt.get("status_code")
                    connection.execute(
                        "UPDATE drawing_tasks SET api_attempt_count = ?, error_code = ? WHERE id = ?",
                        (attempt_no, str(status_code or ""), task_id),
                    )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def mark_refunded(self, task_id: int) -> None:
        """标记该任务的配额已经退还。"""
        with self._connection() as connection, connection:
            cursor = connection.execute(
                "UPDATE drawing_tasks SET quota_refunded = 1 WHERE id = ?", (task_id,)
            )
        if cursor.rowcount == 0:
            raise TaskNotFoundError(f"绘图任务不存在: {task_id}")

    def claim_next(self) -> Optional[TaskRecord]:
        """按 ID 顺序领取最早排队的任务；没有排队任务时返回 None。"""
        now = int(time.time())
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    f"{_SELECT_TASK_SQL} WHERE status = 'queued' ORDER BY id LIMIT 1"
                ).fetchone()
                if row is None:
                    connection.rollback()
                    return None
                task_id = int(row[0])
                connection.execute(
                    "UPDATE drawing_tasks SET status = 'running', stage = 'preparing', "
                    "started_at = CASE WHEN started_at > 0 THEN started_at ELSE ? END, "
                    "attempts = attempts + 1 WHERE id = ?",
                    (now, task_id),
                )
                record = self._require(connection, task_id)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return record

    def set_stage(self, task_id: int, stage: str) -> None:
        """更新任务当前阶段，供界面展示进度。"""
        with self._connection() as connection, connection:
            cursor = connection.execute(
                "UPDATE drawing_tasks SET stage = ? WHERE id = ?", (stage, task_id)
            )
        if cursor.rowcount == 0:
            raise TaskNotFoundError(f"绘图任务不存在: {task_id}")

    def set_async_task(self, task_id: int, async_task_id: str, status: str) -> None:
        """持久化上游异步任务 ID，随后才能安全重启恢复。"""
        with self._connection() as connection, connection:
            cursor = connection.execute(
                "UPDATE drawing_tasks SET api_async_task_id = ?, api_async_status = ?, "
                "stage = 'waiting_api' WHERE id = ?",
                (async_task_id, status, task_id),
            )
        if cursor.rowcount == 0:
            raise TaskNotFoundError(f"绘图任务不存在: {task_id}")

    def set_async_status(self, task_id: int, status: str) -> None:
        """更新异步任务轮询状态。"""
        with self._connection() as connection, connection:
            connection.execute(
                "UPDATE drawing_tasks SET api_async_status = ? WHERE id = ?", (status, task_id)
            )

    def succeed(
        self, task_id: int, output_path: str, api_response: Optional[Dict[str, Any]] = None
    ) -> None:
        """把任务标记为成功并记录生成图、响应、用量与统计。"""
        response = api_response or {}
        response_json = json.dumps(response, ensure_ascii=False)
        usage = _usage_values(response)
        finished_at = int(time.time())
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT started_at, kind FROM drawing_tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise TaskNotFoundError(f"绘图任务不存在: {task_id}")
                started_at = int(row[0])
                duration_ms = max(0, finished_at - started_at) * 1000 if started_at else 0
                connection.execute(
                    "UPDATE drawing_tasks SET status = 'succeeded', stage = '', output_path = ?, "
                    "finished_at = ?, duration_ms = ?, api_response_json = ?, input_tokens = ?, "
                    "output_tokens = ?, total_tokens = ?, cached_tokens = ?, cost = ?, cost_currency = ?, "
                    "error = '', error_code = '' WHERE id = ?",
                    (
                        output_path,
                        finished_at,
                        duration_ms,
                        response_json,
                        usage["input_tokens"],
                        usage["output_tokens"],
                        usage["total_tokens"],
                        usage["cached_tokens"],
                        usage["cost"],
                        usage["cost_currency"],
                        task_id,
                    ),
                )
                if str(row[1]) != "free":
                    self._apply_role_stats(connection, task_id, finished_at)
                self._record_daily_for_task(connection, task_id)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def fail(self, task_id: int, error: str, error_code: Optional[str] = None) -> TaskRecord:
        """把任务标记为失败、记录耗时和统计，并返回最新记录。"""
        finished_at = int(time.time())
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT started_at FROM drawing_tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise TaskNotFoundError(f"绘图任务不存在: {task_id}")
                started_at = int(row[0])
                duration_ms = max(0, finished_at - started_at) * 1000 if started_at else 0
                assignments = "status = 'failed', stage = '', error = ?, finished_at = ?, duration_ms = ?"
                parameters: List[object] = [error[:_ERROR_LIMIT], finished_at, duration_ms]
                if error_code is not None:
                    assignments += ", error_code = ?"
                    parameters.append(str(error_code))
                parameters.append(task_id)
                cursor = connection.execute(
                    f"UPDATE drawing_tasks SET {assignments} WHERE id = ?",
                    parameters,
                )
                if cursor.rowcount == 0:
                    raise TaskNotFoundError(f"绘图任务不存在: {task_id}")
                self._record_daily_for_task(connection, task_id)
                record = self._require(connection, task_id)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return record

    def note_attempt(self, task_id: int) -> None:
        """记录一次自动重试，便于历史详情展示尝试次数。"""
        with self._connection() as connection, connection:
            connection.execute(
                "UPDATE drawing_tasks SET attempts = attempts + 1 WHERE id = ?", (task_id,)
            )

    def retry(
        self,
        task_id: int,
        api_profile_id: Optional[str] = None,
        api_model: Optional[str] = None,
        api_size: Optional[str] = None,
    ) -> Optional[TaskRecord]:
        """把失败或取消的任务重新放回队列，保留原任务 ID；可切换 API 快照。"""
        assignments = [
            "status = 'queued'",
            "stage = ''",
            "error = ''",
            "output_path = ''",
            "started_at = 0",
            "finished_at = 0",
            "duration_ms = 0",
            "input_tokens = 0",
            "output_tokens = 0",
            "total_tokens = 0",
            "cached_tokens = 0",
            "cost = 0",
            "cost_currency = 'USD'",
            "error_code = ''",
            "api_response_json = '{}'",
            "api_async_task_id = ''",
            "api_async_status = ''",
            "quota_counted = 0",
            "quota_window_start = 0",
            "group_quota_window_start = 0",
            "quota_refunded = 0",
        ]
        parameters: List[object] = []
        if api_profile_id is not None:
            assignments.extend(("api_profile_id = ?", "api_model = ?", "api_size = ?"))
            parameters.extend((api_profile_id, api_model or "", api_size or ""))
        parameters.append(task_id)
        with self._connection() as connection, connection:
            cursor = connection.execute(
                f"UPDATE drawing_tasks SET {', '.join(assignments)} "
                "WHERE id = ? AND status IN ('failed', 'cancelled')",
                parameters,
            )
            if cursor.rowcount == 0:
                return None
            return self._require(connection, task_id)

    def role_draw_counts(self) -> List[Tuple[str, int]]:
        """按角色统计成功绘图任务次数；不包含自由绘画，清理历史后仍保留。"""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT role_name, success_count FROM task_role_stats "
                "WHERE success_count > 0 ORDER BY success_count DESC, role_name"
            ).fetchall()
        return [(str(row[0]), int(row[1])) for row in rows]

    def role_violation_counts(self) -> List[Tuple[str, int]]:
        """统计因图片或提示词不合规而失败的角色次数。"""
        patterns = violation_like_patterns()
        condition = " OR ".join("t.error LIKE ?" for _ in patterns)
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT tr.role_name, COUNT(DISTINCT tr.task_id) "
                "FROM task_roles tr JOIN drawing_tasks t ON t.id = tr.task_id "
                f"WHERE t.status = 'failed' AND ({condition}) "
                "GROUP BY tr.role_name ORDER BY COUNT(DISTINCT tr.task_id) DESC, tr.role_name",
                patterns,
            ).fetchall()
        return [(str(row[0]), int(row[1])) for row in rows]

    def stats_summary(self, days: int = 30) -> Dict[str, Any]:
        """按天、类型、模型和会话汇总运行统计；历史清理后仍保留。"""
        days = max(1, min(int(days), 3650))
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
        with self._connection() as connection:
            totals = connection.execute(
                "SELECT COALESCE(SUM(runs), 0), COALESCE(SUM(succeeded), 0), "
                "COALESCE(SUM(failed), 0), COALESCE(SUM(cancelled), 0), "
                "COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), "
                "COALESCE(SUM(total_tokens), 0), COALESCE(SUM(cost), 0), "
                "COALESCE(SUM(duration_ms), 0) FROM drawing_daily_stats WHERE date >= ?",
                (cutoff,),
            ).fetchone()
            by_day = connection.execute(
                "SELECT date, SUM(runs), SUM(succeeded), SUM(failed), SUM(cancelled), "
                "SUM(input_tokens), SUM(output_tokens), SUM(total_tokens), SUM(cost), SUM(duration_ms) "
                "FROM drawing_daily_stats WHERE date >= ? GROUP BY date ORDER BY date",
                (cutoff,),
            ).fetchall()
            by_kind = connection.execute(
                "SELECT kind, SUM(runs), SUM(succeeded), SUM(failed), SUM(cancelled), "
                "SUM(input_tokens), SUM(output_tokens), SUM(total_tokens), SUM(cost), SUM(duration_ms) "
                "FROM drawing_daily_stats WHERE date >= ? GROUP BY kind ORDER BY runs DESC",
                (cutoff,),
            ).fetchall()
            by_model = connection.execute(
                "SELECT model, SUM(runs), SUM(succeeded), SUM(failed), SUM(cancelled), "
                "SUM(input_tokens), SUM(output_tokens), SUM(total_tokens), SUM(cost), SUM(duration_ms) "
                "FROM drawing_daily_stats WHERE date >= ? GROUP BY model ORDER BY runs DESC",
                (cutoff,),
            ).fetchall()
            by_scope = connection.execute(
                "SELECT scope_type, scope_id, SUM(runs), SUM(succeeded), SUM(failed), SUM(cancelled), "
                "SUM(total_tokens), SUM(cost), SUM(duration_ms) "
                "FROM drawing_daily_stats WHERE date >= ? GROUP BY scope_type, scope_id ORDER BY runs DESC",
                (cutoff,),
            ).fetchall()

        def row_payload(row: Sequence[object]) -> Dict[str, Any]:
            return {
                "key": str(row[0]),
                "runs": int(row[1]),
                "succeeded": int(row[2]),
                "failed": int(row[3]),
                "cancelled": int(row[4]),
                "input_tokens": int(row[5]),
                "output_tokens": int(row[6]),
                "total_tokens": int(row[7]),
                "cost": float(row[8]),
                "duration_ms": int(row[9]),
            }

        return {
            "days": days,
            "totals": {
                "runs": int(totals[0]) if totals else 0,
                "succeeded": int(totals[1]) if totals else 0,
                "failed": int(totals[2]) if totals else 0,
                "cancelled": int(totals[3]) if totals else 0,
                "input_tokens": int(totals[4]) if totals else 0,
                "output_tokens": int(totals[5]) if totals else 0,
                "total_tokens": int(totals[6]) if totals else 0,
                "cost": float(totals[7]) if totals else 0.0,
                "duration_ms": int(totals[8]) if totals else 0,
            },
            "by_day": [
                {"date": row[0], "runs": int(row[1]), "succeeded": int(row[2]), "failed": int(row[3]),
                 "cancelled": int(row[4]), "input_tokens": int(row[5]), "output_tokens": int(row[6]),
                 "total_tokens": int(row[7]), "cost": float(row[8]), "duration_ms": int(row[9])}
                for row in by_day
            ],
            "by_kind": [row_payload(row) for row in by_kind],
            "by_model": [row_payload(row) for row in by_model],
            "by_scope": [
                {
                    "scope_type": str(row[0]),
                    "scope_id": str(row[1]),
                    "runs": int(row[2]),
                    "succeeded": int(row[3]),
                    "failed": int(row[4]),
                    "cancelled": int(row[5]),
                    "total_tokens": int(row[6]),
                    "cost": float(row[7]),
                    "duration_ms": int(row[8]),
                }
                for row in by_scope
            ],
        }

    def cancel(self, task_id: int) -> Optional[TaskRecord]:
        """取消排队中的任务；任务不存在或已在运行/结束时返回 None。"""
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    "UPDATE drawing_tasks SET status = 'cancelled', stage = '', finished_at = ? "
                    "WHERE id = ? AND status = 'queued'",
                    (int(time.time()), task_id),
                )
                if cursor.rowcount == 0:
                    connection.rollback()
                    return None
                self._record_daily_for_task(connection, task_id)
                record = self._require(connection, task_id)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return record

    def recover_running(self) -> List[TaskRecord]:
        """恢复上次进程遗留任务；有异步任务 ID 的重新排队轮询，其余标记失败。"""
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                rows = connection.execute(
                    f"{_SELECT_TASK_SQL} WHERE status = 'running' ORDER BY id"
                ).fetchall()
                if not rows:
                    connection.rollback()
                    return []
                resumable = [int(row[0]) for row in rows if str(row[46])]
                failed = [int(row[0]) for row in rows if not str(row[46])]
                for task_id in resumable:
                    connection.execute(
                        "UPDATE drawing_tasks SET status = 'queued', stage = 'recovering', "
                        "error = '', error_code = '', finished_at = 0 WHERE id = ?",
                        (task_id,),
                    )
                if failed:
                    finished_at = int(time.time())
                    connection.executemany(
                        "UPDATE drawing_tasks SET status = 'failed', stage = '', error = ?, "
                        "finished_at = ?, duration_ms = CASE WHEN started_at > 0 "
                        "THEN (? - started_at) * 1000 ELSE 0 END, error_code = 'interrupted' "
                        "WHERE id = ?",
                        [(INTERRUPTED_ERROR, finished_at, finished_at, task_id) for task_id in failed],
                    )
                    for task_id in failed:
                        self._record_daily_for_task(connection, task_id)
                records = [self._require(connection, task_id) for task_id in failed]
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return records

    def get(self, task_id: int) -> Optional[TaskRecord]:
        """读取单个任务，不存在时返回 None。"""
        with self._connection() as connection:
            return self._load(connection, task_id)

    def list_current(self, limit: int = 100) -> List[TaskRecord]:
        """读取排队中和运行中的任务，按 ID 升序。"""
        with self._connection() as connection:
            rows = connection.execute(
                f"{_SELECT_TASK_SUMMARY_SQL} WHERE status IN ('queued', 'running') ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_to_record(row) for row in rows]

    def list_history(
        self, page: int = 1, page_size: int = 20, status: str = "", query: str = ""
    ) -> Tuple[List[TaskRecord], int]:
        """分页读取终态任务，可按状态和关键词筛选。"""
        if page < 1:
            raise ValueError("页码从 1 开始")
        if page_size < 1:
            raise ValueError("每页数量至少为 1")
        if status and status not in TERMINAL_STATUSES:
            return [], 0

        clauses = ["status IN ('succeeded', 'failed', 'cancelled')"]
        parameters: List[object] = []
        if status:
            clauses.append("status = ?")
            parameters.append(status)
        if query:
            normalized = query.strip()
            if normalized.startswith("#"):
                normalized = normalized[1:]
            if normalized.isdigit():
                clauses.append("(CAST(id AS TEXT) = ? OR requester_id = ?)")
                parameters.extend([normalized, normalized])
            else:
                pattern = f"%{_escape_like(normalized)}%"
                clauses.append(
                    "(requester_id LIKE ? ESCAPE '\\' "
                    "OR requester_group_name LIKE ? ESCAPE '\\' OR requester_qq_name LIKE ? ESCAPE '\\' "
                    "OR role_names_json LIKE ? ESCAPE '\\' OR command_id LIKE ? ESCAPE '\\')"
                )
                parameters.extend([pattern] * 5)
        where = " AND ".join(clauses)
        with self._connection() as connection:
            total = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM drawing_tasks WHERE {where}", parameters
                ).fetchone()[0]
            )
            rows = connection.execute(
                f"{_SELECT_TASK_SUMMARY_SQL} WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*parameters, page_size, (page - 1) * page_size],
            ).fetchall()
        return [_row_to_record(row) for row in rows], total

    def queue_position(self, task_id: int) -> int:
        """返回该任务前面还有多少排队任务；不是排队状态时返回 0。"""
        with self._connection() as connection:
            record = self._load(connection, task_id)
            if record is None or record.status != "queued":
                return 0
            row = connection.execute(
                "SELECT COUNT(*) FROM drawing_tasks WHERE status = 'queued' AND id < ?", (task_id,)
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def count_queued(self) -> int:
        """统计排队中的任务数量，不包含运行中的任务。"""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM drawing_tasks WHERE status = 'queued'"
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def delete_tasks(self, task_ids: Sequence[int]) -> int:
        """删除终态任务及其文件，返回实际删除数量；排队和运行中的任务会跳过。"""
        files: List[Tuple[int, str, List[str], str]] = []
        deleted: List[int] = []
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                for task_id in dict.fromkeys(int(task_id) for task_id in task_ids):
                    row = connection.execute(
                        "SELECT status FROM drawing_tasks WHERE id = ?", (task_id,)
                    ).fetchone()
                    if row is None or str(row[0]) not in TERMINAL_STATUSES:
                        continue
                    file_record = self._file_record(connection, task_id)
                    if file_record is not None:
                        files.append(file_record)
                    connection.execute("DELETE FROM drawing_tasks WHERE id = ?", (task_id,))
                    deleted.append(task_id)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        for task_id, reference_path, reference_paths, output_path in files:
            try:
                self._remove_paths(task_id, reference_path, reference_paths, output_path)
            except OSError:
                # 数据库记录已经删除；残留文件不应让整批删除报告失败。
                pass
        return len(deleted)

    def purge_history(self, days: int) -> int:
        """删除 finished_at 早于 now-days 的终态任务及其文件，返回删除数量。"""
        if days <= 0:
            return 0
        cutoff = int(time.time()) - days * 86400
        files: List[Tuple[int, str, List[str], str]] = []
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                rows = connection.execute(
                    "SELECT id, reference_path, reference_paths_json, output_path FROM drawing_tasks "
                    "WHERE status IN ('succeeded', 'failed', 'cancelled') AND finished_at < ?",
                    (cutoff,),
                ).fetchall()
                for row in rows:
                    files.append(
                        (
                            int(row[0]),
                            str(row[1]),
                            list(self._json_list(row[2])),
                            str(row[3]),
                        )
                    )
                if files:
                    connection.executemany(
                        "DELETE FROM drawing_tasks WHERE id = ?", [(item[0],) for item in files]
                    )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        for task_id, reference_path, reference_paths, output_path in files:
            self._remove_paths(task_id, reference_path, reference_paths, output_path)
        return len(files)

    def purge_images(self, days: int) -> int:
        """清理过期任务的参考图和生成图，保留任务元数据、统计和 API 记录。"""
        if days <= 0:
            return 0
        cutoff = int(time.time()) - days * 86400
        rows: List[Tuple[int, str, List[str], str]] = []
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                found = connection.execute(
                    "SELECT id, reference_path, reference_paths_json, output_path FROM drawing_tasks "
                    "WHERE status IN ('succeeded', 'failed', 'cancelled') AND finished_at < ? "
                    "AND (output_path != '' OR reference_path != '' OR "
                    "(reference_paths_json != '' AND reference_paths_json != '[]'))",
                    (cutoff,),
                ).fetchall()
                rows = [
                    (
                        int(row[0]),
                        str(row[1]),
                        [
                            str(path)
                            for path in (_decode_list(row[2]) or [])
                        ],
                        str(row[3]),
                    )
                    for row in found
                ]
                if rows:
                    connection.execute(
                        "UPDATE drawing_tasks SET output_path = '', reference_path = '', "
                        "reference_paths_json = '[]' WHERE status IN "
                        "('succeeded', 'failed', 'cancelled') AND finished_at < ? AND "
                        "(output_path != '' OR reference_path != '' OR "
                        "(reference_paths_json != '' AND reference_paths_json != '[]'))",
                        (cutoff,),
                    )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        for task_id, reference_path, reference_paths, output_path in rows:
            self._remove_paths(task_id, reference_path, reference_paths, output_path)
        return len(rows)

    def purge_outputs(self, days: int) -> int:
        """兼容旧调用：清理过期任务的全部图片。"""
        return self.purge_images(days)
