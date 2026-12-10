"""视频任务的持久队列与历史。"""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

import json
import shutil
import sqlite3
import time


VIDEO_SCHEMA_VERSION = 1
INTERRUPTED_ERROR = "插件重启导致视频任务中断"
_VIDEO_SCHEMA = """
CREATE TABLE IF NOT EXISTS video_task_sequence (
    name TEXT PRIMARY KEY,
    next_id INTEGER NOT NULL
);
INSERT OR IGNORE INTO video_task_sequence(name, next_id) VALUES ('video', 1);
CREATE TABLE IF NOT EXISTS video_tasks (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT '',
    command_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'text_to_video',
    source_gif INTEGER NOT NULL DEFAULT 0,
    source_gif_width INTEGER NOT NULL DEFAULT 0,
    source_gif_height INTEGER NOT NULL DEFAULT 0,
    source_gif_duration_ms INTEGER NOT NULL DEFAULT 0,
    source_gif_fps REAL NOT NULL DEFAULT 0,
    requester_id TEXT NOT NULL,
    requester_group_name TEXT NOT NULL DEFAULT '',
    requester_qq_name TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    source_message_id TEXT NOT NULL DEFAULT '',
    source_key TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '',
    final_prompt TEXT NOT NULL DEFAULT '',
    role_names_json TEXT NOT NULL DEFAULT '[]',
    api_profile_id TEXT NOT NULL DEFAULT '',
    api_model TEXT NOT NULL DEFAULT '',
    resolution TEXT NOT NULL DEFAULT '',
    aspect_ratio TEXT NOT NULL DEFAULT '',
    seconds REAL NOT NULL DEFAULT 0,
    image_count INTEGER NOT NULL DEFAULT 0,
    video_count INTEGER NOT NULL DEFAULT 0,
    reference_paths_json TEXT NOT NULL DEFAULT '[]',
    api_async_task_id TEXT NOT NULL DEFAULT '',
    api_async_status TEXT NOT NULL DEFAULT '',
    poll_count INTEGER NOT NULL DEFAULT 0,
    api_request_json TEXT NOT NULL DEFAULT '{}',
    api_response_json TEXT NOT NULL DEFAULT '{}',
    api_attempts_json TEXT NOT NULL DEFAULT '[]',
    output_path TEXT NOT NULL DEFAULT '',
    thumbnail_path TEXT NOT NULL DEFAULT '',
    output_meta_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    quota_counted INTEGER NOT NULL DEFAULT 0,
    quota_refunded INTEGER NOT NULL DEFAULT 0,
    group_quota_window_start INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    started_at INTEGER NOT NULL DEFAULT 0,
    finished_at INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS video_task_requester_status ON video_tasks(requester_id, status);
CREATE INDEX IF NOT EXISTS video_task_queue_order ON video_tasks(status, id);
CREATE INDEX IF NOT EXISTS video_task_history ON video_tasks(status, finished_at);
"""


class VideoTaskError(RuntimeError):
    pass


class VideoTaskNotFound(VideoTaskError):
    pass


class VideoActiveTaskError(VideoTaskError):
    pass


class VideoQueueFullError(VideoTaskError):
    pass


@dataclass
class VideoTaskRecord:
    id: int
    status: str
    stage: str
    command_id: str
    mode: str
    source_gif: bool
    source_gif_width: int
    source_gif_height: int
    source_gif_duration_ms: int
    source_gif_fps: float
    requester_id: str
    requester_group_name: str
    requester_qq_name: str
    group_id: str
    account_id: str
    scope: str
    source_message_id: str
    source_key: str
    prompt: str
    final_prompt: str
    role_names: List[str]
    api_profile_id: str
    api_model: str
    resolution: str
    aspect_ratio: str
    seconds: float
    image_count: int
    video_count: int
    reference_paths: List[str]
    api_async_task_id: str
    api_async_status: str
    poll_count: int
    api_request: Dict[str, Any]
    api_response: Dict[str, Any]
    api_attempts: List[Dict[str, Any]]
    output_path: str
    thumbnail_path: str
    output_meta: Dict[str, Any]
    error: str
    attempts: int
    quota_counted: bool
    quota_refunded: bool
    group_quota_window_start: int
    created_at: int
    started_at: int
    finished_at: int
    duration_ms: int


