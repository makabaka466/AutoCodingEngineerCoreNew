"""API 独立队列：先事务落盘再确认接收；领取后中断的操作不自动重放。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


class ApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        self.status = status
        self.detail = detail
        super().__init__(detail)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class QueueStore:
    """短事务单连接；不在模型运行期间持有 SQLite 写锁。"""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "api" / "queue.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS api_tasks (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, workflow TEXT NOT NULL,
                    project_id TEXT NOT NULL, workspace TEXT NOT NULL,
                    knowledge_project TEXT, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES api_tasks(id),
                    owner TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    operation TEXT NOT NULL, payload TEXT NOT NULL,
                    status TEXT NOT NULL, error TEXT, progress TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(owner, key)
                );
                CREATE INDEX IF NOT EXISTS jobs_task ON jobs(task_id);
                CREATE TABLE IF NOT EXISTS job_key_aliases (
                    owner TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    job_id TEXT NOT NULL REFERENCES jobs(id), PRIMARY KEY(owner, key)
                );
                CREATE TABLE IF NOT EXISTS service_state (
                    name TEXT PRIMARY KEY, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_bindings (
                    task_id TEXT PRIMARY KEY REFERENCES api_tasks(id),
                    session_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS api_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES api_tasks(id),
                    job_id TEXT NOT NULL REFERENCES jobs(id),
                    kind TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS api_events_task ON api_events(task_id, id);
            """)

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def enqueue(
        self, *, owner: str, key: str, operation: str, payload: dict,
        task: dict | None = None, task_id: str | None = None,
        request_running_finish: Callable[[], None] | None = None,
    ) -> dict:
        intent = json.dumps([operation, task_id, payload], sort_keys=True, ensure_ascii=False)
        fingerprint = hashlib.sha256(intent.encode()).hexdigest()
        with self.transaction() as db:
            old, saved_fingerprint = self._by_key(db, owner, key)
            if old:
                if saved_fingerprint != fingerprint:
                    raise ApiError(409, "此幂等键已用于另一操作，请使用新键")
                return self.public_job(dict(old))
            if task is not None:
                task_id = task_id or str(uuid4())
                existing = db.execute(
                    "SELECT * FROM api_tasks WHERE id=?", (task_id,)
                ).fetchone()
                if existing:
                    if operation != "remediate" or any(
                        existing[field] != value for field, value in {
                            "owner": owner, "workflow": task["workflow"],
                            "project_id": task["project_id"], "workspace": task["workspace"],
                            "knowledge_project": task.get("knowledge_project"),
                        }.items()
                    ):
                        raise ApiError(409, "异常处理任务身份或项目配置不一致")
                    prior = db.execute(
                        "SELECT * FROM jobs WHERE task_id=? AND operation='remediate' "
                        "ORDER BY rowid DESC LIMIT 1", (task_id,)
                    ).fetchone()
                    if prior and prior["status"] != "failed":
                        if json.loads(prior["payload"]) != payload:
                            raise ApiError(409, "同一诊断轮次已有基于另一版本的异常处理任务")
                        db.execute(
                            "INSERT INTO job_key_aliases(owner, key, fingerprint, job_id) "
                            "VALUES (?, ?, ?, ?)", (owner, key, fingerprint, prior["id"]),
                        )
                        return self.public_job(dict(prior))
                else:
                    db.execute(
                        "INSERT INTO api_tasks VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (task_id, owner, task["workflow"], task["project_id"],
                         task["workspace"], task.get("knowledge_project"), now()),
                    )
            else:
                self._task(db, task_id, owner)
                latest = db.execute(
                    "SELECT * FROM jobs WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if request_running_finish is not None:
                    # 与领取、完成及启动下一项操作互斥。过期按钮不能中断其他轮次。
                    if (not latest or latest["id"] != payload["job_id"]
                            or latest["status"] != "running"
                            or latest["operation"] not in {"start", "message", "resume"}):
                        raise ApiError(409, "当前调查操作已变化，请刷新任务")
                    request_running_finish()
                    db.execute(
                        "INSERT INTO job_key_aliases(owner,key,fingerprint,job_id) VALUES(?,?,?,?)",
                        (owner, key, fingerprint, latest["id"]),
                    )
                    self._event(db, task_id, latest["id"], "finish_trace_requested",
                                {"cycle_number": payload["cycle_number"]})
                    return self.public_job(dict(latest))
                if latest and latest["status"] in {"queued", "running"}:
                    raise ApiError(409, "此任务已有待执行或运行中的操作")
                if latest and latest["status"] == "recovery_required" and operation not in {
                    "resume", "finish_trace",
                }:
                    raise ApiError(409, "上次操作中断，请先显式恢复")
            job_id = str(uuid4())
            stamp = now()
            db.execute(
                "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', NULL, NULL, ?, ?)",
                (job_id, task_id, owner, key, fingerprint, operation,
                 json.dumps(payload, ensure_ascii=False), stamp, stamp),
            )
            self._event(db, task_id, job_id, "job_queued", {"status": "queued"})
            return self.public_job(dict(db.execute(
                "SELECT * FROM jobs WHERE id=?", (job_id,)
            ).fetchone()))

    def replay(self, owner: str, key: str, operation: str, task_id: str, payload: dict):
        """在读取已变化的领域版本之前处理重试，避免把合法重试误判为过期输入。"""
        with closing(self.connect()) as db:
            old, saved_fingerprint = self._by_key(db, owner, key)
        if old is None:
            return None
        intent = json.dumps([operation, task_id, payload], sort_keys=True, ensure_ascii=False)
        if saved_fingerprint != hashlib.sha256(intent.encode()).hexdigest():
            raise ApiError(409, "此幂等键已用于另一操作，请使用新键")
        return self.public_job(dict(old))

    @staticmethod
    def _by_key(db, owner: str, key: str):
        row = db.execute(
            "SELECT * FROM jobs WHERE owner=? AND key=?", (owner, key)
        ).fetchone()
        if row:
            return row, row["fingerprint"]
        alias = db.execute(
            "SELECT job_id, fingerprint FROM job_key_aliases WHERE owner=? AND key=?",
            (owner, key),
        ).fetchone()
        if alias:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (alias["job_id"],)).fetchone()
            return row, alias["fingerprint"]
        return None, None

    @staticmethod
    def _task(db, task_id: str | None, owner: str) -> dict:
        row = db.execute(
            "SELECT * FROM api_tasks WHERE id=? AND owner=?", (task_id, owner)
        ).fetchone()
        if not row:
            raise ApiError(404, "任务不存在")
        return dict(row)

    def task(self, task_id: str, owner: str) -> dict:
        with closing(self.connect()) as db:
            return self._task(db, task_id, owner)

    def domain_id(self, task_id: str) -> str:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT session_id FROM task_bindings WHERE task_id=?", (task_id,)
            ).fetchone()
        return row[0] if row else task_id

    def bind_domain(self, task_id: str, session_id: str) -> None:
        if task_id == session_id:
            return
        with self.transaction() as db:
            current = db.execute(
                "SELECT session_id FROM task_bindings WHERE task_id=?", (task_id,)
            ).fetchone()
            if current and current[0] != session_id:
                raise ApiError(409, "异常处理关联的会话已变化")
            db.execute(
                "INSERT OR IGNORE INTO task_bindings(task_id, session_id) VALUES (?, ?)",
                (task_id, session_id),
            )

    def job(self, job_id: str, owner: str) -> dict:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE id=? AND owner=?", (job_id, owner)
            ).fetchone()
        if not row:
            raise ApiError(404, "操作不存在")
        return self.public_job(dict(row))

    def latest_job(self, task_id: str) -> dict:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (task_id,)
            ).fetchone()
        return self.public_job(dict(row))

    def original_operation(self, task_id: str) -> tuple[str, dict]:
        """取最近一次建任务意图；失败后重新选方案不能恢复到旧编号。"""
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT operation, payload FROM jobs WHERE task_id=? "
                "AND operation IN ('start', 'remediate') ORDER BY rowid DESC LIMIT 1", (task_id,)
            ).fetchone()
        if row is None:
            raise ApiError(409, "没有可恢复的初始操作")
        return row["operation"], json.loads(row["payload"])

    def claim(self) -> dict | None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE status='queued' ORDER BY rowid LIMIT 1"
            ).fetchone()
            if not row:
                return None
            db.execute(
                "UPDATE jobs SET status='running', updated_at=? WHERE id=?", (now(), row["id"])
            )
            self._event(db, row["task_id"], row["id"], "job_started", {"status": "running"})
            job = dict(row)
            job["payload"] = json.loads(job["payload"])
            job["task"] = self._task(db, job["task_id"], job["owner"])
            return job

    def running(self) -> list[dict]:
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT id, task_id, owner, operation FROM jobs WHERE status='running'"
            ).fetchall()
        return [dict(row) for row in rows]

    def stop(
        self, task_id: str, owner: str, job_id: str, request_running_stop: Callable[[], None],
    ) -> dict:
        """停止绑定具体操作；与领取/追加操作互斥，迟到请求不能影响下一轮。"""
        with self.transaction() as db:
            self._task(db, task_id, owner)
            row = db.execute(
                "SELECT * FROM jobs WHERE id=? AND task_id=? AND owner=?",
                (job_id, task_id, owner),
            ).fetchone()
            if row is None:
                raise ApiError(404, "操作不存在")
            if row["status"] == "queued":
                db.execute(
                    "UPDATE jobs SET status='cancelled', updated_at=? WHERE id=?",
                    (now(), job_id),
                )
                self._event(db, task_id, job_id, "job_finished", {"status": "cancelled"})
            elif row["status"] == "running":
                requested = db.execute(
                    "SELECT 1 FROM api_events WHERE task_id=? AND job_id=? "
                    "AND kind='stop_requested' LIMIT 1", (task_id, job_id),
                ).fetchone()
                if requested is None:
                    # 在队列事务内落盘停止意图，防止完成旧操作后才误停新操作。
                    request_running_stop()
                    self._event(db, task_id, job_id, "stop_requested", {"requested": True})
            result = self.public_job(dict(db.execute(
                "SELECT * FROM jobs WHERE id=?", (job_id,),
            ).fetchone()))
            result["stop_requested"] = result["status"] == "running"
            return result

    def finish(
        self, job_id: str, status: str, error: str | None = None,
        *, on_finish: Callable[[], None] | None = None,
    ) -> None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT task_id FROM jobs WHERE id=? AND status='running'", (job_id,)
            ).fetchone()
            if not row:
                return
            if on_finish is not None:
                on_finish()
            db.execute(
                "UPDATE jobs SET status=?, error=?, updated_at=? WHERE id=? AND status='running'",
                (status, error, now(), job_id),
            )
            self._event(db, row["task_id"], job_id, "job_finished", {"status": status})

    def progress(self, job_id: str, progress: dict) -> None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT task_id, progress FROM jobs WHERE id=? AND status='running'", (job_id,)
            ).fetchone()
            if not row:
                return
            encoded = json.dumps(progress, ensure_ascii=False)
            if row["progress"] == encoded:
                return
            db.execute(
                "UPDATE jobs SET progress=?, updated_at=? WHERE id=? AND status='running'",
                (encoded, now(), job_id),
            )
            self._event(db, row["task_id"], job_id, "progress", progress)

    def recover_interrupted(self) -> None:
        """只在获得独占 Worker 锁后调用；排队中的操作保持原样。"""
        with self.transaction() as db:
            interrupted = db.execute(
                "SELECT id, task_id FROM jobs WHERE status='running'"
            ).fetchall()
            db.execute(
                "UPDATE jobs SET status='recovery_required', error=?, updated_at=? "
                "WHERE status='running'",
                ("执行进程中断；请查询已有结果并显式选择只读恢复", now()),
            )
            for row in interrupted:
                self._event(db, row["task_id"], row["id"], "job_finished", {
                    "status": "recovery_required"
                })

    @staticmethod
    def _event(db, task_id: str, job_id: str, kind: str, payload: dict) -> None:
        db.execute(
            "INSERT INTO api_events(task_id, job_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, job_id, kind, json.dumps(payload, ensure_ascii=False), now()),
        )

    def events(self, task_id: str, after: int, limit: int) -> dict:
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT id, job_id, kind, payload, created_at FROM api_events "
                "WHERE task_id=? AND id>? ORDER BY id LIMIT ?", (task_id, after, limit),
            ).fetchall()
        events = [{"id": row["id"], "job_id": row["job_id"], "kind": row["kind"],
                   "data": json.loads(row["payload"]), "created_at": row["created_at"]}
                  for row in rows]
        return {"events": events, "next_cursor": events[-1]["id"] if events else after}

    def worker_heartbeat(self) -> None:
        with self.transaction() as db:
            db.execute(
                "INSERT INTO service_state(name, updated_at) VALUES ('worker', ?) "
                "ON CONFLICT(name) DO UPDATE SET updated_at=excluded.updated_at",
                (now(),),
            )

    def worker_ready(self) -> bool:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT updated_at FROM service_state WHERE name='worker'"
            ).fetchone()
        return bool(row and 0 <= (
            datetime.now(timezone.utc) - datetime.fromisoformat(row[0])
        ).total_seconds() <= 15)

    @staticmethod
    def public_job(job: dict) -> dict:
        result = {key: job[key] for key in (
            "id", "task_id", "operation", "status", "error", "created_at", "updated_at"
        )}
        result["job_id"] = result.pop("id")
        result["progress"] = json.loads(job["progress"]) if job["progress"] else None
        return result
