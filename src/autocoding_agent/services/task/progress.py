"""从已记录的运行活动推送用户可见的进度。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from pathlib import PurePath

from autocoding_agent.model.runtime.activity import RuntimeActivity, RuntimeEventKind
from autocoding_agent.model.task.progress import (
    ProgressEvent,
    ProgressPhase,
    ProgressWorkflow,
    progress_detail,
)

logger = logging.getLogger("autocoding_agent.progress")

ProgressSink = Callable[[ProgressEvent], None]


def emit_progress(sink: ProgressSink | None, event: ProgressEvent) -> None:
    """Notify a delivery adapter without allowing UI failures to stop the task."""

    if sink is None:
        return
    try:
        sink(event)
    except Exception:
        logger.warning("progress_sink_failed phase=%s", event.phase.value, exc_info=True)


class ProgressProjector:
    """Project sanitized Runtime evidence into stable, user-facing phases."""

    _READ_TOOLS = {"read"}
    _SEARCH_TOOLS = {"glob", "grep"}
    _WRITE_TOOLS = {"edit", "write", "notebookedit"}
    _IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

    @classmethod
    def from_runtime(
        cls,
        activity: RuntimeActivity,
        *,
        workflow: ProgressWorkflow,
        task_id: str,
        mode: str,
        attachment_paths: Collection[str] = (),
    ) -> ProgressEvent | None:
        if activity.kind == RuntimeEventKind.SYSTEM_INIT:
            return ProgressEvent.for_phase(
                workflow,
                ProgressPhase.ANALYZING_REQUEST,
                task_id=task_id,
            )
        if activity.kind == RuntimeEventKind.HEARTBEAT:
            # 心跳仅证明进程存活，不能把最近的读代码/查数据阶段改成另一业务阶段。
            return None
        if (activity.kind == RuntimeEventKind.POLICY_BLOCKED
                and activity.data.get("budget_exhausted")):
            return ProgressEvent.for_phase(
                workflow, ProgressPhase.RECOVERING, task_id=task_id, active=False,
                detail="源码调查预算已用完，进展已保存，可继续任务。",
            ).model_copy(update={"label": "调查已暂停，等待继续"})
        if activity.kind == RuntimeEventKind.POLICY_BLOCKED:
            return ProgressEvent.for_phase(
                workflow, ProgressPhase.RECOVERING, task_id=task_id,
                detail=str(activity.data.get("reason") or activity.summary or ""),
            ).model_copy(update={"label": "正在调整调查方式"})
        if activity.kind != RuntimeEventKind.TOOL_STARTED:
            return None

        tool = (activity.tool_name or "").casefold()
        safe_path = str(activity.data.get("path") or "")
        if tool in cls._READ_TOOLS:
            phase = (
                ProgressPhase.ANALYZING_IMAGE
                if (activity.data.get("image_number")
                    or cls._is_attachment_image(safe_path, attachment_paths))
                else ProgressPhase.INSPECTING_CODE
            )
        elif tool in cls._SEARCH_TOOLS:
            # 工具名称不能证明仍在找页面，更不能证明页面已经确认。
            phase = ProgressPhase.INSPECTING_CODE
        elif tool in cls._WRITE_TOOLS:
            phase = ProgressPhase.MODIFYING_CODE
        elif tool == "bash":
            phase = (
                ProgressPhase.VERIFYING_CHANGE
                if mode == "verify"
                else cls._phase_for_mode(mode, workflow)
            )
        else:
            return None
        detail = (f"图{activity.data['image_number']}" if activity.data.get("image_number")
                  else _path_detail(safe_path))
        if tool in cls._SEARCH_TOOLS and "search_calls" in activity.data:
            detail = (f"源码搜索 {activity.data['search_calls']}/"
                      f"{activity.data['search_limit']} 次"
                      + (f" · {detail}" if detail else ""))
            directory_count = activity.data.get("directory_calls", {}).get(
                activity.data.get("search_directory"),
            )
            if directory_count:
                detail += f" · 当前目录累计 {directory_count} 次"
            if activity.data.get("review_due"):
                detail += " · 已到收敛检查点"
            if activity.data.get("repeat_count", 0) > 1:
                detail += " · 存在重复搜索"
        return ProgressEvent.for_phase(
            workflow,
            phase,
            task_id=task_id,
            detail=detail,
        )

    @staticmethod
    def _phase_for_mode(mode: str, workflow: ProgressWorkflow) -> ProgressPhase:
        if mode == "implement":
            return ProgressPhase.MODIFYING_CODE
        if mode == "verify":
            return ProgressPhase.VERIFYING_CHANGE
        if workflow == ProgressWorkflow.INCIDENT:
            return ProgressPhase.DIAGNOSING_CAUSE
        return ProgressPhase.ANALYZING_REQUEST

    @classmethod
    def _is_attachment_image(
        cls,
        path: str,
        attachment_paths: Collection[str],
    ) -> bool:
        if not path or PurePath(path).suffix.casefold() not in cls._IMAGE_SUFFIXES:
            return False
        normalized = path.replace("\\", "/").casefold()
        return any(
            normalized == item.replace("\\", "/").casefold()
            or normalized.endswith("/" + PurePath(item).name.casefold())
            for item in attachment_paths
        )


def _path_detail(value: str) -> str | None:
    if not value or value == "<OUTSIDE_WORKSPACE>":
        return None
    return progress_detail(PurePath(value).name)