def _json(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else default
    except (TypeError, ValueError):
        return default


def _record(row: sqlite3.Row) -> VideoTaskRecord:
    return VideoTaskRecord(
        id=int(row["id"]), status=row["status"], stage=row["stage"], command_id=row["command_id"],
        mode=row["mode"], source_gif=bool(row["source_gif"]),
        source_gif_width=int(row["source_gif_width"]), source_gif_height=int(row["source_gif_height"]),
        source_gif_duration_ms=int(row["source_gif_duration_ms"]), source_gif_fps=float(row["source_gif_fps"]),
        requester_id=row["requester_id"], requester_group_name=row["requester_group_name"],
        requester_qq_name=row["requester_qq_name"], group_id=row["group_id"], account_id=row["account_id"],
        scope=row["scope"], source_message_id=row["source_message_id"], source_key=row["source_key"],
        prompt=row["prompt"], final_prompt=row["final_prompt"], role_names=_json(row["role_names_json"], []),
        api_profile_id=row["api_profile_id"], api_model=row["api_model"], resolution=row["resolution"],
        aspect_ratio=row["aspect_ratio"], seconds=float(row["seconds"]), image_count=int(row["image_count"]),
        video_count=int(row["video_count"]), reference_paths=_json(row["reference_paths_json"], []),
        api_async_task_id=row["api_async_task_id"], api_async_status=row["api_async_status"],
        poll_count=int(row["poll_count"]), api_request=_json(row["api_request_json"], {}),
        api_response=_json(row["api_response_json"], {}), api_attempts=_json(row["api_attempts_json"], []),
        output_path=row["output_path"], thumbnail_path=row["thumbnail_path"],
        output_meta=_json(row["output_meta_json"], {}), error=row["error"], attempts=int(row["attempts"]),
        quota_counted=bool(row["quota_counted"]), quota_refunded=bool(row["quota_refunded"]),
        group_quota_window_start=int(row["group_quota_window_start"]), created_at=int(row["created_at"]),
        started_at=int(row["started_at"]), finished_at=int(row["finished_at"]), duration_ms=int(row["duration_ms"]),
    )


class VideoTaskStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.database_path = self.data_dir / "video_tasks.sqlite3"
        self.tasks_dir = self.data_dir / "video_tasks"
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(_VIDEO_SCHEMA)
            columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(video_tasks)")}
            additions = {
                "source_gif": "INTEGER NOT NULL DEFAULT 0",
                "source_gif_width": "INTEGER NOT NULL DEFAULT 0",
                "source_gif_height": "INTEGER NOT NULL DEFAULT 0",
                "source_gif_duration_ms": "INTEGER NOT NULL DEFAULT 0",
                "source_gif_fps": "REAL NOT NULL DEFAULT 0",
            }
            for column, definition in additions.items():
                if column not in columns:
                    connection.execute(f"ALTER TABLE video_tasks ADD COLUMN {column} {definition}")
            connection.commit()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
        finally:
            connection.close()

    def _allocate_id(self, connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT next_id FROM video_task_sequence WHERE name='video'").fetchone()
        if row is None:
            raise VideoTaskError("视频任务序号记录缺失")
        next_id = int(row[0])
        connection.execute("UPDATE video_task_sequence SET next_id=? WHERE name='video'", (next_id + 1,))
        return next_id

    def _task_dir(self, task_id: int) -> Path:
        return self.tasks_dir / str(task_id)

    def create(
        self, *, command_id: str, mode: str, requester_id: str, requester_group_name: str,
        requester_qq_name: str, group_id: str, account_id: str, scope: str,
        source_message_id: str, source_key: str, prompt: str, final_prompt: str,
        role_names: List[str], api_profile_id: str, api_model: str, resolution: str,
        aspect_ratio: str, seconds: float, images: List[bytes], videos: List[bytes],
        source_gif: bool = False, source_gif_width: int = 0, source_gif_height: int = 0,
        source_gif_duration_ms: int = 0, source_gif_fps: float = 0,
        max_waiting: int = 0, allow_multiple: bool = False,
    ) -> VideoTaskRecord:
        if not command_id or not requester_id or not account_id or not source_key:
            raise ValueError("视频任务缺少必要字段")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                duplicate = connection.execute("SELECT id FROM video_tasks WHERE source_key=?", (source_key,)).fetchone()
                if duplicate is not None:
                    raise VideoTaskError("该消息已提交过视频任务")
                active = connection.execute(
                    "SELECT id FROM video_tasks WHERE requester_id=? AND status IN ('queued','running') LIMIT 1",
                    (requester_id,),
                ).fetchone()
                if active is not None and not allow_multiple:
                    raise VideoActiveTaskError("已有进行中的视频任务")
                if max_waiting > 0:
                    queued = connection.execute("SELECT COUNT(*) FROM video_tasks WHERE status='queued'").fetchone()[0]
                    if queued >= max_waiting:
                        raise VideoQueueFullError("视频任务排队已满")
                task_id = self._allocate_id(connection)
                task_dir = self._task_dir(task_id)
                task_dir.mkdir(parents=True, exist_ok=True)
                paths: List[str] = []
                for index, data in enumerate(images):
                    path = task_dir / f"image-{index + 1}.bin"
                    path.write_bytes(data)
                    paths.append(str(path))
                for index, data in enumerate(videos):
                    path = task_dir / f"video-{index + 1}.bin"
                    path.write_bytes(data)
                    paths.append(str(path))
                now = int(time.time())
                connection.execute(
                    """INSERT INTO video_tasks
                    (id,status,stage,command_id,mode,source_gif,source_gif_width,source_gif_height,source_gif_duration_ms,
                    source_gif_fps,requester_id,requester_group_name,requester_qq_name,group_id,
                    account_id,scope,source_message_id,source_key,prompt,final_prompt,role_names_json,api_profile_id,
                    api_model,resolution,aspect_ratio,seconds,image_count,video_count,reference_paths_json,created_at)
                    VALUES (?, 'queued','',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (task_id, command_id, mode, 1 if source_gif else 0, source_gif_width, source_gif_height,
                     source_gif_duration_ms, source_gif_fps, requester_id,
                     requester_group_name, requester_qq_name, group_id,
                     account_id, scope, source_message_id, source_key, prompt, final_prompt,
                     json.dumps(role_names, ensure_ascii=False), api_profile_id, api_model, resolution,
                     aspect_ratio, seconds, len(images), len(videos), json.dumps(paths), now),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                shutil.rmtree(task_dir, ignore_errors=True) if "task_dir" in locals() else None
                raise
        return self.get(task_id)

    def get(self, task_id: int) -> VideoTaskRecord:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM video_tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise VideoTaskNotFound(f"视频任务不存在: {task_id}")
        return _record(row)

    def list_current(self) -> List[VideoTaskRecord]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM video_tasks WHERE status IN ('queued','running') ORDER BY id"
            ).fetchall()
        return [_record(row) for row in rows]

    def list_history(self, page: int = 1, page_size: int = 20, query: str = "", status: str = "") -> tuple[List[VideoTaskRecord], int]:
        where = ["status IN ('succeeded','failed','cancelled')"]
        params: List[Any] = []
        if status:
            where.append("status=?")
            params.append(status)
        if query:
            like = f"%{query}%"
            where.append("(CAST(id AS TEXT)=? OR requester_id=? OR requester_qq_name LIKE ? OR prompt LIKE ?)")
            params.extend([query, query, like, like])
        clause = " AND ".join(where)
        with self._connection() as connection:
            total = int(connection.execute(f"SELECT COUNT(*) FROM video_tasks WHERE {clause}", params).fetchone()[0])
            rows = connection.execute(
                f"SELECT * FROM video_tasks WHERE {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, page_size, max(0, page - 1) * page_size),
            ).fetchall()
        return [_record(row) for row in rows], total

    def claim_next(self) -> Optional[VideoTaskRecord]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT id FROM video_tasks WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if row is None:
                connection.commit()
                return None
            task_id = int(row[0])
            connection.execute(
                "UPDATE video_tasks SET status='running',stage='submitting',started_at=?,attempts=attempts+1 WHERE id=?",
                (int(time.time()), task_id),
            )
            connection.commit()
        return self.get(task_id)

    def set_stage(self, task_id: int, stage: str) -> None:
        with self._connection() as connection, connection:
            connection.execute("UPDATE video_tasks SET stage=? WHERE id=?", (stage, task_id))

    def set_aspect_ratio(self, task_id: int, aspect_ratio: str) -> None:
        with self._connection() as connection, connection:
            connection.execute("UPDATE video_tasks SET aspect_ratio=? WHERE id=?", (aspect_ratio, task_id))

    def set_async(self, task_id: int, async_id: str, status: str) -> None:
        with self._connection() as connection, connection:
            connection.execute(
                "UPDATE video_tasks SET api_async_task_id=?,api_async_status=?,stage='polling' WHERE id=?",
                (async_id, status, task_id),
            )

    def note_poll(self, task_id: int, response: Dict[str, Any], status: str) -> None:
        with self._connection() as connection, connection:
            row = connection.execute("SELECT poll_count,api_attempts_json FROM video_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise VideoTaskNotFound(f"视频任务不存在: {task_id}")
            attempts = _json(row["api_attempts_json"], [])
            attempts.append({"at": int(time.time()), "action": "poll", "status": status, "response": response})
            connection.execute(
                "UPDATE video_tasks SET poll_count=?,api_async_status=?,api_response_json=?,api_attempts_json=? WHERE id=?",
                (int(row["poll_count"]) + 1, status, json.dumps(response, ensure_ascii=False),
                 json.dumps(attempts, ensure_ascii=False), task_id),
            )

    def succeed(self, task_id: int, output_path: str, thumbnail_path: str, meta: Dict[str, Any], response: Dict[str, Any]) -> VideoTaskRecord:
        now = int(time.time())
        with self._connection() as connection, connection:
            row = connection.execute("SELECT started_at FROM video_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise VideoTaskNotFound(f"视频任务不存在: {task_id}")
            duration_ms = max(0, now - int(row["started_at"])) * 1000 if row["started_at"] else 0
            connection.execute(
                """UPDATE video_tasks SET status='succeeded',stage='',output_path=?,thumbnail_path=?,
                output_meta_json=?,api_response_json=?,api_async_status='completed',finished_at=?,duration_ms=?,error='' WHERE id=?""",
                (output_path, thumbnail_path, json.dumps(meta, ensure_ascii=False),
                 json.dumps(response, ensure_ascii=False), now, duration_ms, task_id),
            )
        return self.get(task_id)

    def fail(self, task_id: int, error: str) -> VideoTaskRecord:
        now = int(time.time())
        with self._connection() as connection, connection:
            row = connection.execute("SELECT started_at FROM video_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise VideoTaskNotFound(f"视频任务不存在: {task_id}")
            duration_ms = max(0, now - int(row["started_at"])) * 1000 if row["started_at"] else 0
            connection.execute(
                "UPDATE video_tasks SET status='failed',stage='',error=?,finished_at=?,duration_ms=? WHERE id=?",
                (error[:4000], now, duration_ms, task_id),
            )
        return self.get(task_id)

    def cancel(self, task_id: int) -> Optional[VideoTaskRecord]:
        with self._connection() as connection:
            connection.execute(
                "UPDATE video_tasks SET status='cancelled',stage='',error='用户取消',finished_at=? WHERE id=? AND status='queued'",
                (int(time.time()), task_id),
            )
            connection.commit()
            row = connection.execute("SELECT * FROM video_tasks WHERE id=?", (task_id,)).fetchone()
        return _record(row) if row is not None else None

    def recover_running(self) -> List[VideoTaskRecord]:
        """重启后恢复已提交上游的视频任务，未提交的标记失败。"""
        with self._connection() as connection, connection:
            rows = connection.execute(
                "SELECT id,api_async_task_id FROM video_tasks WHERE status='running'"
            ).fetchall()
            resumable = [int(row["id"]) for row in rows if str(row["api_async_task_id"]).strip()]
            failed = [int(row["id"]) for row in rows if not str(row["api_async_task_id"]).strip()]
            if resumable:
                connection.executemany(
                    "UPDATE video_tasks SET status='queued',stage='polling',started_at=0,finished_at=0,error='' WHERE id=?",
                    [(task_id,) for task_id in resumable],
                )
            if failed:
                connection.executemany(
                    "UPDATE video_tasks SET status='failed',stage='',error=?,finished_at=? WHERE id=?",
                    [(INTERRUPTED_ERROR, int(time.time()), task_id) for task_id in failed],
                )
        return [self.get(task_id) for task_id in failed]

    def count_queued(self) -> int:
        with self._connection() as connection:
            return int(connection.execute("SELECT COUNT(*) FROM video_tasks WHERE status='queued'").fetchone()[0])

    def queue_position(self, task_id: int) -> int:
        with self._connection() as connection:
            row = connection.execute("SELECT status FROM video_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None or row["status"] != "queued":
                return 0
            return int(connection.execute(
                "SELECT COUNT(*) FROM video_tasks WHERE status='queued' AND id<?", (task_id,)
            ).fetchone()[0])

    def purge_outputs(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = int(time.time()) - days * 86400
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT id,reference_paths_json,output_path,thumbnail_path FROM video_tasks "
                "WHERE finished_at>0 AND finished_at<? AND (output_path!='' OR reference_paths_json!='[]')",
                (cutoff,),
            ).fetchall()
            for row in rows:
                paths = _json(row["reference_paths_json"], []) + [row["output_path"], row["thumbnail_path"]]
                for value in paths:
                    if value:
                        Path(value).unlink(missing_ok=True)
                connection.execute(
                    "UPDATE video_tasks SET reference_paths_json='[]',output_path='',thumbnail_path='' WHERE id=?",
                    (row["id"],),
                )
            connection.commit()
        return len(rows)
