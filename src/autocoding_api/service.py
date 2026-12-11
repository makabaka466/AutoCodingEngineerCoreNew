"""HTTP 的用例服务；查询直接读取快照，执行由 Worker 调用现有应用门面。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from uuid import NAMESPACE_URL, uuid4, uuid5

from autocoding_agent.adapters.execution_scheduler import ExecutionScheduler
from autocoding_agent.adapters.sqlite_incident_store import SQLiteIncidentStore
from autocoding_agent.adapters.sqlite_task_store import SQLiteTaskStore
from autocoding_agent.core.models import MessageRole
from autocoding_agent.core.recovery.context import public_message_text
from autocoding_agent.core.state_machine.machine import StaleTaskVersion
from autocoding_agent.core.state_machine.models import TaskState
from autocoding_agent.git_version import GitTarget, GitVersionError, GitVersionService
from autocoding_agent.services.incident.report import (
    format_incident_summary,
    incident_query_evidence,
)
from autocoding_agent.services.investigation.path_resolution import validate_user_source_paths
from autocoding_agent.workflow_controller import (
    WorkflowActions,
    validate_remediation,
    workflow_actions,
)
from autocoding_api.config import ServerConfig
from autocoding_api.store import ApiError, QueueStore


class ApiService:
    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self.queue = QueueStore(config.data_dir)
        self.scheduler = ExecutionScheduler(config.data_dir)
        # 查询服务不构建应用、不执行模型、不运行孤儿恢复扫描。
        self.sessions = {
            "development": SQLiteTaskStore(config.data_dir, migrate_legacy_json=False),
            "incident": SQLiteIncidentStore(config.data_dir, migrate_legacy_json=False),
        }

    def project(self, owner: str, project_id: str):
        if project_id not in self.config.users[owner].projects:
            raise ApiError(403, "无权访问此项目")
        return self.config.projects[project_id]

    def task(self, owner: str, task_id: str) -> dict:
        task = self.queue.task(task_id, owner)
        project = self.project(owner, task["project_id"])
        if (str(project.workspace) != task["workspace"]
                or project.knowledge_project != task["knowledge_project"]):
            raise ApiError(403, "项目配置已变化，此任务不再属于当前授权工作区")
        return task

    def session(self, task: dict):
        try:
            return self.sessions[task["workflow"]].load(self.queue.domain_id(task["id"]))
        except KeyError:
            return None

    def git(self, owner: str, task: dict) -> GitVersionService:
        project = self.project(owner, task["project_id"])
        if not project.git_remote:
            raise ApiError(409, "当前项目未配置 Git 远端和目标分支")
        try:
            return GitVersionService(GitTarget(
                project.workspace, project.git_remote, project.git_branch or "",
            ))
        except GitVersionError as exc:
            raise ApiError(409, str(exc)) from exc

    def git_preview(self, owner: str, task_id: str) -> dict:
        task = self.task(owner, task_id)
        session = self.session(task)
        if task["workflow"] != "development" or session is None or (
            session.task_state != TaskState.COMPLETED
        ):
            raise ApiError(409, "只有已完成的开发任务可以预览推送")
        if self.queue.latest_job(task_id)["status"] in {"queued", "running"}:
            raise ApiError(409, "请等待当前操作完成")
        try:
            if session.area_id and session.approved_write_project_ids:
                return self._area_git_preview(session)
            with self.scheduler.acquire("git", str(uuid4()), task["workspace"], write=True):
                return self.git(owner, task).preview()
        except GitVersionError as exc:
            raise ApiError(409, str(exc)) from exc

    def _area_git_preview(self, session) -> dict:
        """与桌面端保持同一份项目级预览和组合指纹。"""
        snapshot = getattr(session, "approved_execution", None)
        report = getattr(session, "implementation_report", None)
        if snapshot is not None and snapshot.planned_projects:
            project_ids = list(snapshot.planned_projects)
        elif report is not None and report.project_changed_paths:
            project_ids = list(report.project_changed_paths)
        else:
            project_ids = list(session.approved_write_project_ids)
        previews = []
        for project_id in project_ids:
            root = session.project_roots.get(project_id)
            if not root:
                continue
            project = self.config.projects.get(project_id)
            if project is None or not project.git_remote:
                previews.append({
                    "project_id": project_id, "files": [],
                    "fingerprint": None, "status": "no_remote",
                })
                continue
            service = GitVersionService(GitTarget(
                project.workspace, project.git_remote, project.git_branch or "",
            ))
            with self.scheduler.acquire("git", str(uuid4()), root, write=True):
                preview = service.preview()
            previews.append({
                "project_id": project_id,
                "files": preview["files"], "fingerprint": preview["fingerprint"],
                "remote": preview["remote"], "branch": preview["branch"],
                "status": "ready",
            })
        ready = [item for item in previews if item["status"] == "ready"]
        if not ready:
            raise GitVersionError("获批项目均未配置 Git 远端。")
        combined = hashlib.sha256(json.dumps(
            [(item["project_id"], item["fingerprint"]) for item in previews],
            sort_keys=True,
        ).encode()).hexdigest()
        return {
            "branch": ready[0]["branch"], "remote": ready[0]["remote"],
            "head": "", "fingerprint": combined,
            "files": [
                f"{item['project_id']}:{path}"
                for item in previews for path in item["files"]
            ],
            "projects": previews,
            "pending_push": False,
        }

    @staticmethod
    def approval_id(session) -> str | None:
        approval = session.pending_approval
        if approval is None:
            return None
        payload = json.dumps(
            [session.id, session.version, approval.model_dump(mode="json")],
            sort_keys=True, ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    @staticmethod
    def _task_actions(session, job_status: str, operation: str | None = None) -> WorkflowActions:
        """在领域动作上叠加 API 的排队和中断状态，包括创建领域会话之前的中断。"""
        if job_status == "recovery_required":
            return WorkflowActions(
                can_resume=True, can_finish_trace=workflow_actions(session).can_finish_trace,
            )
        actions = workflow_actions(session, task_running=job_status in {"queued", "running"})
        if job_status == "queued" or (job_status == "running" and operation not in {
            "start", "message", "resume",
        }):
            return replace(actions, can_finish_trace=False)
        if job_status == "cancelled" and (not session or session.task_state != TaskState.CANCELLED):
            return replace(actions, can_resume=True)
        return actions

    def verify_approval(self, task: dict, session, payload: dict, *, grant: bool = True) -> None:
        if task["workflow"] != "development" or session is None:
            raise ApiError(409, "只有开发任务能批准或拒绝修改方案")
        approval = session.pending_approval
        actions = workflow_actions(session)
        if not actions.can_reject:
            raise ApiError(409, "当前没有待处理的审批方案")
        if payload["scope"] != approval.scope.value:
            raise ApiError(409, "审批范围与当前任务状态不一致")
        if payload["approval_id"] != self.approval_id(session):
            raise ApiError(409, "审批方案已变化，请重新查询后确认")
        if grant and not actions.can_approve:
            raise ApiError(409, "当前方案需要重新核对，请补充要求或拒绝并调整方案")

    def remediate(self, owner: str, incident_id: str, key: str, payload: dict) -> dict:
        source = self.task(owner, incident_id)
        if source["workflow"] != "incident":
            raise ApiError(409, "只能从异常诊断任务进入异常处理")
        session = self.session(source)
        if session is None:
            raise ApiError(409, "异常诊断任务尚未建立")
        if session.workspace != source["workspace"]:
            raise ApiError(409, "诊断任务的工作区与已授权项目不一致")
        remediation_id = str(uuid5(
            NAMESPACE_URL, f"autocoding-api-remediation:{incident_id}:{payload['cycle_number']}"
        ))
        intent = {"source_incident_id": incident_id, "source_cycle": payload["cycle_number"],
                  "expected_version": payload["expected_version"]}
        # 未选编号时保留已发版的幂等指纹，兼容升级前提交的请求。
        solution_number = payload.get("solution_number")
        if solution_number is not None:
            intent["solution_number"] = solution_number
        if old := self.queue.replay(owner, key, "remediate", remediation_id, intent):
            return old
        if (payload["expected_version"] != session.version
                or payload["cycle_number"] != session.cycle_number):
            raise ApiError(409, "诊断版本已变化，请重新查询后提交")
        latest = self.queue.latest_job(incident_id)
        if not self._task_actions(session, latest["status"]).can_remediate:
            raise ApiError(409, "请先完成有解决方向的异常诊断")
        try:
            validate_remediation(session, solution_number)
        except ValueError as exc:
            raise ApiError(409, str(exc)) from exc
        return self.queue.enqueue(
            owner=owner, key=key, operation="remediate", payload=intent,
            task_id=remediation_id,
            task={"workflow": "development", "project_id": source["project_id"],
                  "workspace": source["workspace"],
                  "knowledge_project": source["knowledge_project"]},
        )

    @staticmethod
    def _check_user_paths(workspace, payload: dict, roots=None) -> None:
        roots = roots or payload.get("authorized_roots") or workspace
        try:
            validate_user_source_paths(
                roots, (payload.get("message") or "") + "\n" + (payload.get("page_hint") or ""),
            )
        except ValueError as exc:
            # 远端用户按项目 ID 授权；提示可操作的纠正方式，保留服务器目录隐私。
            raise ApiError(422, "源码路径与任务工作目录不一致，请更正路径或调整工作目录。") from exc

    def create(self, owner: str, key: str, payload: dict) -> dict:
        area_id = payload.get("area_id")
        if area_id:
            return self._create_in_area(owner, key, payload, area_id)
        if not payload.get("project_id"):
            raise ApiError(422, "缺少 project_id")
        project = self.project(owner, payload["project_id"])
        self._check_user_paths(project.workspace, payload)
        return self.queue.enqueue(
            owner=owner, key=key, operation="start", payload=payload,
            task={"workflow": payload["workflow"], "project_id": payload["project_id"],
                  "workspace": str(project.workspace),
                  "knowledge_project": project.knowledge_project},
        )

    def _create_in_area(self, owner: str, key: str, payload: dict, area_id: str) -> dict:
        """区域任务：主项目取用户请求或白名单首个可见项目，只授权可见成员。"""
        if payload["workflow"] != "incident":
            raise ApiError(422, "区域仅适用于异常诊断")
        members = self.config.areas.get(area_id)
        if not members:
            raise ApiError(422, "区域不存在或未授权")
        allowed = set(self.config.users[owner].projects)
        authorized = [project_id for project_id in members if project_id in allowed]
        if not authorized:
            raise ApiError(403, "无权访问该区域的任何项目")
        preferred = list(dict.fromkeys(payload.get("preferred_project_ids") or []))
        if any(project_id not in allowed for project_id in preferred):
            raise ApiError(403, "无权访问勾选的项目")
        if any(project_id not in members for project_id in preferred):
            raise ApiError(422, "勾选的项目不属于所选区域")
        requested = payload.get("project_id")
        if requested and requested not in members:
            raise ApiError(422, "项目不属于所选区域")
        if requested and requested not in allowed:
            raise ApiError(403, "无权访问此项目")
        primary = requested or authorized[0]
        ordered = [primary, *[project_id for project_id in authorized if project_id != primary]]
        project = self.config.projects[primary]
        selected = [project_id for project_id in preferred if project_id in authorized]
        enriched = {
            **payload,
            "project_id": primary,
            "area_id": area_id,
            "preferred_project_ids": selected,
            "candidate_project_ids": ordered,
            "project_roots": {
                project_id: str(self.config.projects[project_id].workspace)
                for project_id in ordered
            },
            "authorized_roots": [
                str(self.config.projects[project_id].workspace)
                for project_id in ordered
            ],
        }
        # 调用人有权访问的其他项目路径也可先出现在描述里；真正扩展仍由引擎按线索执行。
        validation_roots = list(dict.fromkeys([
            *[str(self.config.projects[project_id].workspace) for project_id in ordered],
            *[
                str(self.config.projects[project_id].workspace)
                for project_id in allowed if project_id in self.config.projects
            ],
        ]))
        self._check_user_paths(project.workspace, enriched, roots=validation_roots)
        return self.queue.enqueue(
            owner=owner, key=key, operation="start", payload=enriched,
            task={"workflow": payload["workflow"], "project_id": primary,
                  "workspace": str(project.workspace),
                  "knowledge_project": project.knowledge_project},
        )

    def submit(self, owner: str, task_id: str, key: str, operation: str, payload: dict):
        task = self.task(owner, task_id)
        if old := self.queue.replay(owner, key, operation, task_id, payload):
            return old
        session = self.session(task)
        version = session.version if session else None
        if payload["expected_version"] != version:
            raise ApiError(409, "任务版本已变化，请重新查询后提交")
        if operation in {"message", "resume"} and payload.get("message"):
            roots = (
                getattr(session, "authorized_roots", None)
                if session is not None else None
            ) or task["workspace"]
            allowed = getattr(session, "allowed_project_ids", None) or []
            roots = list(dict.fromkeys([
                *roots,
                *[
                    str(self.config.projects[project_id].workspace)
                    for project_id in allowed if project_id in self.config.projects
                ],
            ]))
            self._check_user_paths(roots, payload, roots=roots)
        if operation == "message":
            if session is None:
                raise ApiError(409, "任务尚未建立，请等待创建操作完成")
            if not workflow_actions(session).can_send:
                if session.task_state == TaskState.CANCELLED:
                    raise ApiError(409, "任务已取消")
                raise ApiError(409, "任务需要显式只读恢复")
        elif operation in {"approve", "reject"}:
            self.verify_approval(task, session, payload, grant=operation == "approve")
        elif operation == "finish_trace":
            if (task["workflow"] != "incident" or session is None
                    or session.cycle_number != payload["cycle_number"]
                    or not session.can_finish_trace):
                raise ApiError(409, "当前轮次没有可按直接原因收束的上游调查")
            if payload.get("job_id"):
                from autocoding_agent.services.incident.tracing import request_finish_trace

                store = self.sessions["incident"]

                def finish_running():
                    try:
                        request_finish_trace(
                            store, store.database, session.id,
                            expected_cycle=payload["cycle_number"],
                            expected_version=payload["expected_version"],
                        )
                    except (ValueError, StaleTaskVersion) as exc:
                        raise ApiError(409, "调查状态已变化，请重新查询任务") from exc

                return self.queue.enqueue(
                    owner=owner, key=key, operation=operation, payload=payload, task_id=task_id,
                    request_running_finish=finish_running,
                )
        elif operation == "resume":
            latest = self.queue.latest_job(task_id)
            if not self._task_actions(session, latest["status"]).can_resume:
                raise ApiError(409, "此任务不需要恢复")
            if payload.get("message") and (task["workflow"] != "incident" or session is None
                    or session.task_state not in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}):
                raise ApiError(409, "只有已暂停、可只读恢复的异常调查支持随恢复提交补充材料")
        elif operation == "git_sync":
            self.git(owner, task)
            if session is None:
                raise ApiError(409, "请等待任务建立后再手动更新代码")
            if getattr(session, "pending_approval", None) is not None:
                raise ApiError(409, "当前有待审批方案，请先拒绝并重新调查后更新代码")
        elif operation == "git_publish":
            if task["workflow"] != "development" or session is None or (
                session.task_state != TaskState.COMPLETED
            ):
                raise ApiError(409, "开发任务完成后才能推送")
            self.git(owner, task)
            if payload["fingerprint"] != self.git_preview(owner, task_id)["fingerprint"]:
                raise ApiError(409, "修改清单已变化，请重新审阅")
        else:
            raise ApiError(400, "不支持的操作")
        return self.queue.enqueue(
            owner=owner, key=key, operation=operation, payload=payload, task_id=task_id,
        )

    def get_job(self, owner: str, job_id: str) -> dict:
        job = self.queue.job(job_id, owner)
        self.task(owner, job["task_id"])
        return job

    def stop(self, owner: str, task_id: str, job_id: str) -> dict:
        """HTTP进程只持久化控制意图，工作线程负责在安全边界保存暂停状态。"""
        task = self.task(owner, task_id)
        database = self.sessions[task["workflow"]].database
        domain_id = self.queue.domain_id(task_id)
        return self.queue.stop(
            task_id, owner, job_id, lambda: database.request_stop(domain_id),
        )

    def events(self, owner: str, task_id: str, after: int, limit: int) -> dict:
        self.task(owner, task_id)
        return self.queue.events(task_id, after, limit)

    def get_task(self, owner: str, task_id: str) -> dict:
        task = self.task(owner, task_id)
        job = self.queue.latest_job(task_id)
        session = self.session(task)
        actions = self._task_actions(session, job["status"], job["operation"])
        execution = self.scheduler.status(task["workflow"], self.queue.domain_id(task_id))
        if execution is not None:
            execution = {key: execution[key] for key in (
                "state", "queued_at", "started_at", "queue_seconds", "execution_seconds",
            ) if key in execution}
            if execution["state"] == "reserved":
                execution["state"] = "queued"
        decision = session.last_decision if session else None
        summary = None
        if decision:
            summary = (format_incident_summary(decision, session=session)
                       if task["workflow"] == "incident"
                       else decision.message)
        # 宿主审计标明哪些业务查询已执行、哪些被引用。只返回有界脱敏样本。
        result = None
        if decision:
            fields = ("assessment", "evidence", "next_actions", "approval", "changed_files",
                      "test_summary") if task["workflow"] == "development" else (
                "assessment", "page", "diagnosis", "findings", "recommended_actions", "question"
            )
            result = decision.model_dump(mode="json", include=set(fields))
            if task["workflow"] == "incident":
                result["query_evidence"] = incident_query_evidence(session)
        pending = None
        if task["workflow"] == "development" and session and session.pending_approval:
            pending = {"approval_id": self.approval_id(session),
                       **session.pending_approval.model_dump(mode="json")}
            if snapshot := session.pending_approval_snapshot:
                pending["review"] = {
                    "snapshot_id": snapshot.id,
                    "planned_paths": list(snapshot.planned_paths),
                    "planned_changes": [
                        item.model_dump(mode="json") for item in snapshot.planned_changes
                    ],
                    "requires_revision": bool(snapshot.issues),
                }
        return {
            "task_id": task_id, "workflow": task["workflow"], "project_id": task["project_id"],
            "state": session.task_state.value if session else "created",
            "version": session.version if session else None,
            "execution": execution,
            "cycle_number": session.cycle_number if session else None,
            "job": job, "recovery_required": job["status"] == "recovery_required" or bool(
                session and session.task_state in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}
            ),
            "summary": summary, "result": result, "pending_approval": pending,
            **({
                "trace_budget_exhausted": session.trace_budget_exhausted,
                "trace": session.trace.model_dump(mode="json", include={
                    "cause_status", "direct_cause", "root_cause", "next_step",
                    "evidence", "root_evidence",
                }) if session.trace else None,
            } if session and task["workflow"] == "incident" else {}),
            "can_remediate": actions.can_remediate, "available_actions": asdict(actions),
            "messages": [{"role": item.role.value, "content": public_message_text(session, item)}
                         for item in session.messages if item.role != MessageRole.SYSTEM][-100:]
            if session else [],
        }
