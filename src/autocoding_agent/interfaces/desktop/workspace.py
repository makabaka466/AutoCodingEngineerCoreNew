"""Native desktop chat client backed by the shared AgentApplication facade."""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog
from uuid import uuid4

from autocoding_agent.application import AgentApplication, build_application
from autocoding_agent.core.data_repair import data_repair_text
from autocoding_agent.core.investigation import entry_text
from autocoding_agent.core.models import (
    AgentOutcome,
    AgentSession,
    AgentStatus,
    ApprovalScope,
    AttachmentKind,
    MessageAttachment,
    MessageRole,
)
from autocoding_agent.core.progress import (
    ProgressEvent,
    ProgressPhase,
    ProgressWorkflow,
)
from autocoding_agent.core.recovery.context import public_message_text
from autocoding_agent.core.recovery.models import RecoveryAction
from autocoding_agent.core.session_history import SessionSummary
from autocoding_agent.core.state_machine.models import TaskState
from autocoding_agent.core.workflow import (
    RESULT_LABELS,
    assessment_progress_text,
    assessment_text,
)
from autocoding_agent.database_models import (
    QueryObservation,
    QueryObservationStatus,
)
from autocoding_agent.datasources import DataSourceService
from autocoding_agent.embedding_setup import EmbeddingSetupService, EmbeddingSetupState
from autocoding_agent.incident.application import (
    IncidentApplication,
    build_incident_application,
)
from autocoding_agent.incident.models import (
    IncidentOutcome,
    IncidentSession,
    IncidentStatus,
)
from autocoding_agent.incident_attachments import (
    SUPPORTED_TEXT_SUFFIXES,
    IncidentAttachmentError,
    IncidentAttachmentStore,
    numbered_attachments,
)
from autocoding_agent.interfaces.analysis_trace import AnalysisTrace, group_conversation_turns
from autocoding_agent.interfaces.attachment_preview import TILE_WIDTH, AttachmentTile
from autocoding_agent.interfaces.chat_transcript import ChatTranscript, insert_markdown
from autocoding_agent.interfaces.desktop.area_editor import AreaEditorDialog
from autocoding_agent.interfaces.desktop.composer import MessageComposer
from autocoding_agent.interfaces.desktop.conversations import ConversationPages
from autocoding_agent.interfaces.desktop.review_panel import ReviewPanels
from autocoding_agent.interfaces.desktop.transcript_panel import TranscriptPanel
from autocoding_agent.interfaces.desktop.widgets import (
    GlassPanel,
    ProjectPicker,
    ProjectPickerRow,
    ProjectPickerState,
    RoundedButton,
    _fit_sidebar_title,
    action_button,
)
from autocoding_agent.interfaces.desktop_diagnostics import timed_ui
from autocoding_agent.interfaces.desktop_theme import COLORS, IconButton, Tooltip
from autocoding_agent.interfaces.history_indicators import HistoryIndicators
from autocoding_agent.interfaces.knowledge_management_ui import KnowledgeManagementDialog
from autocoding_agent.interfaces.proposal_presentation import format_approval_details
from autocoding_agent.interfaces.system_settings_ui import SystemSettingsDialog
from autocoding_agent.interfaces.workspace_controls import PopupMenu, SlimScrollbar
from autocoding_agent.knowledge_rag.service import (
    KnowledgeRAGService,
    build_configured_rag_service,
)
from autocoding_agent.model.task.event import EventType
from autocoding_agent.model_setup import ClaudeModelSetupService, ModelSetupState
from autocoding_agent.services.incident.query_report import format_query_evidence
from autocoding_agent.services.incident.report import (
    format_incident_summary,
    incident_query_evidence,
)
from autocoding_agent.services.investigation.path_resolution import validate_user_source_paths
from autocoding_agent.sqlserver_config import SQLServerConfigState
from autocoding_agent.sqlserver_service import SQLServerConnectionService
from autocoding_agent.workflow_controller import (
    approval_recheck_reasons,
    selected_remediation,
    validate_remediation,
    workflow_actions,
)
from autocoding_agent.workspace_config import (
    WorkspaceConfigError,
    WorkspaceConfigService,
    WorkspaceConfigState,
)
from autocoding_agent.workspace_knowledge import (
    KnowledgeDomain,
    MarkdownKnowledgeService,
)

logger = logging.getLogger("autocoding_agent.desktop")




def _format_query_observation(item: QueryObservation) -> str:
    stage = {
        "page_lookup": "页面定位",
        "business_data": "业务数据",
    }.get(item.stage or "", "数据查询")
    if item.source is not None:
        stage += (
            f" · {item.source.name} / {item.source.environment}"
            f" / {item.source.schema_name or '默认 Schema'}"
        )
    elif item.datasource_id:
        stage += f" · {item.datasource_id}"
    if item.status == QueryObservationStatus.FAILED:
        return f"• [{stage}] {item.query_name}: 失败 · {item.error or '未知错误'}"
    suffix = "，已截断" if item.truncated else ""
    if item.catalog_info is not None:
        info = item.catalog_info
        suffix += " · 目录缓存" if info.get("cache_hit") else " · 目录读取"
        suffix += " · 完整" if info.get("complete") else " · 不完整"
        suffix += f" · {info.get('fetched_at', '')}"
    return f"• [{stage}] {item.query_name}: {item.returned_rows} 行{suffix}"


def _blend_hex(start: str, end: str, amount: float) -> str:
    """Blend two RGB colors for lightweight native-Tk fade transitions."""

    ratio = min(1.0, max(0.0, amount))
    left = tuple(int(start[index : index + 2], 16) for index in (1, 3, 5))
    right = tuple(int(end[index : index + 2], 16) for index in (1, 3, 5))
    values = tuple(round(a + (b - a) * ratio) for a, b in zip(left, right, strict=True))
    return "#" + "".join(f"{value:02X}" for value in values)


STATUS_PRESENTATION: dict[AgentStatus | None, tuple[str, str]] = {
    None: ("就绪", COLORS["muted"]),
    AgentStatus.NEEDS_INPUT: ("等待补充", COLORS["warning"]),
    AgentStatus.QUERY_REQUIRED: ("查询数据", COLORS["accent"]),
    AgentStatus.APPROVAL_REQUIRED: ("等待授权", COLORS["warning"]),
    AgentStatus.COMPLETED: ("已完成", COLORS["success"]),
    AgentStatus.FAILED: ("失败", COLORS["danger"]),
}

INCIDENT_STATUS_PRESENTATION: dict[IncidentStatus, tuple[str, str]] = {
    IncidentStatus.NEEDS_INPUT: ("等待补充", COLORS["warning"]),
    IncidentStatus.QUERY_REQUIRED: ("查询数据", COLORS["accent"]),
    IncidentStatus.COMPLETED: ("已完成", COLORS["success"]),
    IncidentStatus.FAILED: ("失败", COLORS["danger"]),
}

STATUS_SURFACES: dict[AgentStatus | IncidentStatus | None, tuple[str, str]] = {
    None: (COLORS["surface_subtle"], COLORS["border"]),
    AgentStatus.NEEDS_INPUT: (COLORS["warning_soft"], "#FDE68A"),
    AgentStatus.QUERY_REQUIRED: (COLORS["accent_soft"], COLORS["accent_border"]),
    AgentStatus.APPROVAL_REQUIRED: (COLORS["warning_soft"], "#FDE68A"),
    AgentStatus.COMPLETED: (COLORS["success_soft"], "#BBF7D0"),
    AgentStatus.FAILED: (COLORS["danger_soft"], "#FECACA"),
    IncidentStatus.NEEDS_INPUT: (COLORS["warning_soft"], "#FDE68A"),
    IncidentStatus.QUERY_REQUIRED: (COLORS["accent_soft"], COLORS["accent_border"]),
    IncidentStatus.COMPLETED: (COLORS["success_soft"], "#BBF7D0"),
    IncidentStatus.FAILED: (COLORS["danger_soft"], "#FECACA"),
}


class FlowKind(StrEnum):
    DEVELOPMENT = "development"
    INCIDENT = "incident"


AREA_AUTO_LABEL = "自动（不选区域）"
PROJECT_AUTO_KEY = "__project_auto__"




def session_list_label(session: AgentSession, max_length: int = 22) -> str:
    """Return a compact, stable label for the recent-task list."""

    title = " ".join(session.goal.split()) or "未命名任务"
    if len(title) > max_length:
        title = f"{title[: max_length - 1]}…"
    status, _ = STATUS_PRESENTATION[session.status]
    return f"{title}\n{status} · {session.updated_at.astimezone():%m-%d %H:%M}"


def incident_session_list_label(session: IncidentSession, max_length: int = 22) -> str:
    """Return a compact label for an incident session."""

    title = " ".join(session.problem.split()) or "未命名异常"
    if len(title) > max_length:
        title = f"{title[: max_length - 1]}…"
    status = INCIDENT_STATUS_PRESENTATION[session.status][0] if session.status else "未开始"
    return f"{title}\n{status} · {session.updated_at.astimezone():%m-%d %H:%M}"


class FlowPill(tk.Canvas):
    """A compact rounded flow selector with an explicit selected state."""

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        selected: bool = False,
    ) -> None:
        super().__init__(
            parent,
            width=116,
            height=36,
            bg=parent.cget("bg"),
            highlightthickness=0,
            borderwidth=0,
            cursor="hand2",
            takefocus=1,
        )
        self._label = text
        self._command = command
        self._selected = selected
        self._enabled = True
        self.bind("<Button-1>", self._invoke)
        self.bind("<Return>", self._invoke)
        self.bind("<space>", self._invoke)
        self._redraw()

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        self._redraw()

    @property
    def selected(self) -> bool:
        return self._selected

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        self.configure(cursor="hand2" if enabled else "arrow")
        self._redraw()

    def _invoke(self, _event: tk.Event[tk.Misc]) -> None:
        if self._enabled:
            self._command()

    def _redraw(self) -> None:
        self.delete("all")
        fill = COLORS["accent"] if self._selected else COLORS["glass_floating"]
        outline = COLORS["accent"] if self._selected else COLORS["border_soft"]
        foreground = "#FFFFFF" if self._selected else COLORS["text"]
        if not self._enabled:
            fill = COLORS["panel"]
            foreground = "#98A2B3"
        self._rounded_rectangle(2, 2, 114, 42, radius=19, fill=fill, outline=outline)
        self.create_text(
            58,
            22,
            text=self._label,
            fill=foreground,
            font=("Microsoft YaHei UI", 9, "bold"),
        )

    def _rounded_rectangle(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        radius: int,
        **kwargs: object,
    ) -> None:
        points = [
            x1 + radius,
            y1,
            x2 - radius,
            y1,
            x2,
            y1,
            x2,
            y1 + radius,
            x2,
            y2 - radius,
            x2,
            y2,
            x2 - radius,
            y2,
            x1 + radius,
            y2,
            x1,
            y2,
            x1,
            y2 - radius,
            x1,
            y1 + radius,
            x1,
            y1,
        ]
        self.create_polygon(points, smooth=True, splinesteps=24, **kwargs)


class DesktopClient:
    """A small Codex-style desktop shell around the platform-neutral kernel."""

    def __init__(
        self,
        root: tk.Tk | tk.Toplevel | tk.Frame,
        application: AgentApplication | None = None,
        incident_application: IncidentApplication | None = None,
        setup_service: ClaudeModelSetupService | None = None,
        sqlserver_service: SQLServerConnectionService | None = None,
        knowledge_service: MarkdownKnowledgeService | None = None,
        workspace_service: WorkspaceConfigService | None = None,
        attachment_store: IncidentAttachmentStore | None = None,
        embedding_service: EmbeddingSetupService | None = None,
        rag_service: KnowledgeRAGService | None = None,
        window_group: list[DesktopClient] | None = None,
    ) -> None:
        self.root = root
        self._primary_window = window_group is None
        self._window_group = window_group if window_group is not None else []
        self._conversations = (window_group[0]._conversations if window_group else
                               ConversationPages(self, self._window_group))
        self._close_conversation_pending = False
        self._deferred_error: str | None = None
        self._deferred_git_preview = None
        self._closed = False
        self._stop_when_ready = False
        self.setup_service = setup_service or ClaudeModelSetupService()
        self.sqlserver_service = sqlserver_service or SQLServerConnectionService()
        self.knowledge_service = knowledge_service or MarkdownKnowledgeService()
        self.workspace_service = workspace_service or WorkspaceConfigService(
            knowledge=self.knowledge_service,
        )
        self.workspace_service.knowledge = self.knowledge_service
        self.projects = self.workspace_service.list_projects()
        self.areas = self._load_areas()
        self._flow_areas: dict[FlowKind, str] = {
            FlowKind.DEVELOPMENT: "",
            FlowKind.INCIDENT: "",
        }
        self._flow_preferred: dict[FlowKind, list[str]] = {
            FlowKind.DEVELOPMENT: [],
            FlowKind.INCIDENT: [],
        }
        self._area_editor: AreaEditorDialog | None = None
        self._project_picker: ProjectPicker | None = None
        self.attachment_store = attachment_store or IncidentAttachmentStore()
        self.embedding_service = embedding_service or EmbeddingSetupService()
        self.rag_service = rag_service
        if self.rag_service is None and application is None:
            self.rag_service = build_configured_rag_service(embedding_setup=self.embedding_service)
        workspace_state = self.workspace_service.inspect()
        self._applications_injected = application is not None or incident_application is not None
        self._settings_dialog: SystemSettingsDialog | None = None
        self._knowledge_dialog: KnowledgeManagementDialog | None = None
        self._active_development_database_reference: str | None = None
        self.application = (
            application
            if application is not None
            else self._build_current_development_application()
        )
        self._incident_application_injected = incident_application is not None
        self._active_incident_database_reference: str | None = None
        if incident_application is not None:
            self.incident_application = incident_application
        elif application is None:
            self.incident_application = self._build_current_incident_application()
        else:
            self.incident_application = None
        self.flow = FlowKind.DEVELOPMENT
        self._show_incident_details = False
        self.session_id: str | None = None
        self._flow_session_ids: dict[FlowKind, str | None] = {
            FlowKind.DEVELOPMENT: None,
            FlowKind.INCIDENT: None,
        }
        self._session_ids: list[str] = []
        self._pending_history_title = ""
        self._history_failed = False
        self._recent_sessions: list[SessionSummary] = []
        self._trend_counts: list[int] = [0] * 7
        self._overview_visible = False
        self._history_hidden: bool | None = None
        self._review_reading = True
        self._approval_visible = False
        self._approval_content_key = None
        self._review_split = 0.5
        self._review_layout = None
        self._detail_key: str | None = None
        self._detail_task_id: str | None = None
        self._detail_visible = False
        self._detail_anchor = None
        self._responsive_width = 0
        self._layout_pending = False
        self._sash_dragging = False
        self._sash_restore_pending = False
        self._history_label_cache = {}
        self._history_metrics = None
        self._history_resize_job = None
        self._displayed_conversation = None
        self._conversation_positions: dict[tuple, float] = {}
        self.history_search_var = tk.StringVar()
        self._model_state = window_group[0]._model_state if window_group else None
        self._database_ready_cache = window_group[0]._database_ready_cache if window_group else None
        self._history_generation = 0
        self._history_updates: dict[str, SessionSummary] | None = None
        self._displayed_session: AgentSession | IncidentSession | None = None
        self._result_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._stop_pending = False
        self._task_operation = False
        self._active_task_id: str | None = None
        self._running_trace_cycle: int | None = None
        self._trace_finish_requested = False
        self._analysis_trace = AnalysisTrace()
        self._analysis_identity: tuple[FlowKind, str] | None = None
        self._analysis_generation = 0
        self._analysis_poll_pending = False
        self._analysis_next_poll = 0.0
        self._analysis_dirty = False
        self._transcript_entries: list[tuple[str, str]] = []
        self._transcript_attachments: dict[int, list[MessageAttachment]] = {}
        self._transcript_times: list[datetime | None] = []
        self._transcript_timestamps: list[str] = []
        self._close_after_stop = False
        self._busy = False
        self._busy_label = ""
        self._busy_tick = 0
        self._progress_event: ProgressEvent | None = None
        self._pending_progress_event: ProgressEvent | None = None
        self._progress_changed_at = 0.0
        self._progress_animation_token = 0
        self._progress_pulse_tick = 0
        self._reviewed_approval_version: int | None = None
        self._flow_projects: dict[FlowKind, str] = {
            FlowKind.DEVELOPMENT: "",
            FlowKind.INCIDENT: "",
        }
        self._pending_attachments: list[MessageAttachment] = []
        self._resume_draft: tuple[str, list[MessageAttachment], int] | None = None
        # 忙碌时输入的待发消息：本轮结束后自动发送，不丢用户输入。
        self._queued_message = ""

        self.workspace_var = tk.StringVar(
            value=workspace_state.config.path if workspace_state.config else ""
        )
        self.project_var = tk.StringVar()
        self.project_path_var = tk.StringVar()
        self.area_var = tk.StringVar(value=AREA_AUTO_LABEL)
        self.attachment_status_var = tk.StringVar()
        self.status_var = tk.StringVar(value="就绪")
        self.activity_var = tk.StringVar(value="等待新任务")
        self.activity_detail_var = tk.StringVar(value="开发与异常处理共用实时进度")
        self.workflow_detail_var = tk.StringVar(value="模型判断推进条件，系统控制执行边界")
        self.task_title_var = tk.StringVar(value="新开发任务")
        self.flow_caption_var = tk.StringVar(value="开发流程 · AI 工程工作台")
        self.overview_today_var = tk.StringVar(value="0")
        self.overview_completed_var = tk.StringVar(value="0")
        self.overview_active_var = tk.StringVar(value="0")
        self.overview_rate_var = tk.StringVar(value="0%")
        self.engine_health_var = tk.StringVar(value="运行中")
        self.knowledge_health_var = tk.StringVar(value="未配置")
        self.model_health_var = tk.StringVar(value="未配置")
        self.database_health_var = tk.StringVar(value="未配置")

        self._configure_window()
        self._build_layout()
        self.root.bind("<Configure>", self._update_responsive_layout, add="+")
        if self._primary_window:
            self._render_welcome()
            self._load_recent_sessions()
        self._animate_progress_pulse()
        self.root.after(100, self._drain_results)
        if self._primary_window:
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._window_group.append(self)

    @property
    def _visible_client(self) -> DesktopClient:
        return self._conversations.visible

    def _configure_window(self) -> None:
        if self._primary_window:
            self.root.title("ACE · AutoCoding Engineer")
        logo_path = Path(__file__).resolve().parents[2] / "assets" / "ace-logo.png"
        self._brand_logo = None
        try:
            # 同一 Tk 解释器只解码一次，并仅保留缩小后的图标。
            owner = self.root._root()
            images = getattr(owner, "_ace_images", None)
            if images is None:
                source = tk.PhotoImage(master=owner, file=str(logo_path))
                icons = []
                for size in (16, 32, 256):
                    factor = max(1, (max(source.width(), source.height()) + size - 1) // size)
                    scaled = source.subsample(factor)
                    icon = tk.PhotoImage(master=owner, width=size, height=size)
                    icon.tk.call(
                        icon, "copy", scaled, "-to",
                        (size - scaled.width()) // 2, (size - scaled.height()) // 2,
                    )
                    icons.append(icon)
                images = (icons, source.subsample(max(1, (source.width() + 69) // 70)))
                owner._ace_images = images
            if self._primary_window:
                self.root.iconphoto(True, *images[0])
            self._brand_logo = images[1]
        except (tk.TclError, OSError):
            logger.warning("ACE logo unavailable; using text brand")
        self.root.configure(bg=COLORS["window"])
        if not self._primary_window:
            return
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        width = min(max(1080, round(screen_width * 0.7)), screen_width - 24)
        height = min(max(700, round(screen_height * 0.7)), screen_height - 48)
        left = max(0, (screen_width - width) // 2)
        top = max(0, (screen_height - height) // 2)
        self.root.geometry(f"{width}x{height}+{left}+{top}")
        self.root.minsize(min(940, width), min(660, height))

    def _build_layout(self) -> None:
        self.root.grid_columnconfigure(0, minsize=60)
        self.root.grid_columnconfigure(1, minsize=320)
        self.root.grid_columnconfigure(2, weight=1)
        self.root.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self._build_conversation_area()

    def _build_sidebar(self) -> None:
        rail = tk.Frame(self.root, bg=COLORS["navigation"], width=60)
        rail.grid(row=0, column=0, sticky="nsew")
        rail.grid_columnconfigure(0, weight=1)
        rail.grid_rowconfigure(5, weight=1)
        IconButton(rail, "panel", "展开或收起历史", self._toggle_history).grid(row=0, pady=(15, 20))
        self.development_flow_button = IconButton(
            rail, "code", "开发", lambda: self._select_flow(FlowKind.DEVELOPMENT))
        self.development_flow_button.grid(row=1, pady=5)
        self.incident_flow_button = IconButton(
            rail, "incident", "异常处理", lambda: self._select_flow(FlowKind.INCIDENT))
        self.incident_flow_button.grid(row=2, pady=5)
        self.knowledge_database_button = IconButton(
            rail, "book", "知识库管理", self._open_knowledge_management)
        self.knowledge_database_button.grid(row=3, pady=5)
        IconButton(rail, "chart", "任务概览", self._toggle_overview).grid(row=4, pady=5)
        self.log_button = IconButton(rail, "log", "本地日志", self._open_log_directory)
        self.log_button.grid(row=6, pady=5)
        self.model_config_button = IconButton(
            rail, "settings", "系统配置", lambda: self._open_system_settings("model"))
        self.model_config_button.grid(row=7, pady=(5, 16))
        self.sidebar_panel = tk.Frame(self.root, bg=COLORS["sidebar"], width=320)
        self.sidebar_panel.grid(row=0, column=1, sticky="nsew")
        self.sidebar_panel.grid_propagate(False)
        sidebar = self.sidebar_panel
        sidebar.grid_columnconfigure(0, weight=1)
        sidebar.grid_rowconfigure(5, weight=1)
        brand = tk.Frame(sidebar, bg=COLORS["sidebar"])
        brand.grid(row=0, column=0, sticky="ew", padx=20, pady=(22, 20))
        tk.Label(brand, image=self._brand_logo, text="ACE" if not self._brand_logo else "",
                 bg=COLORS["sidebar"], font=("Segoe UI", 17, "bold")).pack(side="left")
        tk.Label(brand, text="ACE", bg=COLORS["sidebar"], fg=COLORS["text"],
                 font=("Segoe UI", 15, "bold")).pack(side="left", padx=12)
        self.new_window_button = action_button(
            brand, "会话 ▾", self._show_session_menu, background=COLORS["sidebar"],
            active_background=COLORS["panel_hover"],
        )
        self.new_window_button.pack(side="right")
        Tooltip(self.new_window_button, "在当前工作台切换会话，后台任务继续运行")
        self.session_menu = tk.Menu(self.root, tearoff=False)
        self.project_row = tk.Frame(sidebar, bg=COLORS["sidebar"])
        self.project_row.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 12))
        self.project_row.grid_columnconfigure(0, weight=1)
        self.area_label = tk.Label(
            self.project_row, text="区域", bg=COLORS["sidebar"], fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9),
        )
        self.area_label.grid(row=0, sticky="w", pady=(0, 6))
        self.area_combo = RoundedButton(
            self.project_row, AREA_AUTO_LABEL, self._show_area_menu, foreground=COLORS["text"],
            background="#FFFFFF", active_background="#F5F6F8", anchor="w",
            outline="#BCC0C5", dropdown=True,
        )
        self.area_combo.grid(row=1, column=0, sticky="ew")
        self.area_combo.bind("<Down>", lambda _: self.area_combo.invoke())
        Tooltip(self.area_combo, "区域决定对话历史；切换区域需要新建或切换对话")
        self.area_var.trace_add(
            "write", lambda *_: self.area_combo.configure(text=self.area_var.get()),
        )
        self.new_task_button = RoundedButton(
            sidebar, "新建对话", self._new_task, background="#FCFCFD", foreground=COLORS["text"],
            active_background="#F1F3F6", anchor="w", outline="#A9ADB2",
        )
        self.new_task_button.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 12))
        search = tk.Frame(sidebar, bg=COLORS["sidebar"])
        search.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 18))
        search.grid_columnconfigure(1, weight=1)
        IconButton(search, "search", "搜索当前项目的对话",
                   lambda: self.history_search.focus_set()).grid(row=0, column=0)
        self.history_search = tk.Entry(search, textvariable=self.history_search_var,
                                      bg=COLORS["sidebar"], fg=COLORS["text"], relief="flat",
                                      font=("Microsoft YaHei UI", 10), width=1)
        self.history_search.grid(row=0, column=1, sticky="ew", padx=5)
        self.history_search_hint = tk.Label(
            self.history_search, text="搜索对话", bg=COLORS["sidebar"], fg=COLORS["subtle"],
            font=("Microsoft YaHei UI", 10), cursor="xterm")
        self.history_search_hint.place(x=2, y=0)
        self.history_search_hint.bind("<Button-1>", lambda _: self.history_search.focus_set())
        self.history_search.bind("<FocusIn>", lambda _: self.history_search_hint.place_forget())
        self.history_search.bind("<FocusOut>", lambda _: self._filter_history())
        Tooltip(self.history_search, "搜索对话标题 · 清空后恢复全部历史")
        self.history_search_var.trace_add("write", lambda *_: self._filter_history())
        tk.Label(sidebar, text="最近对话", fg=COLORS["muted"], bg=COLORS["sidebar"],
                 font=("Microsoft YaHei UI", 9)).grid(row=4, sticky="w", padx=22, pady=(0, 8))
        sessions_frame = tk.Frame(sidebar, bg=COLORS["sidebar"])
        sessions_frame.grid(row=5, sticky="nsew", padx=(16, 8), pady=(0, 16))
        sessions_frame.grid_columnconfigure(1, weight=1)
        sessions_frame.grid_rowconfigure(0, weight=1)
        self.sessions_list = tk.Listbox(
            sessions_frame, bg=COLORS["sidebar"], fg=COLORS["text"],
            selectbackground=COLORS["panel_hover"], selectforeground=COLORS["text"],
            borderwidth=0, highlightthickness=0, font=("Microsoft YaHei UI", 11),
            activestyle="none", exportselection=False, selectborderwidth=0, width=1)
        self.sessions_list.grid(row=0, column=1, sticky="nsew")
        self.history_indicators = HistoryIndicators(sessions_frame, self.sessions_list)
        self.history_indicators.grid(row=0, column=0, sticky="ns")
        Tooltip(self.history_indicators, self.history_indicators.hint)
        self.sessions_list.bind("<<ListboxSelect>>", self._select_session)
        self.sessions_list.bind("<Configure>", self._resize_history)
        scroll = SlimScrollbar(sessions_frame, command=self.sessions_list.yview)
        scroll.grid(row=0, column=2, sticky="ns")

        def history_scroll(first, last):
            scroll.set(first, last)
            self.history_indicators.paint()

        self.sessions_list.configure(yscrollcommand=history_scroll)
        tk.Label(sidebar, text="本地工作空间", fg=COLORS["subtle"], bg=COLORS["sidebar"],
                 font=("Microsoft YaHei UI", 9)).grid(row=6, sticky="w", padx=22, pady=(0, 20))

    def _build_conversation_area(self) -> None:
        main = tk.Frame(self.root, bg=COLORS["window"])
        main.grid(row=0, column=2, sticky="nsew", padx=0, pady=0)
        main.grid_columnconfigure(0, weight=1)
        main.grid_columnconfigure(1, minsize=0)
        main.grid_rowconfigure(1, weight=1)
        self.main_frame = main

        self.header_panel = GlassPanel(
            main,
            fill=COLORS["glass"],
            radius=0,
            padding=10,
            height=68,
        )
        self.header_panel.grid(row=0, column=0, columnspan=2, sticky="ew")
        header = self.header_panel.content
        header.grid_columnconfigure(0, weight=1)
        title_group = tk.Frame(header, bg=COLORS["glass"])
        title_group.grid(row=0, column=0, sticky="w", padx=(10, 12), pady=(6, 4))
        title_label = tk.Label(
            title_group, textvariable=self.task_title_var,
            font=("Microsoft YaHei UI", 11, "bold"), fg=COLORS["text"],
            bg=COLORS["glass"], anchor="w", width=1)
        title_label.pack(fill="x", expand=True)
        title_group.grid_configure(sticky="ew")
        Tooltip(title_label, self.task_title_var)
        title_label.configure(textvariable="")

        def fit_title(_event=None):
            title = self.task_title_var.get()
            font = tkfont.Font(font=title_label.cget("font"))
            limit = max(80, title_label.winfo_width()-4)
            while font.measure(title) > limit and len(title) > 1:
                title = title[:-2] + "…"
            title_label.configure(text=title)

        title_label.bind("<Configure>", fit_title)
        self.task_title_var.trace_add("write", lambda *_: fit_title())
        self.review_toggle = action_button(
            header, "查看对话", self._toggle_review, background=COLORS["surface"],
            active_background=COLORS["panel_hover"])
        self.review_toggle.grid(row=0, column=1, padx=8)
        self.review_toggle.grid_remove()
        self.status_badge = tk.Label(
            header,
            text="就绪",
            font=("Microsoft YaHei UI", 9, "bold"),
            fg=COLORS["muted"],
            bg=COLORS["surface_subtle"],
            padx=14,
            pady=8,
            highlightthickness=1,
            highlightbackground=COLORS["border_soft"],
        )
        self.status_badge.grid(row=0, column=2, sticky="e", padx=(0, 10), pady=4)

        self.conversation_panes = tk.PanedWindow(
            main, orient="horizontal", sashwidth=8, sashrelief="flat",
            borderwidth=0, bg=COLORS["border_soft"], opaqueresize=False,
        )
        self.conversation_panes.grid(row=1, column=0, sticky="nsew", padx=22)
        self.conversation_panes.bind("<Configure>", self._restore_review_split)
        self.conversation_panes.bind("<ButtonPress-1>", self._begin_review_drag)
        self.conversation_panes.bind("<ButtonRelease-1>", self._remember_review_split)
        chat = TranscriptPanel(
            self.conversation_panes, activity=self.activity_var, detail=self.activity_detail_var,
            workflow_detail=self.workflow_detail_var, open_analysis=self._open_analysis,
        )
        self._chat_renderer = chat.renderer
        self.token_var = chat.token_var
        self.activity_detail_label = chat.activity_detail_label
        self.activity_dot = chat.activity_dot
        self.activity_dot_oval = chat.activity_dot_oval
        self.activity_frame = chat.activity_frame
        self.activity_label = chat.activity_label
        self.activity_spinner = chat.activity_spinner
        self.latest_reply_button = chat.latest_reply_button
        self.transcript = chat.transcript
        self.transcript_panel = chat.transcript_panel
        self.workflow_detail_label = chat.workflow_detail_label
        self._select_all_transcript = chat._select_all_transcript

        review = ReviewPanels(
            self.conversation_panes, close_analysis=self._close_analysis,
            return_to_review=self._return_to_review,
            open_analysis=lambda: self._open_analysis(self._detail_key),
            toggle_review=self._toggle_review, approve=self._approve, reject=self._reject,
            replan=self._replan_recovery,
        )
        self._review_panels = review
        self.analysis_panel = review.analysis_panel
        self.analysis_review_button = review.analysis_review_button
        self.analysis_text = review.analysis_text
        self.approval_frame = review.approval_frame
        self.approval_issue = review.approval_issue
        self.approval_text = review.approval_text
        self.approval_title = review.approval_title
        self.approve_button = review.approve_button
        self.collapse_approval_button = review.collapse_approval_button
        self.detail_renderer = review.detail_renderer
        self.recovery_replan_button = review.recovery_replan_button
        self.reject_button = review.reject_button
        self.review_analysis_button = review.review_analysis_button

        composer = MessageComposer(
            main, attachment_status=self.attachment_status_var,
            remediate=self._start_incident_remediation,
            resume_trace=self._resume_recovery, finish_trace=self._finish_incident_trace,
            toggle_details=self._toggle_incident_details,
            clear_attachments=self._clear_pending_attachments, show_context=self._show_context_menu,
            open_model=lambda: self._open_system_settings("model"), send=self._send_message,
            stop=self._request_stop, sync_git=self._sync_git, publish_git=self._publish_git,
            open_projects=self._open_project_picker,
            leave_projects=self._schedule_project_picker_close,
        )
        self.clarify_frame = composer.clarify_frame
        self.attachment_frame = composer.attachment_frame
        self.attachment_tiles = composer.attachment_tiles
        self.composer_panel = composer.composer_panel
        self.context_button = composer.context_button
        self.git_publish_button = composer.git_publish_button
        self.git_sync_button = composer.git_sync_button
        self.incident_actions = composer.incident_actions
        self.trace_controls = composer.trace_controls
        self.trace_continue = composer.trace_continue
        self.trace_finish = composer.trace_finish
        self.trace_hint = composer.trace_hint
        self.incident_details_button = composer.incident_details_button
        self.model_shortcut = composer.model_shortcut
        self.project_chip = composer.project_chip
        self.prompt_input = composer.prompt_input
        self.prompt_placeholder = composer.prompt_placeholder
        self.remediation_button = composer.remediation_button
        self.send_button = composer.send_button
        self.stop_button = composer.stop_button
        self.prompt_placeholder.bind("<Button-1>", self._focus_prompt)
        self.prompt_input.bind("<FocusIn>", self._hide_prompt_placeholder, add="+")
        self.prompt_input.bind("<FocusOut>", self._restore_prompt_placeholder, add="+")
        self.prompt_input.bind("<KeyPress>", self._hide_prompt_placeholder, add="+")
        self.prompt_input.bind("<Return>", self._on_return)
        self.prompt_input.bind("<Control-Return>", self._on_control_return)
        self.prompt_input.bind("<<Paste>>", self._on_prompt_paste, add="+")
        self.prompt_input.bind("<<Modified>>", self._resize_prompt, add="+")
        self.prompt_input.bind("<Configure>", self._resize_prompt, add="+")
        self.attachment_tiles.bind("<Configure>", self._layout_attachment_tiles)

        self._build_overview_panel(main)
        self.overview_panel.grid_remove()

        self.footer_panel = GlassPanel(
            main,
            fill=COLORS["glass_floating"],
            radius=0,
            padding=0,
            autosize_height=True,
        )
        self.footer_panel.grid(
            row=4,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(0, 0),
        )
        footer = self.footer_panel.content
        footer.grid_columnconfigure(0, weight=1)
        tk.Label(
            footer,
            textvariable=self.status_var,
            font=("Microsoft YaHei UI", 8),
            fg=COLORS["muted"],
            bg=COLORS["glass_floating"],
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=(12, 8), pady=2)
        tk.Label(
            footer,
            text="本地执行 · 过程可追溯 · 中断可恢复",
            font=("Microsoft YaHei UI", 8),
            fg=COLORS["muted"],
            bg=COLORS["glass_floating"],
        ).grid(row=0, column=1, sticky="e", padx=(8, 12), pady=2)

    def _build_overview_panel(self, main: tk.Frame) -> None:
        """Build a real-data operational overview inspired by the visual reference."""

        self.overview_panel = GlassPanel(
            main,
            fill=COLORS["glass"],
            radius=24,
            padding=16,
            width=318,
        )
        self.overview_panel.grid(
            row=1,
            column=1,
            rowspan=3,
            sticky="nsew",
            pady=(14, 10),
        )
        overview = self.overview_panel.content
        overview.grid_columnconfigure(0, weight=1)
        overview.grid_rowconfigure(3, weight=1)

        tk.Label(
            overview,
            text="任务概览",
            font=("Microsoft YaHei UI", 12, "bold"),
            fg=COLORS["text"],
            bg=COLORS["glass"],
        ).grid(row=0, column=0, sticky="w", padx=2, pady=(2, 12))

        metrics = tk.Frame(overview, bg=COLORS["glass"])
        metrics.grid(row=1, column=0, sticky="ew")
        for column in (0, 1):
            metrics.grid_columnconfigure(column, weight=1, uniform="overview")
        self._overview_metric(metrics, 0, 0, "今日任务", self.overview_today_var)
        self._overview_metric(metrics, 0, 1, "已完成", self.overview_completed_var)
        self._overview_metric(metrics, 1, 0, "进行中", self.overview_active_var)
        self._overview_metric(metrics, 1, 1, "完成率", self.overview_rate_var)

        trend = tk.Frame(overview, bg=COLORS["glass"])
        trend.grid(row=2, column=0, sticky="ew", pady=(18, 12))
        trend.grid_columnconfigure(0, weight=1)
        tk.Label(
            trend,
            text="任务趋势 · 近 7 天",
            font=("Microsoft YaHei UI", 9, "bold"),
            fg=COLORS["text"],
            bg=COLORS["glass"],
        ).grid(row=0, column=0, sticky="w", pady=(0, 7))
        self.trend_canvas = tk.Canvas(
            trend,
            height=126,
            bg=COLORS["glass_floating"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            borderwidth=0,
        )
        self.trend_canvas.grid(row=1, column=0, sticky="ew")
        self.trend_canvas.bind("<Configure>", lambda _event: self._draw_task_trend())

        runtime = tk.Frame(
            overview,
            bg=COLORS["glass_floating"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        runtime.grid(row=3, column=0, sticky="nsew", pady=(0, 2))
        runtime.grid_columnconfigure(1, weight=1)
        runtime.grid_rowconfigure(5, weight=1)
        tk.Label(
            runtime,
            text="运行状态",
            font=("Microsoft YaHei UI", 10, "bold"),
            fg=COLORS["text"],
            bg=COLORS["glass_floating"],
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(12, 8))
        self.engine_health_label = self._runtime_status_row(
            runtime, 1, "本地引擎", self.engine_health_var
        )
        self.knowledge_health_label = self._runtime_status_row(
            runtime, 2, "项目知识", self.knowledge_health_var
        )
        self.model_health_label = self._runtime_status_row(
            runtime, 3, "模型服务", self.model_health_var
        )
        self.database_health_label = self._runtime_status_row(
            runtime, 4, "SQL Server", self.database_health_var
        )
        tk.Label(
            runtime,
            text="本机状态 · 不包含远端实时健康探测",
            font=("Microsoft YaHei UI", 7),
            fg=COLORS["subtle"],
            bg=COLORS["glass_floating"],
        ).grid(row=6, column=0, columnspan=2, sticky="s", padx=12, pady=(10, 12))

    @staticmethod
    def _overview_metric(
        parent: tk.Frame,
        row: int,
        column: int,
        title: str,
        variable: tk.StringVar,
    ) -> None:
        card = tk.Frame(
            parent,
            bg=COLORS["glass_floating"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        card.grid(
            row=row,
            column=column,
            sticky="nsew",
            padx=(0, 5) if column == 0 else (5, 0),
            pady=(0, 5) if row == 0 else (5, 0),
        )
        tk.Label(
            card,
            text=title,
            font=("Microsoft YaHei UI", 8),
            fg=COLORS["muted"],
            bg=COLORS["glass_floating"],
        ).pack(anchor="w", padx=12, pady=(10, 1))
        tk.Label(
            card,
            textvariable=variable,
            font=("Segoe UI Variable Display", 17, "bold"),
            fg=COLORS["text"],
            bg=COLORS["glass_floating"],
        ).pack(anchor="w", padx=12, pady=(0, 10))

    @staticmethod
    def _runtime_status_row(
        parent: tk.Frame,
        row: int,
        label: str,
        variable: tk.StringVar,
    ) -> tk.Label:
        tk.Label(
            parent,
            text=label,
            font=("Microsoft YaHei UI", 8),
            fg=COLORS["muted"],
            bg=COLORS["glass_floating"],
        ).grid(row=row, column=0, sticky="w", padx=12, pady=5)
        status_label = tk.Label(
            parent,
            textvariable=variable,
            font=("Microsoft YaHei UI", 8, "bold"),
            fg=COLORS["success"],
            bg=COLORS["glass_floating"],
        )
        status_label.grid(row=row, column=1, sticky="e", padx=12, pady=5)
        return status_label

    def _refresh_overview(
        self,
        sessions: list[SessionSummary] | None = None,
    ) -> None:
        """Refresh dashboard values from durable sessions and local configuration."""

        if sessions is not None:
            self._recent_sessions = sessions
            ids = {item.id for item in sessions}
            self._history_label_cache = {
                key: value for key, value in self._history_label_cache.items() if key in ids
            }
        sessions = self._recent_sessions
        today = datetime.now().astimezone().date()
        completed = sum(
            item.status in {AgentStatus.COMPLETED, IncidentStatus.COMPLETED} for item in sessions
        )
        failed = sum(
            item.status in {AgentStatus.FAILED, IncidentStatus.FAILED} for item in sessions
        )
        active = max(0, len(sessions) - completed - failed)
        today_count = sum(item.created_at.astimezone().date() == today for item in sessions)
        rate = round(completed / len(sessions) * 100) if sessions else 0
        self.overview_today_var.set(str(today_count))
        self.overview_completed_var.set(str(completed))
        self.overview_active_var.set(str(active))
        self.overview_rate_var.set(f"{rate}%")

        dates = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
        self._trend_counts = [
            sum(item.created_at.astimezone().date() == day for item in sessions) for day in dates
        ]
        self._draw_task_trend()

        try:
            knowledge_count = len(self.projects)
        except Exception:
            knowledge_count = 0
        self.knowledge_health_var.set(
            f"已连接 · {knowledge_count} 项" if knowledge_count else "未配置"
        )
        self.knowledge_health_label.configure(
            fg=COLORS["success"] if knowledge_count else COLORS["muted"]
        )

        if self._model_state is None:
            try:
                self._model_state = self.setup_service.inspect()
                self._sync_model_shortcut()
            except Exception:
                self._model_state = None
        model_ready = self._model_state is not None and self._model_state.ready
        self.model_health_var.set("可用" if model_ready else "未配置")
        self.model_health_label.configure(fg=COLORS["success"] if model_ready else COLORS["muted"])

        if self._database_ready_cache is None:
            try:
                self._database_ready_cache = self.sqlserver_service.inspect().configured
            except Exception:
                self._database_ready_cache = False
        database_ready = self._database_ready_cache
        database_label = "已配置" if database_ready else "未配置"
        if hasattr(self.sqlserver_service, "settings"):
            try:
                sources = DataSourceService(self.sqlserver_service.settings)
                if sources.path.exists():
                    binding = sources.load().projects.get(self._flow_projects.get(self.flow))
                    count = len(binding.source_ids) if binding is not None else 0
                    database_ready = bool(count)
                    database_label = f"项目已绑定 · {count} 个" if count else "项目未绑定"
            except Exception:
                database_ready = False
                database_label = "数据源配置异常"
        self.database_health_var.set(database_label)
        self.database_health_label.configure(
            fg=COLORS["success"] if database_ready else COLORS["muted"]
        )

    def _draw_task_trend(self) -> None:
        if not hasattr(self, "trend_canvas"):
            return
        canvas = self.trend_canvas
        canvas.delete("all")
        width = max(canvas.winfo_width(), 240)
        height = max(canvas.winfo_height(), 126)
        left, top, right, bottom = 16, 18, width - 16, height - 24
        for index in range(3):
            y = top + (bottom - top) * index / 2
            canvas.create_line(left, y, right, y, fill="#E3EAF3", width=1)
        maximum = max(max(self._trend_counts, default=0), 1)
        step = (right - left) / 6
        points: list[float] = []
        for index, count in enumerate(self._trend_counts):
            x = left + index * step
            y = bottom - (bottom - top) * count / maximum
            points.extend([x, y])
        if points:
            fill_points = [left, bottom, *points, right, bottom]
            canvas.create_polygon(fill_points, fill="#E7F0FF", outline="")
            canvas.create_line(*points, fill=COLORS["accent"], width=2, smooth=True)
            for index in range(0, len(points), 2):
                canvas.create_oval(
                    points[index] - 3,
                    points[index + 1] - 3,
                    points[index] + 3,
                    points[index + 1] + 3,
                    fill=COLORS["accent"],
                    outline="#FFFFFF",
                    width=1,
                )
        for offset in (6, 3, 0):
            x = left + (6 - offset) * step
            label = (datetime.now().astimezone().date() - timedelta(days=offset)).strftime("%m-%d")
            canvas.create_text(
                x,
                height - 10,
                text=label,
                fill=COLORS["subtle"],
                font=("Segoe UI", 7),
            )

    def _toggle_history(self) -> None:
        self._history_hidden = bool(self.sidebar_panel.winfo_manager())
        self._update_responsive_layout()

    def _toggle_overview(self) -> None:
        self._overview_visible = not self._overview_visible
        self._update_responsive_layout()

    def _toggle_review(self) -> None:
        self._remember_review_split()
        if self._detail_visible:
            self._return_to_review()
            return
        self._review_reading = not self._review_reading
        self._update_responsive_layout()

    def _open_analysis(self, key: str | None) -> None:
        if key is None:
            key = next(reversed(self._chat_renderer.analysis_sections), None)
        if key not in self._chat_renderer.analysis_sections:
            return
        self._detail_anchor = self._chat_renderer.reading_anchor("analysis:" + key)
        self._detail_key = key
        self._detail_task_id = self.session_id or self._active_task_id
        self._detail_visible = True
        self._update_responsive_layout()
        self._render_analysis_detail(reset=True)

    def _render_analysis_detail(self, *, reset=False) -> None:
        section = self._chat_renderer.analysis_sections.get(self._detail_key)
        if not section:
            return
        if section.steps:
            self.detail_renderer.analysis_sections = {section.key: section}
            if reset:
                self.detail_renderer.expanded = {
                    "analysis-step:" + step.key for step in section.steps
                    if step.source in {"模型判断", "模型公开说明"}
                }
            self.detail_renderer.expanded.add("analysis:" + section.key)
            self.detail_renderer.render([("analysis", section.key)], preserve_scroll=not reset)
            if reset:
                self.analysis_text.yview_moveto(0)
        else:
            self.detail_renderer.render([])
            self.analysis_text.configure(state="normal")
            self.analysis_text.insert("end", self._chat_renderer.summary(section.key),
                                      "chat_muted")
            self.analysis_text.configure(state="disabled")

    def _close_analysis(self) -> None:
        self._detail_visible = False
        self._review_reading = False
        self._update_responsive_layout()
        self._chat_renderer.restore_anchor(self._detail_anchor)

    def _return_to_review(self) -> None:
        self._detail_visible = False
        self._review_reading = True
        self._update_responsive_layout()

    def _begin_review_drag(self, event) -> None:
        self._sash_dragging = bool(self.conversation_panes.identify(event.x, event.y))

    def _remember_review_split(self, _event=None) -> None:
        """只记录双栏状态的比例，折叠或窄窗口不会覆盖用户的宽度选择。"""
        if _event is not None:
            # Tk 在控件绑定之后才把拖动预览应用到实际面板。
            self.root.after_idle(self._remember_review_split)
            return
        self._sash_dragging = False
        if len(self.conversation_panes.panes()) == 2:
            width = self.conversation_panes.winfo_width()
            if width > 1:
                self._review_split = self.conversation_panes.sash_coord(0)[0] / width

    def _restore_review_split(self, _event=None) -> None:
        if _event is not None:
            if not self._sash_dragging and not self._sash_restore_pending:
                self._sash_restore_pending = True
                self.root.after_idle(self._restore_review_split)
            return
        self._sash_restore_pending = False
        if self._sash_dragging or len(self.conversation_panes.panes()) != 2:
            return
        width = self.conversation_panes.winfo_width()
        if width > 560:
            position = max(280, min(width - 288, round(width * self._review_split)))
            if self.conversation_panes.sash_coord(0)[0] != position:
                self.conversation_panes.sash_place(0, position, 0)

    def _update_responsive_layout(self, event=None) -> None:
        if event is not None:
            if event.widget is self.root and event.width != self._responsive_width:
                if not self._layout_pending:
                    self._layout_pending = True
                    self.root.after_idle(self._update_responsive_layout)
            return
        self._layout_pending = False
        if not hasattr(self, "overview_panel"):
            return
        width = self.root.winfo_width()
        self._responsive_width = width
        hidden = self._history_hidden if self._history_hidden is not None else width < 1100
        if hidden:
            self.sidebar_panel.grid_remove()
        else:
            self.sidebar_panel.grid()
        self.root.grid_columnconfigure(1, minsize=0 if hidden else 320)
        available = width - 60 - (0 if hidden else 320)
        self.composer_panel.grid_configure(columnspan=2, padx=22)
        self.header_panel.grid_configure(columnspan=2)
        self.footer_panel.grid_configure(columnspan=2)
        self.overview_panel.grid_remove()
        self.main_frame.grid_columnconfigure(0, weight=1)
        self.main_frame.grid_columnconfigure(1, weight=0, minsize=0)
        if hasattr(self, "_chat_renderer") and self._chat_renderer.analysis_sections:
            self.review_analysis_button.grid(row=0, column=1, padx=4)
        else:
            self.review_analysis_button.grid_remove()
        if self._approval_visible:
            self.analysis_review_button.pack(side="right", padx=3)
            self.review_toggle.grid()
            recovery = (self._displayed_session is not None
                        and self._displayed_session.task_state in {
                            TaskState.PAUSED, TaskState.RECOVERY_REQUIRED,
                        })
            panel = "恢复" if recovery else "方案"
            self.review_toggle.configure(text=(
                f"收起{panel}" if self._review_reading and not self._detail_visible
                else "查看恢复" if recovery else "查看方案 · 待处理"
            ))
            self.collapse_approval_button.configure(text="收起")
            self.analysis_review_button.configure(text="查看恢复" if recovery else "待审批方案")
            self._review_panels.layout_controls()
        else:
            self.analysis_review_button.pack_forget()
            self.review_toggle.grid_remove()
            if self._overview_visible and available >= 900:
                self.overview_panel.grid()
                self.main_frame.grid_columnconfigure(1, minsize=320)
        show_review = self._approval_visible and self._review_reading
        side = self.analysis_panel if self._detail_visible else (
            self.approval_frame if show_review else None
        )
        # 分隔栏内只需容纳对话与详情的最小可读宽度。
        together = (self.conversation_panes.winfo_width() >= 650 if self._detail_visible
                    else available >= 1000)
        desired = ((self.transcript_panel, side) if side is not None and together
                   else (side,) if side is not None else (self.transcript_panel,))
        # 只在显示组合变化时重新挂载，进度刷新不会重置分隔位置或阅读位置。
        if desired != self._review_layout:
            self._remember_review_split()
            for pane in self.conversation_panes.panes():
                self.conversation_panes.forget(pane)
            for pane in desired:
                self.conversation_panes.add(pane, minsize=280, stretch="always")
            self._review_layout = desired
            self.root.after_idle(self._restore_review_split)

    def _resize_prompt(self, _event=None) -> None:
        # 只改变输入展示尺寸；保留正文、快捷键和发送协议。
        if self.prompt_input.edit_modified():
            self.prompt_input.edit_modified(False)
        try:
            rows = self.prompt_input.count("1.0", "end", "displaylines")
            height = max(2, min(7, rows[0] if rows else 2))
            if int(self.prompt_input.cget("height")) != height:
                self.prompt_input.configure(height=height)
        except tk.TclError:
            return
        if self.prompt_input.get("1.0", "end-1c"):
            self.prompt_placeholder.place_forget()
        self._update_resume_caption()

    def _update_resume_caption(self) -> None:
        session = self._displayed_session
        if (self._busy or not isinstance(session, IncidentSession) or session.id != self.session_id
                or not workflow_actions(session).can_resume):
            return
        draft = self._pending_attachments or self.prompt_input.get("1.0", "end-1c").strip()
        label = "补充并继续" if draft else "继续调查"
        if self.send_button.cget("text") != label:
            self.send_button.configure(text=label)

    def _show_context_menu(self) -> None:
        menu = PopupMenu(self.context_button, above=True, return_focus=self.prompt_input)
        menu.add_item("添加图片…", self._choose_images, enabled=not self._busy)
        menu.add_item("选择文件…", self._choose_files, enabled=not self._busy)
        menu.add_item("粘贴截图", lambda: self._on_prompt_paste(None), enabled=not self._busy)
        menu.add_separator()
        for label, button in (("更新代码", self.git_sync_button),
                              ("提交并推送", self.git_publish_button)):
            menu.add_item(label, button.invoke, enabled=str(button.cget("state")) != "disabled")
        menu.add_item("项目知识", self._open_knowledge_management, enabled=not self._busy)
        menu.show()

    @property
    def _history_key(self) -> str | None:
        if self.session_id:
            return self.session_id
        if self._task_operation and self._active_task_id:
            return self._active_task_id
        # 临时键只在桌面进程内导航，永远不传入任务 API。
        return f"pending:{id(self)}" if self._pending_history_title else None

    def _history_scope(self):
        return self.flow, self._flow_areas[self.flow]

    def _update_open_histories(self, session=None) -> None:
        """将本轮的临时行或刚取得的正式快照同步给同区域的会话页。"""
        summary = SessionSummary.from_session(session) if session is not None else None
        for page in self._conversations.in_scope(self._history_scope()):
            if summary is not None:
                if page._history_updates is not None:
                    page._history_updates[summary.id] = summary
                page._recent_sessions = [summary, *(row for row in page._recent_sessions
                                                    if row.id != summary.id)]
                if page is self or page._overview_visible:
                    page._refresh_overview()
            page._filter_history(reveal_current=page is self)

    def _history_activity(self) -> str | None:
        if self._history_failed:
            return "failed"
        if not self._busy or not self._task_operation:
            return None
        phase = self._progress_event.phase if self._progress_event else None
        if phase in {ProgressPhase.QUEUED, ProgressPhase.WAITING_INPUT,
                     ProgressPhase.WAITING_APPROVAL, ProgressPhase.FAILED, ProgressPhase.COMPLETED}:
            return phase.value
        return "running"

    def _resize_history(self, event) -> None:
        width = max(20, event.width - 8)
        if self._history_metrics and width == self._history_metrics[0]:
            return
        if self._history_resize_job is None:
            self._history_resize_job = self.sessions_list.after_idle(self._filter_history)

    def _filter_history(self, *, reveal_current=True) -> None:
        if self._history_resize_job is not None:
            self.sessions_list.after_cancel(self._history_resize_job)
            self._history_resize_job = None
        if not hasattr(self, "sessions_list"):
            return
        query = self.history_search_var.get().strip().casefold()
        if not query and self.root.focus_get() != self.history_search:
            self.history_search_hint.place(x=2, y=0)
        else:
            self.history_search_hint.place_forget()
        rows = {item.id: item.title for item in self._recent_sessions}
        # 首次任务返回前，左栏直接引用其页面。已入库的同行始终以任务 ID 合并。
        peers = self._conversations.in_scope(self._history_scope())
        pending = {page._history_key: page._pending_history_title for page in reversed(peers)
                   if page._pending_history_title}
        titles = {**pending, **rows}
        top_key = None
        if not reveal_current and self._session_ids:
            top_key = self._session_ids[self.sessions_list.nearest(0)]
        self._session_ids = [key for key, title in titles.items()
                             if not query or query in title.casefold()]
        self.sessions_list.delete(0, "end")
        title_font = tkfont.Font(font=self.sessions_list.cget("font"))
        width = max(20, self.sessions_list.winfo_width() - 8)
        if self.sessions_list.winfo_width() <= 1:
            width = 230
        metrics = (width, tuple(title_font.actual().items()), title_font.metrics("linespace"))
        if self._history_metrics != metrics:
            self._history_metrics = metrics
            self._history_label_cache.clear()
        for key in self._session_ids:
            raw = titles[key]
            cached = self._history_label_cache.get(key)
            if cached is None or cached[0] != raw:
                title = " ".join(raw.lstrip().partition("\n")[0].split()) or "未命名对话"
                label = _fit_sidebar_title(title, title_font, width)
                self._history_label_cache[key] = raw, label
            self.sessions_list.insert("end", self._history_label_cache[key][1])
        self.history_indicators.keys = self._session_ids
        self.history_indicators.states = {row.id: row.task_state for row in self._recent_sessions}
        for page in peers:
            state = page._history_activity()
            if state and page._history_key:
                self.history_indicators.states[page._history_key] = state
        self.history_indicators.paint()
        if self._history_key in self._session_ids:
            index = self._session_ids.index(self._history_key)
            self.sessions_list.selection_set(index)
            if reveal_current:
                self.sessions_list.see(index)
        if top_key in self._session_ids:
            self.sessions_list.yview(self._session_ids.index(top_key))

    def _select_flow(self, flow: FlowKind) -> None:
        if flow == self.flow:
            return
        if flow == FlowKind.INCIDENT and self.incident_application is None:
            messagebox.showerror(
                "异常流程不可用",
                "当前客户端实例没有配置异常处理应用。",
                parent=self.root,
            )
            return
        if self._conversation_in_use():
            self._open_task_window(flow=flow)
            return
        self._clear_pending_attachments()
        self._show_incident_details = False
        self._flow_session_ids[self.flow] = self.session_id
        self.flow = flow
        self.session_id = self._flow_session_ids[flow]
        self._reset_progress_display()
        self._hide_approval()
        self._refresh_flow_presentation()
        self._load_recent_sessions(select_current=bool(self.session_id))
        if self.session_id:
            try:
                self._render_active_session(self._active_application().get_session(self.session_id))
            except Exception as exc:
                self.session_id = None
                self.status_var.set(f"读取会话失败：{exc}")
                self._render_welcome()
        else:
            self._render_welcome()
        self._sync_controls()

    def _refresh_flow_presentation(self) -> None:
        is_development = self.flow == FlowKind.DEVELOPMENT
        self.development_flow_button.set_selected(is_development)
        self.incident_flow_button.set_selected(not is_development)
        self.flow_caption_var.set(
            "开发流程 · AI 工程工作台" if is_development else "异常处理 · 页面与业务数据联合诊断"
        )
        self.new_task_button.configure(text="新建开发任务" if is_development else "新建异常诊断")
        self.prompt_placeholder.configure(text=self._default_prompt_placeholder_text())
        self._refresh_area_options()
        self._refresh_project_options()

    def _reset_progress_display(self) -> None:
        self._progress_animation_token += 1
        self._progress_event = None
        self._pending_progress_event = None
        self._progress_changed_at = 0.0
        self.activity_var.set("等待新任务" if self.session_id is None else "会话已载入")
        self.workflow_detail_var.set("模型判断推进条件，系统控制执行边界")
        self.activity_detail_var.set(
            "开发流程已就绪" if self.flow == FlowKind.DEVELOPMENT else "异常处理流程已就绪"
        )
        if hasattr(self, "activity_label"):
            self._set_progress_text_color(COLORS["text"])

    def _default_prompt_placeholder_text(self) -> str:
        return (
            "描述任务目标、约束条件，以及相关文件或页面线索…"
            if self.flow == FlowKind.DEVELOPMENT
            else "描述异常及页面、接口、任务或数据对象线索，也可粘贴截图…"
        )

    def _knowledge_domain(self) -> KnowledgeDomain:
        return (
            KnowledgeDomain.DEVELOPMENT
            if self.flow == FlowKind.DEVELOPMENT
            else KnowledgeDomain.INCIDENT
        )

    def _load_areas(self) -> list:
        try:
            return self.workspace_service.list_areas()
        except WorkspaceConfigError:
            return []

    def _refresh_project_options(self) -> None:
        self.projects = self.workspace_service.list_projects()
        area_id = self._flow_areas[self.flow]
        candidates = self._area_candidates(area_id) if area_id else self.projects
        if area_id:
            # 区域流程在区域内调查多个项目，主项目由优先顺序决定。
            preferred = self._flow_preferred[self.flow]
            project = next(
                (item for item in candidates if item.id in preferred),
                candidates[0] if candidates else None,
            )
        else:
            project = next(
                (item for item in candidates if item.id == self._flow_projects[self.flow]), None,
            )
            if project is None and candidates:
                project = candidates[0]
        session = self._current_session()
        if isinstance(session, (AgentSession, IncidentSession)) and session.project:
            project = next(
                (item for item in self.projects if item.id == session.project), project,
            )
        self.project_var.set(project.name if project else "")
        self._flow_projects[self.flow] = project.id if project else ""
        self._refresh_project_path()
        if hasattr(self, "knowledge_health_label"):
            self._refresh_overview()
        self._refresh_project_chip()

    def _current_area(self):
        area_id = self._flow_areas[self.flow]
        return next((area for area in self.areas if area.id == area_id), None)

    def _area_candidates(self, area_id: str | None = None) -> list:
        area_id = area_id or self._flow_areas[self.flow]
        if not area_id:
            return []
        try:
            return self.workspace_service.available_area_projects(area_id)
        except (WorkspaceConfigError, ValueError):
            return []

    def _primary_area_project(self):
        candidates = self._area_candidates()
        if not candidates:
            return None
        by_id = {project.id: project for project in candidates}
        for project_id in self._flow_preferred[self.flow]:
            if project_id in by_id:
                return by_id[project_id]
        return candidates[0]

    def _refresh_area_options(self) -> None:
        self.areas = self._load_areas()
        area = self._current_area()
        if area is None:
            self._flow_areas[self.flow] = ""
            self.area_var.set(AREA_AUTO_LABEL)
        else:
            self.area_var.set(area.name)
        self._refresh_project_chip()

    def _show_area_menu(self) -> None:
        if self.session_id is not None or self._busy:
            self.status_var.set("当前会话已锁定区域；可切换历史会话或新建对话后切换。")
            self.area_var.set(self._current_area().name if self._current_area()
                              else AREA_AUTO_LABEL)
            return
        menu = PopupMenu(self.area_combo, width=self.area_combo.winfo_width())
        menu.add_item(
            AREA_AUTO_LABEL, lambda: self._on_area_selected(""),
            selected=not self._flow_areas[self.flow],
        )
        for area in self.areas:
            menu.add_item(
                area.name, lambda name=area.name: self._on_area_selected(name),
                selected=area.id == self._flow_areas[self.flow],
            )
        menu.show()

    def _on_area_selected(self, selection: str) -> None:
        area = next((item for item in self.areas if item.name == selection), None)
        area_id = area.id if area is not None else ""
        if area_id == self._flow_areas[self.flow]:
            return
        self._flow_areas[self.flow] = area_id
        self._flow_preferred[self.flow] = []
        self._flow_projects[self.flow] = ""
        self.session_id = None
        self._flow_session_ids[self.flow] = None
        self._refresh_area_options()
        self._refresh_project_options()
        self._load_recent_sessions()
        if area_id and self._primary_area_project() is None:
            self.status_var.set("所选区域没有可用的项目目录，请先在系统配置的项目维护中检查路径。")
        self._sync_controls()

    def _open_area_editor(self, parent: tk.Misc | None = None) -> None:
        if self._area_editor is not None and self._area_editor.window.winfo_exists():
            self._area_editor.window.lift()
            self._area_editor.window.focus_force()
            return
        try:
            catalog = DataSourceService(self.sqlserver_service.settings).load()
            sources_by_project = {
                project_id: set(binding.source_ids)
                for project_id, binding in catalog.projects.items()
            }
        except Exception:
            sources_by_project = {}
        self._area_editor = AreaEditorDialog(
            parent or self.root, self.workspace_service, self.projects,
            on_saved=self._on_areas_changed,
            sources_by_project=sources_by_project,
            affected_tasks=self._area_affected_tasks,
        )

    def _area_affected_tasks(self, area_id: str, project_ids: set[str]) -> int:
        """解绑前统计引用这些项目的诊断/开发会话数量。"""
        total = 0
        for application in (self.application, self.incident_application):
            if application is None:
                continue
            list_sessions = getattr(application, "list_sessions", None)
            if list_sessions is None:
                continue
            try:
                sessions = list_sessions()
            except Exception:
                continue
            total += sum(
                1 for session in sessions
                if getattr(session, "area_id", None) == area_id
                and project_ids & set(getattr(session, "project_roots", {}) or {})
            )
        return total

    def _on_areas_changed(self) -> None:
        self.areas = self._load_areas()
        self._refresh_area_options()
        self._refresh_project_options()
        self._sync_controls()
        if (self._settings_dialog is not None
                and self._settings_dialog.window.winfo_exists()):
            self._settings_dialog.refresh_areas()

    def _current_session(self) -> AgentSession | IncidentSession | None:
        session = self._displayed_session
        if session is not None and session.id != self.session_id:
            return None
        return session

    def _project_multi_select(self, session=None) -> bool:
        if isinstance(session, (AgentSession, IncidentSession)):
            return bool(session.area_id)
        return bool(self._flow_areas[self.flow])

    def _project_scope_editable(self, session=None) -> bool:
        if self._busy:
            return False
        if self.session_id is None:
            return True
        session = session if session is not None else self._current_session()
        return bool(
            isinstance(session, (AgentSession, IncidentSession))
            and getattr(session, "area_id", None)
        )

    def _project_candidates(self) -> list:
        area = self._current_area()
        return self._area_candidates(area.id) if area is not None else self.projects

    def _project_picker_state(self) -> ProjectPickerState:
        area = self._current_area()
        session = self._current_session()
        editable = self._project_scope_editable(session)
        locked = not editable
        multi = self._project_multi_select(session)
        candidates = self._project_candidates()
        candidate_ids = {item.id for item in candidates}
        if isinstance(session, (AgentSession, IncidentSession)):
            primary = session.project or ""
            preferred = (
                [item for item in session.preferred_project_ids if item in candidate_ids]
                if multi else ([primary] if primary in candidate_ids else [])
            )
        else:
            primary = self._flow_projects[self.flow]
            preferred = (
                [item for item in self._flow_preferred[self.flow] if item in candidate_ids]
                if multi else ([primary] if primary in candidate_ids else [])
            )
        rows: list[ProjectPickerRow] = []
        if multi:
            rows.append(ProjectPickerRow(
                PROJECT_AUTO_KEY, "自动（按区域优先级选择）", "", not preferred, "radio",
                not locked,
            ))
        for project in candidates:
            checked = project.id in preferred if multi else project.id == primary
            rows.append(ProjectPickerRow(
                project.id, project.name, Path(project.path).name, checked,
                "check" if multi else "radio", not locked,
            ))
        if locked and isinstance(session, IncidentSession) and session.area_id:
            footer = self._session_scope_summary(session)
        elif locked and self._busy:
            footer = "任务执行中；结束后可调整优先项目。"
        elif locked:
            footer = "本会话主项目已固定；新建对话后可切换项目或区域。"
        elif multi and self.session_id is not None:
            footer = f"优先 {len(preferred)}/{len(candidates)} 个项目 · 修改作用于下一轮"
        elif multi:
            footer = f"已优先选择 {len(preferred)} / {len(candidates)} 个项目"
        elif not candidates:
            footer = "尚未配置项目，请在系统配置 › 项目维护中新增。"
        else:
            footer = "一次任务只使用一个项目。"
        title = f"项目范围 · {area.name}" if area is not None else "项目范围 · 全部项目"
        return ProjectPickerState(title=title, rows=rows, footer=footer, read_only=locked)

    def _open_project_picker(self, pinned: bool) -> None:
        chip = getattr(self, "project_chip", None)
        if chip is None:
            return
        if (pinned and self._project_picker is not None
                and self._project_picker.visible and self._project_picker.pinned):
            self._project_picker.hide()
            return
        if self._project_picker is None:
            self._project_picker = ProjectPicker(
                self.root,
                provide=self._project_picker_state,
                on_toggle=self._toggle_project,
            )
        self._project_picker.show(chip, pinned=pinned)

    def _schedule_project_picker_close(self) -> None:
        if self._project_picker is not None:
            self._project_picker.schedule_close()

    def _toggle_project(self, key: str) -> None:
        state = self._project_picker_state()
        if state.read_only:
            return
        row = next((item for item in state.rows if item.key == key), None)
        if row is None:
            return
        session = self._current_session()
        if (
            self.session_id is not None
            and isinstance(session, (AgentSession, IncidentSession))
        ):
            if not self._project_multi_select(session):
                return
            if key == PROJECT_AUTO_KEY:
                selected: list[str] = []
            else:
                chosen = {
                    project_id for project_id in session.preferred_project_ids
                    if project_id != key
                }
                if not row.checked:
                    chosen.add(key)
                order = {
                    project.id: index
                    for index, project in enumerate(self._project_candidates())
                }
                selected = sorted(
                    chosen, key=lambda project_id: order.get(project_id, len(order)),
                )
            self._update_project_scope(selected)
            return
        if key == PROJECT_AUTO_KEY:
            self._flow_preferred[self.flow] = []
        elif self._project_multi_select():
            selected = {item for item in self._flow_preferred[self.flow] if item != key}
            if not row.checked:
                selected.add(key)
            order = {
                project.id: index
                for index, project in enumerate(self._project_candidates())
            }
            self._flow_preferred[self.flow] = sorted(
                selected, key=lambda project_id: order.get(project_id, len(order)),
            )
        else:
            self._flow_projects[self.flow] = key
            self._flow_preferred[self.flow] = []
        self._refresh_project_options()
        self._sync_controls()

    def _update_project_scope(self, preferred_project_ids: list[str]) -> None:
        session_id = self.session_id
        if session_id is None or self._busy:
            return
        application = self._active_application()
        try:
            outcome = application.update_project_scope(
                session_id, list(dict.fromkeys(preferred_project_ids)),
            )
            session = application.get_session(outcome.session_id)
        except Exception as exc:
            logger.warning(
                "desktop_project_scope_update_failed session_id=%s error=%s",
                session_id, exc,
            )
            self.status_var.set(f"更新项目范围失败：{exc}")
            if self._project_picker is not None:
                self._project_picker.refresh()
            return
        self._render_active_session(session)
        self._update_open_histories(session)
        if session.task_state not in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}:
            self.status_var.set("项目优先范围已更新，将作用于下一轮调查。")
        if self._project_picker is not None and self._project_picker.visible:
            self._project_picker.refresh()

    def _refresh_project_chip(self) -> None:
        chip = getattr(self, "project_chip", None)
        if chip is None:
            return
        session = self._current_session()
        locked = not self._project_scope_editable(session)
        multi = self._project_multi_select(session)
        names = {project.id: project.name for project in self.projects}
        if isinstance(session, (AgentSession, IncidentSession)):
            primary = session.project or ""
            preferred = (
                list(session.preferred_project_ids)
                if multi else ([primary] if primary else [])
            )
        else:
            primary = self._flow_projects[self.flow]
            preferred = (
                list(self._flow_preferred[self.flow])
                if multi else ([primary] if primary else [])
            )
        if multi:
            selected = [names.get(item, item) for item in preferred]
            if not selected:
                summary = "项目 · 自动"
            elif len(selected) <= 2:
                summary = "项目 · " + "、".join(selected)
            else:
                summary = f"项目 · {'、'.join(selected[:2])} +{len(selected) - 2}"
        else:
            summary = "项目 · " + (names.get(primary) or "未选择")
        chip.set_summary(summary)
        chip.set_state("locked" if locked else "normal")

    def _refresh_project_path(self) -> None:
        project = next((p for p in self.projects if p.name == self.project_var.get()), None)
        if project is None:
            self.project_path_var.set("请先在系统配置的项目维护中新增项目")
            return
        path = self.knowledge_service.branch_path(self._knowledge_domain(), project.id)
        self.project_path_var.set(self.knowledge_service.relative_path(path))
        if self.session_id is None:
            self.workspace_var.set(project.path)

    def _restore_session_project(self, session: AgentSession | IncidentSession) -> None:
        area_id = getattr(session, "area_id", None) or ""
        self._flow_areas[self.flow] = area_id
        self._flow_preferred[self.flow] = list(
            getattr(session, "preferred_project_ids", []) or []
        )
        self._refresh_area_options()
        project = next(
            (p for p in self.projects if p.owns(session.project, session.workspace)), None,
        )
        if project is None:
            project = next((p for p in self.projects if p.id == session.project), None)
        self._flow_projects[self.flow] = project.id if project else ""
        self.project_var.set(project.name if project else "")
        self._refresh_project_options()
        if project is not None:
            self._flow_projects[self.flow] = project.id
            self.project_var.set(project.name)
            self._refresh_project_path()
        self.workspace_var.set(session.workspace)
        self._refresh_project_chip()

    def _active_application(self) -> AgentApplication | IncidentApplication:
        if self.flow == FlowKind.DEVELOPMENT:
            return self.application
        if self.incident_application is None:
            raise RuntimeError("Incident application is not configured.")
        return self.incident_application

    def _render_active_session(self, session: AgentSession | IncidentSession) -> None:
        title = session.goal if isinstance(session, AgentSession) else session.problem
        primary = self._window_group[0]
        if primary._visible_client is self:
            primary.root.title(f"ACE · {title[:42]}")
        if self.flow == FlowKind.DEVELOPMENT:
            if not isinstance(session, AgentSession):
                raise TypeError("Development flow returned an invalid session.")
            self._render_session(session)
            return
        if not isinstance(session, IncidentSession):
            raise TypeError("Incident flow returned an invalid session.")
        self._render_incident_session(session)

    def _set_token_count(self, usage) -> None:
        """在「对话记录」旁展示本会话已消耗的 input + output tokens。"""
        total = (usage.input_tokens + usage.output_tokens) if usage else 0
        self.token_var.set(f"已消耗 {total:,} tokens" if total else "")

    def _sync_model_shortcut(self) -> None:
        """已创建的会话显示创建时选择的模型，新会话显示最新配置。"""
        session = self._displayed_session
        if session and session.reasoning_model:
            name, vision = session.reasoning_model, session.vision_model
        elif self._model_state:
            name, vision = self._model_state.model, self._model_state.vision_model
        else:
            name, vision = "", ""
        label = f"{name[:21]} · 双模型" if vision else name[:28]
        self.model_shortcut.configure(text=label or "模型设置")

    def _render_welcome(self) -> None:
        self._displayed_session = None
        self._sync_model_shortcut()
        self.token_var.set("")
        self._render_clarify_options(None)
        self._restore_analysis(None)
        self._show_incident_details = False
        self.incident_actions.grid_remove()
        self.remediation_button.grid_remove()
        self.incident_details_button.grid_remove()
        self._refresh_flow_presentation()
        self.send_button.configure(text="发送任务")
        self.prompt_placeholder.configure(text=self._default_prompt_placeholder_text())
        if self.flow == FlowKind.INCIDENT:
            self.task_title_var.set("新异常诊断")
            message = (
                "描述问题，一起找到原因。\n\n"
                "输入异常现象、相关入口，或粘贴截图。ACE 会先理解你的对话内容，"
                "再结合代码与数据进行只读调查。"
            )
        else:
            self.task_title_var.set("新开发任务")
            message = ("从一个需求开始。\n\n描述你的目标和约束，ACE 会调查代码，"
                       "并在修改前提交方案供你审阅。")
        self._replace_transcript(
            [
                (
                    "assistant",
                    message,
                )
            ]
        )
        self._set_status(None)

    def _render_session(self, session: AgentSession) -> None:
        self._displayed_session = session
        self._sync_model_shortcut()
        self._set_token_count(session.last_usage)
        self._render_clarify_options(session)
        self.incident_actions.grid_remove()
        self.transcript.tag_configure("assistant_message", spacing1=7, spacing3=9)
        self.remediation_button.grid_remove()
        self.incident_details_button.grid_remove()
        if session.source_incident_key:
            self.flow_caption_var.set("异常处理 · 方案审阅 → 批准修改 → 验证")
        else:
            self.flow_caption_var.set("开发流程 · AI 工程工作台")
        entries: list[tuple[str, str]] = []
        for item in session.messages:
            role = {
                MessageRole.USER: "user",
                MessageRole.ASSISTANT: "assistant",
                MessageRole.SYSTEM: "system",
            }[item.role]
            content = public_message_text(session, item)
            if session.source_incident_key and item is session.messages[0]:
                content = session.goal.split("\n", 1)[0] + "\n已关联诊断资料，先准备修复方案。"
            entries.append((role, content))

        decision = session.last_decision
        if decision is not None:
            details: list[str] = []
            if session.task_analysis and not (decision.assessment and decision.assessment.analysis):
                details.append(session.task_analysis.display_text())
            if decision.assessment:
                details.append(assessment_text(decision.assessment))
            if session.investigation_entry:
                details.append(entry_text(session.investigation_entry))
            if decision.evidence:
                details.append("依据")
                details.extend(
                    f"• {item.path + ': ' if item.path else ''}{item.summary}"
                    for item in decision.evidence
                )
            if decision.changed_files:
                details.append("变更文件")
                details.extend(f"• {item}" for item in decision.changed_files)
            if decision.test_summary:
                details.append(f"验证\n{decision.test_summary}")
            cycle_observations = session.query_observations[session.cycle_query_observation_start :]
            if cycle_observations:
                details.append("数据查询")
                details.extend(_format_query_observation(item) for item in cycle_observations)
            if session.capability_document:
                details.append(f"能力文档\n{session.capability_document}")
            if details:
                entries.append(("metadata", "\n".join(details)))

        self._restore_analysis(session)
        self._replace_transcript(
            entries, message_times=[item.created_at for item in session.messages],
            attachments={i: item.attachments for i, item in enumerate(session.messages)
                         if item.attachments},
        )
        self._restore_session_project(session)
        title = " ".join(session.goal.split()) or "未命名任务"
        self.task_title_var.set(title[:64] + ("…" if len(title) > 64 else ""))
        self._set_status(session.status)
        self._show_approval(session)
        self.send_button.configure(text="发送任务")
        self.prompt_placeholder.configure(text=self._default_prompt_placeholder_text())
        if session.status == AgentStatus.COMPLETED:
            self.status_var.set(
                f"第 {session.cycle_number} 轮任务已完成。可以继续追问、补充要求，或新建任务。"
            )
            self.send_button.configure(text="继续对话")
            self.prompt_placeholder.configure(text="继续追问，或者补充新的修改要求…")
        elif session.status == AgentStatus.NEEDS_INPUT:
            self.send_button.configure(text="发送任务")
            self.status_var.set("请在下方补充模型询问的信息。")
        elif session.status == AgentStatus.APPROVAL_REQUIRED:
            self.send_button.configure(text="发送任务")
            self.status_var.set("请检查授权范围，再选择批准或拒绝。")
        elif session.status == AgentStatus.FAILED:
            self.send_button.configure(text="发送任务")
            if session.task_state in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}:
                self.status_var.set("任务已安全暂停，请查看恢复报告并选择恢复方式。")
            elif session.task_state == TaskState.REPLANNING:
                self.status_var.set("验证未通过，请补充信息或继续只读分析以形成新方案。")
            else:
                self.status_var.set("任务执行失败，可以补充信息重试或新建任务。")
        self._sync_controls()
        self._present_session_state(session)
        if session.awaiting_requirement_confirmation:
            self.status_var.set("请确认需求拆分；回复“继续”或输入需要修改的地方。")
            self.prompt_placeholder.configure(
                text="回复“继续”确认需求，或输入需要修改的地方…"
            )

    def _render_incident_session(self, session: IncidentSession, *, refresh_analysis=True) -> None:
        self._displayed_session = session
        self._sync_model_shortcut()
        self._set_token_count(session.last_usage)
        self._render_clarify_options(session)
        self.incident_actions.grid()
        self.transcript.tag_configure("assistant_message", spacing1=2, spacing3=3)
        entries: list[tuple[str, str]] = []
        message_times: list[datetime] = []
        images: dict[int, list[MessageAttachment]] = {}
        self.incident_details_button.grid()
        self.incident_details_button.configure(
            text="收起诊断详情" if self._show_incident_details else "查看诊断详情"
        )
        final_assistant = next(
            (item for item in reversed(session.messages) if item.role == MessageRole.ASSISTANT),
            None,
        )
        decision = session.last_decision
        summary = None
        complete = decision and session.status == IncidentStatus.COMPLETED
        evidence_records = (
            incident_query_evidence(session, include_uncited=self._show_incident_details)
            if complete or self._show_incident_details else []
        )
        if complete:
            summary = format_incident_summary(decision, compact=True, session=session)
            if not self._show_incident_details and evidence_records:
                summary += "\n\n" + format_query_evidence(evidence_records, expanded=False)
        archived_reports = {
            event.data["report_message_index"]: event for event in session.events
            if event.type == EventType.TASK_COMPLETED and event.actor == "host"
            and isinstance(event.data.get("cycle_number"), int)
            and event.data["cycle_number"] < session.cycle_number
            and type(event.data.get("report_message_index")) is int
            and event.data.get("query_evidence_refs")
        }
        for index, item in enumerate(session.messages):
            if item.role == MessageRole.SYSTEM and not self._show_incident_details:
                continue
            role = {
                MessageRole.USER: "user",
                MessageRole.ASSISTANT: "assistant",
                MessageRole.SYSTEM: "system",
            }[item.role]
            content = public_message_text(session, item)
            if role == "user" and item.attachments:
                images[len(entries)] = item.attachments
            if item is final_assistant and summary is not None:
                content = summary
            elif role == "assistant" and index in archived_reports:
                records = incident_query_evidence(
                    session, completed_event=archived_reports[index],
                    include_uncited=self._show_incident_details,
                )
                evidence_text = format_query_evidence(records, expanded=self._show_incident_details)
                if evidence_text:
                    content += "\n\n" + evidence_text
            entries.append((role, content))
            message_times.append(item.created_at)

        if final_assistant is None and summary is not None:
            entries.append(("assistant", summary))
        if decision is not None and self._show_incident_details:
            details: list[str] = []
            if session.task_analysis and not (decision.assessment and decision.assessment.analysis):
                details.append(session.task_analysis.display_text())
            if decision.assessment:
                details.append(assessment_text(decision.assessment))
            if decision.entry:
                details.append(entry_text(decision.entry))
                details.extend(f"• {path}" for path in decision.entry.source_paths)
                details.extend(f"待确认：{item}" for item in decision.entry.conflicts)
            if decision.page:
                route = f" · {decision.page.route}" if decision.page.route else ""
                details.append(f"定位页面\n{decision.page.name}{route}")
                if decision.page.source_paths:
                    details.append("页面代码")
                    details.extend(f"• {item}" for item in decision.page.source_paths)
                if decision.page.related_paths:
                    details.append("关联代码")
                    details.extend(f"• {item}" for item in decision.page.related_paths)
                if decision.page.matched_evidence:
                    details.append("页面匹配依据")
                    details.extend(f"• {item}" for item in decision.page.matched_evidence)
                if decision.page.unresolved_conflicts:
                    details.append("待确认的页面冲突")
                    details.extend(f"• {item}" for item in decision.page.unresolved_conflicts)
            if decision.diagnosis:
                details.append(f"为什么出现这个异常\n{decision.diagnosis}")
            if decision.screenshot_clues:
                details.append("截图线索（模型标注）")
                for clue in decision.screenshot_clues:
                    roles = {"primary": "主要页面", "related": "关联页面", "unclear": "待核对"}
                    role = roles[clue.role]
                    details.append(f"图{clue.number} · {role} · {clue.clue}")
            if decision.data_repair:
                details.append(data_repair_text(decision.data_repair))
            if decision.findings:
                details.append("发现")
                details.extend(f"• {item.summary}" for item in decision.findings)
            if evidence_records:
                details.append(format_query_evidence(evidence_records, expanded=True))
            cycle_observations = session.query_observations[session.cycle_query_observation_start :]
            if cycle_observations:
                details.append("数据查询")
                details.extend(_format_query_observation(item) for item in cycle_observations)
            if decision.recommended_actions:
                details.append("解决方法")
                details.extend(f"• {item}" for item in decision.recommended_actions)
            if decision.confidence is not None:
                details.append(f"置信度\n{decision.confidence:.0%}")
            if decision.automation_candidate:
                details.append("自动化候选\n适合后续评估钉钉自动处理。")
            if session.capability_document:
                details.append(f"异常能力文档\n{session.capability_document}")
            if details:
                entries.append(("metadata", "\n".join(details)))

        if refresh_analysis:
            self._restore_analysis(session)
        self._replace_transcript(entries, message_times=message_times, attachments=images)
        self._restore_session_project(session)
        title = " ".join(session.problem.split()) or "未命名异常"
        self.task_title_var.set(title[:64] + ("…" if len(title) > 64 else ""))
        if (session.task_state in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}
                and not session.trace_budget_exhausted):
            self._show_incident_recovery(session)
        else:
            self._hide_approval()
        self._set_status(session.status)
        self.send_button.configure(text="发送任务")
        self.prompt_placeholder.configure(text=self._default_prompt_placeholder_text())
        if session.task_state in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}:
            self.send_button.configure(text="继续调查")
            self.prompt_placeholder.configure(text="可补充文字、截图或文件，随本次只读调查一起发送…")
            self.status_var.set("本轮预算已用完。" if session.trace_budget_exhausted
                                else "可补充材料后继续只读调查。")
        elif session.status == IncidentStatus.COMPLETED:
            follow_up = (
                "或点击“进入异常处理”先审阅修复方案。"
                if workflow_actions(session).can_remediate
                else "补充证据或要求进一步诊断。"
            )
            self.status_var.set(
                f"第 {session.cycle_number} 轮调查已完成。可继续追问，{follow_up}"
            )
            self.send_button.configure(text="继续对话")
            self.prompt_placeholder.configure(text=(
                "继续追问，或输入“执行方案1”准备所选方案…"
                if workflow_actions(session).can_remediate else "继续追问，或者补充新的异常线索…"
            ))
        elif session.status == IncidentStatus.NEEDS_INPUT:
            self.send_button.configure(text="发送任务")
            self.status_var.set("请在下方补充模型询问的异常信息。")
        elif session.status == IncidentStatus.QUERY_REQUIRED:
            self.send_button.configure(text="发送任务")
            self.status_var.set("正在根据页面和只读数据继续诊断。")
        elif session.status == IncidentStatus.FAILED:
            self.send_button.configure(text="发送任务")
            self.status_var.set("异常诊断失败，可补充信息重试；详情请查看本地日志。")
        self._sync_controls()
        self._present_session_state(session)

    def _present_session_state(self, session: AgentSession | IncidentSession) -> None:
        """历史会话按持久状态还原；轮次结束不自动表示问题已修复。"""
        if self._busy:
            return
        phase = {
            TaskState.CREATED: ProgressPhase.PREPARING_CONTEXT,
            TaskState.INSPECTING: ProgressPhase.INSPECTING_CODE,
            TaskState.QUERYING_DATA: ProgressPhase.QUERYING_DATABASE,
            TaskState.WAITING_INPUT: ProgressPhase.WAITING_INPUT,
            TaskState.WAITING_MODIFY_APPROVAL: ProgressPhase.WAITING_APPROVAL,
            TaskState.WAITING_VERIFY_APPROVAL: ProgressPhase.WAITING_APPROVAL,
            TaskState.IMPLEMENTING: ProgressPhase.MODIFYING_CODE,
            TaskState.VERIFYING: ProgressPhase.VERIFYING_CHANGE,
            TaskState.REPLANNING: ProgressPhase.PLANNING_CHANGE,
            TaskState.PAUSED: ProgressPhase.RECOVERING,
            TaskState.RECOVERY_REQUIRED: ProgressPhase.RECOVERING,
            TaskState.COMPLETED: ProgressPhase.COMPLETED,
            TaskState.FAILED: ProgressPhase.FAILED,
            TaskState.CANCELLED: ProgressPhase.FAILED,
        }[session.task_state]
        assessment = session.last_decision.assessment if session.last_decision else None
        event = ProgressEvent.for_phase(
            ProgressWorkflow(self.flow.value),
            phase,
            task_id=session.id,
            active=False,
        )
        if session.task_state == TaskState.COMPLETED and assessment:
            event.label = RESULT_LABELS[assessment.result]
            self.status_badge.configure(text=event.label)
        elif session.task_state in {TaskState.PAUSED, TaskState.RECOVERY_REQUIRED}:
            if isinstance(session, IncidentSession):
                event.label = ("等待恢复" if session.task_state == TaskState.RECOVERY_REQUIRED
                               else "调查已暂停")
                if session.trace_budget_exhausted:
                    event.detail = "本轮调查预算已用完。"
                self.status_badge.configure(
                    text=event.label, fg=COLORS["warning"], bg=COLORS["warning_soft"],
                    highlightbackground=STATUS_SURFACES[IncidentStatus.NEEDS_INPUT][1],
                )
            else:
                event.label = "任务已暂停，等待选择恢复方式"
        elif session.task_state == TaskState.CANCELLED:
            event.label = "任务已取消"
        elif session.task_state == TaskState.WAITING_VERIFY_APPROVAL:
            event.label = "等待验证命令授权"
        self._present_progress(event, immediate=True)
        if session.task_analysis and not (assessment and assessment.analysis):
            self.workflow_detail_var.set(
                session.task_analysis.display_text(compact=True)
                + ("\n" + assessment_progress_text(assessment) if assessment else "")
            )
        elif assessment:
            self.workflow_detail_var.set(assessment_progress_text(assessment))
        else:
            self.workflow_detail_var.set("历史会话未声明证据等级，可继续对话补充调查。")

    def _restore_analysis(self, session: AgentSession | IncidentSession | None) -> None:
        """从同一任务的持久事件恢复视图，并使旧窗口请求失效。"""
        self._analysis_generation += 1
        self._analysis_identity = (self.flow, session.id) if session else None
        self._analysis_trace = AnalysisTrace()
        self._analysis_dirty = False
        if session:
            self._analysis_trace.append(session.events)
            self._analysis_trace.add_query_details(session.query_observations)

    def _replace_transcript(
        self, entries: list[tuple[str, str]], *, timestamps: list[str] | None = None,
        message_times: list[datetime | None] | None = None,
        attachments: dict[int, list[MessageAttachment]] | None = None,
    ) -> None:
        self._transcript_attachments = attachments or {}
        self._transcript_entries = list(entries)
        self._transcript_times = list(message_times or [])
        self._transcript_timestamps = timestamps or [
            item.astimezone().strftime("%H:%M") if item else ""
            for item in self._transcript_times
        ]
        self._render_transcript()

    @timed_ui
    def _render_transcript(self, *, progress_only: bool = False) -> None:
        """把分析过程放在对应用户轮次下方，刷新只影响展示，不重新加载任务。"""
        grouped, interim = group_conversation_turns(
            self._transcript_entries, self._transcript_times,
            self._analysis_trace.sections.values(),
        )
        self._chat_renderer.analysis_sections = {item.key: item for item in grouped.values()}
        self._chat_renderer.running_section = (
            grouped[max(grouped)].key if grouped and self._busy and self._task_operation else None
        )
        insertions = {i: [item.key] for i, item in grouped.items()}
        entries = [("analysis", key) for key in insertions.get(-1, [])]
        timestamps = [""] * len(entries)
        self._chat_renderer.attachments = {}
        for i, entry in enumerate(self._transcript_entries):
            if i in interim:
                continue
            if i in self._transcript_attachments:
                self._chat_renderer.attachments[len(entries)] = self._transcript_attachments[i]
            entries.append(entry)
            timestamps.append(self._transcript_timestamps[i]
                              if i < len(self._transcript_timestamps) else "")
            for key in insertions.get(i, []):
                entries.append(("analysis", key))
                timestamps.append("")
        self._chat_renderer.timestamps = timestamps
        key = (self.flow, self.session_id)
        previous = self._displayed_conversation
        if previous is not None and previous != key:
            self._conversation_positions[previous] = self.transcript.yview()[0]
        if (previous == key and entries != self._chat_renderer.entries
                and self.transcript.yview()[1] < .98):
            self.latest_reply_button.configure(text="有新内容 ↓")
        else:
            self.latest_reply_button.configure(text="最新回应")
        self._displayed_conversation = key
        if progress_only and previous == key and entries == self._chat_renderer.entries:
            self._chat_renderer.update_analysis_summaries()
        else:
            self._chat_renderer.render(
                entries,
                details_open=self.flow == FlowKind.INCIDENT and self._show_incident_details,
                preserve_scroll=previous == key or key in self._conversation_positions,
            )
        task_id = self.session_id or self._active_task_id
        if (self._detail_key not in self._chat_renderer.analysis_sections
                or (self._detail_task_id and self._detail_task_id != task_id)):
            self._detail_key = None
            self._detail_task_id = None
            if self._detail_visible:
                self._detail_visible = False
                self._update_responsive_layout()
        elif self._detail_visible and not self.analysis_text.tag_ranges("sel"):
            self._detail_task_id = task_id
            self._render_analysis_detail()
        if previous != key and key in self._conversation_positions:
            self.transcript.yview_moveto(self._conversation_positions[key])

    @timed_ui
    def _load_recent_sessions(self, select_current: bool = False, *, background=False) -> None:
        self._history_generation += 1
        self._history_updates = {} if background else None
        application = self._active_application()
        area_id = self._flow_areas[self.flow]

        def project_rows():
            list_sessions = getattr(application, "list_sessions", None)
            if list_sessions is None:
                return []
            sessions = [
                item for item in list_sessions()
                if (getattr(item, "area_id", None) or "") == area_id
            ]
            sessions.sort(key=lambda item: item.updated_at, reverse=True)
            return [SessionSummary.from_session(item) for item in sessions]

        if background:
            generation = self._history_generation

            @timed_ui
            def read_history():
                try:
                    payload = generation, project_rows(), None
                except Exception as exc:
                    payload = generation, [], str(exc)
                self._result_queue.put(("history", payload))

            threading.Thread(target=read_history, name="ace-history", daemon=True).start()
            return
        try:
            sessions = project_rows()
        except Exception as exc:
            self.status_var.set(f"读取历史任务失败：{exc}")
            return
        self._refresh_overview(sessions)
        self._filter_history()

    def _select_session(self, _event: tk.Event[tk.Misc]) -> None:
        selection = self.sessions_list.curselection()
        if not selection:
            return
        session_id = self._session_ids[selection[0]]
        for client in self._conversations.in_scope(self._history_scope()):
            if session_id == client._history_key:
                client._show_conversation()
                return
        try:
            session = self._active_application().get_session(session_id)
        except Exception as exc:
            messagebox.showerror("无法打开任务", str(exc), parent=self.root)
            return
        if self._conversation_in_use():
            self._open_task_window(session=session)
            return
        self.session_id = session_id
        self._show_incident_details = False
        self._flow_session_ids[self.flow] = session_id
        self._render_active_session(session)

    def _new_task(self) -> None:
        if self._conversation_in_use():
            self._open_task_window()
            return
        self._reset_conversation()

    def _conversation_in_use(self) -> bool:
        """已绑定任务或有草稿的页面不能被导航操作清空。"""
        return bool(self._busy or self._history_key or self._pending_attachments
                    or self.prompt_input.get("1.0", "end-1c").strip())

    def _reset_conversation(self) -> None:
        """只在当前页没有执行操作时复位；关闭会话不会删除持久历史。"""
        self.session_id = None
        self._active_task_id = None
        self._pending_history_title = ""
        self._history_failed = False
        self._update_open_histories()
        self._flow_session_ids[self.flow] = None
        self.prompt_input.configure(state="normal")
        self.prompt_input.delete("1.0", "end")
        if self.flow == FlowKind.DEVELOPMENT and not self._applications_injected:
            self.application = self._build_current_development_application()
        elif self.flow == FlowKind.INCIDENT and not self._incident_application_injected:
            self.incident_application = self._build_current_incident_application()
        self.sessions_list.selection_clear(0, "end")
        self.task_title_var.set("新开发任务" if self.flow == FlowKind.DEVELOPMENT else "新异常诊断")
        self._hide_approval()
        self._clear_pending_attachments()
        self._reload_configured_workspace()
        self._load_recent_sessions()
        self._render_welcome()
        self._reset_progress_display()
        self._sync_controls()
        if self._conversations.visible is self:
            self.prompt_input.focus_set()

    def _show_session_menu(self) -> None:
        """按打开时的真实状态构建菜单，隐藏会话不需要不断刷新全部页面。"""
        menu = self.session_menu
        menu.delete(0, "end")
        closing = self._window_group[0]._close_after_stop
        menu.add_command(label="新建会话", command=self._open_task_window,
                         state="disabled" if closing else "normal")
        menu.add_separator()
        for client in self._window_group:
            flow = "开发" if client.flow == FlowKind.DEVELOPMENT else "异常"
            title = " ".join(client.task_title_var.get().split())[:28]
            state = "正在关闭" if client._close_conversation_pending else (
                client.activity_var.get() if client._busy else client.status_badge.cget("text")
            )
            label = (f"{'✓ ' if client is self else ''}{client.project_var.get() or '未选项目'}"
                     f" · {flow} · {title} · {state}")
            menu.add_command(label=label, command=client._show_conversation)
        menu.add_separator()
        menu.add_command(label="关闭当前会话", command=self._close_conversation,
                         state="disabled" if closing or self._close_conversation_pending
                         else "normal")
        try:
            menu.tk_popup(self.new_window_button.winfo_rootx(),
                          self.new_window_button.winfo_rooty()
                          + self.new_window_button.winfo_height())
        finally:
            menu.grab_release()

    def _show_conversation(self) -> None:
        """仅切换可见页面；草稿、审批、滚动位置及后台队列留在各自会话。"""
        if self._closed:
            return
        primary = self._conversations.primary
        self._conversations.activate(self)
        self.history_indicators.paint()
        primary.root.title("ACE · " + self.task_title_var.get()[:42])
        if self._analysis_dirty and not self.transcript.tag_ranges("sel"):
            self._analysis_dirty = False
            self._render_transcript(progress_only=True)
        self._update_responsive_layout()
        self.prompt_input.focus_set()
        if self._deferred_error:
            error, self._deferred_error = self._deferred_error, None
            messagebox.showerror("操作失败", error, parent=self.root.winfo_toplevel())
        if self._deferred_git_preview is not None:
            preview, self._deferred_git_preview = self._deferred_git_preview, None
            self._publish_git(preview)

    def _close_conversation(self) -> None:
        """关闭当前页先保存正在执行的任务；主页面保留为工作台宿主。"""
        if not self._primary_window:
            self._on_close()
            return
        self._close_conversation_pending = True
        if self._busy:
            if self._task_operation:
                self._request_stop()
            self.status_var.set("正在结束当前操作并保存，其他会话继续运行。")
        else:
            self._close_conversation_pending = False
            self._reset_conversation()
        if len(self._window_group) > 1:
            self._window_group[1]._show_conversation()

    @timed_ui
    def _open_task_window(
        self, *, session: AgentSession | IncidentSession | None = None,
        flow: FlowKind | None = None,
        project_id: str | None = None, remediation: bool = False,
    ) -> DesktopClient | None:
        """兼容旧调用名，页面内复用独立会话控制器，不再创建系统窗口。"""
        if self._window_group[0]._close_after_stop:
            return None
        selected_flow = flow or self.flow
        if session is not None:
            for client in self._window_group:
                if client.flow == selected_flow and (
                    client.session_id == session.id
                    or (client._busy and client._active_task_id == session.id)
                ):
                    client._show_conversation()
                    return client
        window = tk.Frame(self._window_group[0].root, bg=COLORS["window"])
        try:
            child = DesktopClient(
                window,
                application=(self.application if remediation or self._applications_injected
                             else None),
                incident_application=(self.incident_application
                                      if remediation or self._incident_application_injected
                                      else None),
                setup_service=self.setup_service, sqlserver_service=self.sqlserver_service,
                knowledge_service=self.knowledge_service, workspace_service=self.workspace_service,
                attachment_store=self.attachment_store, embedding_service=self.embedding_service,
                rag_service=self.rag_service, window_group=self._window_group,
            )
        except Exception:
            window.destroy()
            raise
        if remediation:
            child._applications_injected = self._applications_injected
            child._incident_application_injected = self._incident_application_injected
            child._active_incident_database_reference = self._active_incident_database_reference
        child.flow = selected_flow
        child._flow_projects = dict(self._flow_projects)
        child._flow_areas = dict(self._flow_areas)
        child._flow_preferred = {key: list(value) for key, value in self._flow_preferred.items()}
        if project_id is not None:
            child._flow_projects[selected_flow] = project_id
        if session is not None:
            child._refresh_flow_presentation()
            child.session_id = session.id
            child._flow_session_ids[selected_flow] = session.id
            child._render_active_session(session)
        else:
            child._render_welcome()
        child._load_recent_sessions(select_current=session is not None, background=remediation)
        child._sync_controls()
        child._show_conversation()
        return child

    def _open_system_settings(self, section: str = "model") -> None:
        if self._busy:
            return
        if self._settings_dialog is not None and self._settings_dialog.window.winfo_exists():
            selected_tab = {
                "database": self._settings_dialog.database_tab,
                "embedding": self._settings_dialog.embedding_tab,
                "workspace": self._settings_dialog.workspace_tab,
                "knowledge": self._settings_dialog.knowledge_tab,
            }.get(section, self._settings_dialog.model_tab)
            self._settings_dialog.notebook.select(selected_tab)
            self._settings_dialog.window.lift()
            self._settings_dialog.window.focus_force()
            return
        self._settings_dialog = SystemSettingsDialog(
            self.root.winfo_toplevel(),
            self.setup_service,
            self.sqlserver_service,
            initial_section=section,
            embedding_service=self.embedding_service,
            workspace_service=self.workspace_service,
            knowledge_service=self.knowledge_service,
            on_model_saved=self._apply_model_configuration,
            on_embedding_saved=self._apply_embedding_configuration,
            on_database_saved=self._apply_sqlserver_configuration,
            on_workspace_saved=self._apply_workspace_configuration,
            on_datasources_changed=self._refresh_overview,
            on_knowledge_changed=self._refresh_project_options,
            on_manage_areas=lambda: self._open_area_editor(
                parent=self._settings_dialog.window if self._settings_dialog else None,
            ),
        )

    def _apply_workspace_configuration(self, state: WorkspaceConfigState) -> None:
        self._refresh_project_options()
        self._load_recent_sessions(select_current=bool(self.session_id))
        self.status_var.set("项目配置已保存；新任务使用最新目录，已有任务保留原目录。")
        self._sync_controls()

    def _reload_configured_workspace(self) -> None:
        self._refresh_project_options()

    def _apply_sqlserver_configuration(self, state: SQLServerConfigState) -> None:
        if not state.configured or state.config is None:
            self.status_var.set("SQL Server 连接尚未配置完成。")
            return
        self._database_ready_cache = state.configured
        active_development = self._flow_session_ids[FlowKind.DEVELOPMENT]
        active_incident = self._flow_session_ids[FlowKind.INCIDENT]
        if not self._applications_injected and not active_development:
            self.application = self._build_current_development_application()
        if not self._incident_application_injected and not active_incident:
            self.incident_application = self._build_current_incident_application()
        self.status_var.set(
            "SQL Server 配置已保存；当前任务保持原连接，新任务使用新连接。"
            if active_development or active_incident
            else "SQL Server 配置已保存，两套流程立即共享。"
        )
        self._refresh_overview()
        self._sync_controls()

    def _apply_embedding_configuration(self, state: EmbeddingSetupState) -> None:
        if not state.configured or state.config is None:
            self.status_var.set("Embedding 配置尚未就绪。")
            return
        self.rag_service = build_configured_rag_service(embedding_setup=self.embedding_service)
        active_development = self._flow_session_ids[FlowKind.DEVELOPMENT]
        active_incident = self._flow_session_ids[FlowKind.INCIDENT]
        if not self._applications_injected and not active_development:
            self.application = self._build_current_development_application()
        if not self._incident_application_injected and not active_incident:
            self.incident_application = self._build_current_incident_application()
        self.status_var.set(
            "Embedding 配置已保存；当前任务保持原检索器，新任务与新索引使用 Voyage。"
            if active_development or active_incident
            else "Embedding 配置已保存；Voyage 已用于两套流程和知识库管理。"
        )
        self._refresh_overview()
        self._sync_controls()

    def _open_log_directory(self) -> None:
        log_path = getattr(self._active_application(), "log_path", None)
        if log_path is None:
            messagebox.showinfo(
                "本地日志",
                "当前应用实例没有配置日志文件。",
                parent=self.root,
            )
            return
        directory = Path(log_path).expanduser().resolve().parent
        directory.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(directory)  # type: ignore[attr-defined]
            else:
                webbrowser.open(directory.as_uri())
        except OSError as exc:
            messagebox.showerror(
                "无法打开日志目录",
                f"{directory}\n\n{exc}",
                parent=self.root,
            )

    def _apply_model_configuration(self, state: ModelSetupState) -> None:
        """同步所有已打开页面的配置，仅为没有绑定任务的流程重建运行时。"""

        if not state.ready:
            self.status_var.set("模型配置尚未就绪。")
            return
        for page in self._window_group:
            if page._closed:
                continue
            page._model_state = state
            page._sync_model_shortcut()
            if page._applications_injected or page._busy:
                continue
            if not page._flow_session_ids[FlowKind.DEVELOPMENT]:
                page.application = page._build_current_development_application()
            if not page._flow_session_ids[FlowKind.INCIDENT]:
                page.incident_application = page._build_current_incident_application()
        if not self._applications_injected:
            self._load_recent_sessions(select_current=bool(self.session_id))
        self.status_var.set("模型配置已保存。已有任务保留原模型，新任务使用新配置。")
        self._refresh_overview()
        self._sync_controls()

    def _incident_application_for_database(self, reference: str | None) -> IncidentApplication:
        if self._incident_application_injected:
            if self.incident_application is None:
                raise RuntimeError("Incident application is not configured.")
            return self.incident_application
        if self.incident_application is not None and (
            reference == self._active_incident_database_reference
        ):
            return self.incident_application
        if reference and not reference.startswith("sqlserver://"):
            self.incident_application = build_incident_application(
                sqlite_path=reference,
                knowledge_retriever=self.rag_service,
            )
            self._active_incident_database_reference = reference
            return self.incident_application
        state = self.sqlserver_service.inspect()
        if reference and (state.config is None or state.config.reference != reference):
            raise RuntimeError(
                "此历史异常使用的 SQL Server 连接已被更换。请恢复原连接，或新建异常诊断。"
            )
        self.incident_application = self._build_current_incident_application()
        return self.incident_application

    def _build_current_incident_application(self) -> IncidentApplication:
        reader = self.sqlserver_service.reader()
        reference = reader.reference if reader is not None else None
        self._active_incident_database_reference = reference
        return build_incident_application(
            database=reader,
            database_reference=reference,
            knowledge_retriever=self.rag_service,
        )

    def _build_current_development_application(self) -> AgentApplication:
        reader = self.sqlserver_service.reader()
        reference = reader.reference if reader is not None else None
        self._active_development_database_reference = reference
        return build_application(
            database=reader,
            database_reference=reference,
            knowledge_retriever=self.rag_service,
        )

    def _open_knowledge_management(self) -> None:
        if self._busy:
            return
        if self._knowledge_dialog is not None and self._knowledge_dialog.window.winfo_exists():
            self._knowledge_dialog.window.lift()
            self._knowledge_dialog.window.focus_force()
            return
        if self.rag_service is None:
            self.rag_service = build_configured_rag_service(embedding_setup=self.embedding_service)
        self._knowledge_dialog = KnowledgeManagementDialog(
            self.root.winfo_toplevel(),
            self.rag_service,
            on_changed=self._refresh_overview,
        )

    def _render_clarify_options(self, session) -> None:
        """模型请求澄清且有候选答复时，渲染可点选按钮和自由输入框。"""

        frame = self.clarify_frame
        for child in frame.winfo_children():
            child.destroy()
        decision = getattr(session, "last_decision", None)
        status = getattr(decision, "status", None)
        options = list(getattr(decision, "options", None) or [])
        asking = str(getattr(status, "value", status)) == "needs_input"
        if not asking or not options:
            frame.grid_remove()
            return
        for index, text in enumerate(options[:3], 1):
            label = " ".join(str(text).split())
            if len(label) > 40:
                label = label[:39] + "…"
            tk.Button(
                frame, text=f"{index}. {label}",
                command=lambda value=text: self._answer_clarify(value),
                relief="flat", borderwidth=0, bg=COLORS["surface"], fg=COLORS["text"],
                activebackground=COLORS["panel_hover"], cursor="hand2",
                font=("Microsoft YaHei UI", 9), padx=10, pady=4,
            ).pack(side="left", padx=(10, 6), pady=6)
        entry = tk.Entry(
            frame, bg=COLORS["input"], fg=COLORS["text"], relief="flat", borderwidth=0,
            font=("Microsoft YaHei UI", 9), insertbackground=COLORS["text"],
        )
        entry.pack(side="left", fill="x", expand=True, padx=(4, 10), pady=8, ipady=3)
        entry.bind("<Return>", lambda _event: self._answer_clarify(entry.get()))
        frame.grid()

    def _answer_clarify(self, value: str) -> None:
        text = " ".join(str(value).split())
        if not text:
            return
        self.prompt_input.delete("1.0", "end")
        self.prompt_input.insert("1.0", text)
        self._hide_prompt_placeholder()
        self._send_message()

    def _flush_queued_message(self) -> None:
        """本轮结束后把排队消息填回输入框并发送。"""

        if self._busy or not self._queued_message:
            return
        if self._closed or self._close_after_stop:
            return
        text, self._queued_message = self._queued_message, ""
        self.prompt_input.delete("1.0", "end")
        self.prompt_input.insert("1.0", text)
        self._hide_prompt_placeholder()
        self._send_message()

    def _send_message(
        self, *, recovery_action: RecoveryAction = RecoveryAction.READ_ONLY_INSPECT,
    ) -> None:
        if self._busy:
            # 输入框始终可用：忙碌时改为排队，本轮结束后自动发出，绝不静默丢弃。
            queued = self.prompt_input.get("1.0", "end-1c").strip()
            if not queued and not self._pending_attachments:
                return
            self._queued_message = queued
            self.prompt_input.delete("1.0", "end")
            self._restore_prompt_placeholder()
            self.status_var.set("已排队，当前步骤结束后自动发送。")
            return
        message = self.prompt_input.get("1.0", "end-1c").strip()
        attachments = list(self._pending_attachments)
        if attachments:
            try:
                attachments = [self.attachment_store.prepare_for_send(item) for item in attachments]
            except IncidentAttachmentError as exc:
                logger.warning(
                    "incident_attachment_prepare_failed session_id=%s error=%s",
                    self.session_id,
                    exc,
                )
                self.status_var.set(str(exc))
                return
        incident = self._displayed_session
        recovering = (isinstance(incident, IncidentSession) and incident.id == self.session_id
                      and workflow_actions(incident).can_resume)
        if not message and attachments and not recovering:
            if self.flow == FlowKind.INCIDENT and all(a.kind == AttachmentKind.IMAGE
                                                      for a in attachments):
                message = "请根据粘贴的异常界面截图定位并诊断问题。"
            else:
                message = "请根据本条消息的附件分析问题。"
        if not message and not recovering:
            self.status_var.set("请先输入任务内容。")
            return

        if (self.flow == FlowKind.INCIDENT and isinstance(incident, IncidentSession)
                and self.session_id == incident.id and not recovering and not attachments):
            try:
                number = selected_remediation(incident, message)
            except ValueError as exc:
                self.status_var.set(str(exc))
                return
            if number is not None:
                if self._start_incident_remediation(number):
                    self.prompt_input.delete("1.0", "end")
                return

        area_id = self._flow_areas[self.flow]
        preferred_project_ids: list[str] = []
        if self.session_id is None:
            try:
                if area_id:
                    candidates = self._area_candidates(area_id)
                    candidate_ids = {item.id for item in candidates}
                    project_config = next(
                        (item for item in candidates
                         if item.id == self._flow_projects[self.flow]), None,
                    ) or self._primary_area_project()
                    preferred_project_ids = [
                        project_id for project_id in self._flow_preferred[self.flow]
                        if project_id in candidate_ids
                    ]
                else:
                    project_config = next(
                        (p for p in self.workspace_service.list_projects()
                         if p.id == self._flow_projects[self.flow]), None,
                    )
            except Exception as exc:
                self.status_var.set(f"读取项目配置失败：{exc}")
                return
            if project_config is None:
                self.status_var.set(
                    "所选区域没有可用的项目目录。" if area_id
                    else "请先选择项目，或在系统配置的项目维护中新增项目。"
                )
                return
            project = project_config.id
            workspace = project_config.path
            validation_roots = (
                [item.path for item in self.workspace_service.list_projects()]
                if area_id else workspace
            )
            self.workspace_var.set(workspace)
            path = Path(workspace).expanduser()
            if not path.is_dir():
                self.status_var.set("配置的项目目录不存在，请在系统配置中重新选择。")
                return
        else:
            session = self._displayed_session
            if session is None or session.id != self.session_id:
                session = self._active_application().get_session(self.session_id)
            workspace = session.workspace
            validation_roots = (
                session.authorized_roots
                if isinstance(session, IncidentSession) and session.authorized_roots
                else workspace
            )
        try:
            validate_user_source_paths(validation_roots, message)
        except ValueError as exc:
            self.status_var.set(str(exc))
            return

        if self.session_id is None:
            if self.flow == FlowKind.DEVELOPMENT:

                def operation() -> AgentOutcome | IncidentOutcome:
                    start_args: dict = {"progress_sink": self._queue_progress}
                    if attachments:
                        start_args["attachments"] = attachments
                    if area_id:
                        start_args.update(
                            area_id=area_id,
                            preferred_project_ids=preferred_project_ids,
                        )
                    return self.application.start(path, message, project, **start_args)

            else:
                database_reference = self._active_incident_database_reference

                def operation() -> AgentOutcome | IncidentOutcome:
                    application = self._incident_application_for_database(database_reference)
                    start_args = {
                        "project": project,
                        "attachments": attachments,
                        "progress_sink": self._queue_progress,
                    }
                    if area_id:
                        start_args.update(
                            area_id=area_id,
                            preferred_project_ids=preferred_project_ids,
                        )
                    return application.start(path, message, None, **start_args)

        else:
            session_id = self.session_id
            if recovering:
                application = self._active_application()
                expected_version = incident.version
                command_id = str(uuid4())
                self._resume_draft = (message, attachments, len(incident.messages))

                def operation() -> IncidentOutcome:
                    return application.resume(
                        session_id, recovery_action, message=message, attachments=attachments,
                        command_id=command_id, expected_version=expected_version,
                        progress_sink=self._queue_progress,
                    )

            elif self.flow == FlowKind.DEVELOPMENT:

                def operation() -> AgentOutcome | IncidentOutcome:
                    return self.application.send(
                        session_id,
                        message,
                        **({"attachments": attachments} if attachments else {}),
                        progress_sink=self._queue_progress,
                    )

            else:
                current_application = self._active_application()
                if not isinstance(current_application, IncidentApplication) and not (
                    self._incident_application_injected
                ):
                    raise RuntimeError("Incident application is not configured.")
                current_session = current_application.get_session(session_id)
                database_reference = (
                    current_session.database_reference or self._active_incident_database_reference
                )

                def operation() -> AgentOutcome | IncidentOutcome:
                    application = self._incident_application_for_database(database_reference)
                    return application.send(
                        session_id,
                        message,
                        attachments=attachments,
                        progress_sink=self._queue_progress,
                    )

        self.prompt_input.delete("1.0", "end")
        self._pending_attachments.clear()
        self._refresh_attachment_display()
        if self.session_id is None:
            self._pending_history_title = message.splitlines()[0]
            if self.history_search_var.get():
                self.history_search_var.set("")
            self.task_title_var.set(self._pending_history_title[:60])
        self._history_failed = False
        action_label = "重新调查" if recovery_action == RecoveryAction.REPLAN else "继续"
        # 用户已提交答复，旧的澄清选项立即收起，等新决策返回后再决定是否显示。
        self._render_clarify_options(None)
        self._append_optimistic_user_message(message or action_label, attachments)
        self._update_open_histories()
        self._run_in_background(operation,
                                "正在继续只读调查" if recovering else "Claude Code 正在分析")

    def _sync_git(self) -> None:
        if self._busy:
            return
        if self.session_id:
            session = self._active_application().get_session(self.session_id)
            if getattr(session, "pending_approval", None) is not None:
                self.status_var.set("请先拒绝当前审批方案，再更新代码并重新调查。")
                return
            workspace = session.workspace
        else:
            project = next(
                (p for p in self.projects if p.id == self._flow_projects[self.flow]), None,
            )
            if project is None:
                self.status_var.set("请先选择项目并配置 Git 目标。")
                return
            workspace = project.path
        self._set_busy(True, "正在更新代码")

        def run() -> None:
            try:
                app = self._active_application()
                result = app.sync_git(workspace)
                self._result_queue.put(("git_result", f"代码已更新到 {result[:12]}"))
            except Exception as exc:
                self._result_queue.put(("git_error", exc))

        threading.Thread(target=run, name="git-sync", daemon=True).start()

    def _publish_git(self, preview: dict | None = None) -> None:
        if self._busy or self.flow != FlowKind.DEVELOPMENT or not self.session_id:
            return
        if preview is None:
            session_id = self.session_id
            self._set_busy(True, "正在准备提交预览")

            def prepare() -> None:
                try:
                    result = self.application.git_preview(session_id)
                    self._result_queue.put(("git_preview", result))
                except Exception as exc:
                    self._result_queue.put(("git_error", exc))

            threading.Thread(target=prepare, name="git-preview", daemon=True).start()
            return
        files = "\n".join(preview["files"][:30])
        if len(preview["files"]) > 30:
            files += f"\n…另外 {len(preview['files']) - 30} 个文件"
        if not messagebox.askokcancel(
            "审阅提交文件",
            f"目标：{preview['remote']} / {preview['branch']}\n"
            f"{'重试推送已有本地提交' if preview['pending_push'] else '创建提交并推送'}\n"
            f"涉及以下 {len(preview['files'])} 个文件：\n{files}",
            parent=self.root,
        ):
            return
        summary = simpledialog.askstring(
            "修改摘要", "请填写简短的单行修改内容：",
            initialvalue=preview.get("summary", ""), parent=self.root,
        )
        if not summary:
            return
        session_id = self.session_id
        self._set_busy(True, "正在提交并推送")

        def run() -> None:
            try:
                result = self.application.git_publish(
                    session_id, summary, preview["fingerprint"],
                )
                message = f"已推送提交 {result['commit'][:12]}"
                if result.get("partial"):
                    pending = len(result.get("failed") or []) + len(
                        result.get("skipped") or [],
                    )
                    message += f"；{pending} 个项目未发布"
                self._result_queue.put(("git_result", message))
            except Exception as exc:
                self._result_queue.put(("git_error", exc))

        threading.Thread(target=run, name="git-publish", daemon=True).start()

    def _append_optimistic_user_message(
        self,
        message: str,
        attachments: list[MessageAttachment] | None = None,
    ) -> None:
        images = dict(self._transcript_attachments)
        entries = list(self._transcript_entries)
        times = list(self._transcript_times)
        times.extend([None] * (len(entries) - len(times)))
        if attachments:
            images[len(entries)] = attachments
        entries.append(("user", message))
        times.append(datetime.now().astimezone())
        self._replace_transcript(entries, message_times=times, attachments=images)
        self.transcript.see("end")

    def _choose_images(self) -> None:
        if self._busy:
            return
        paths = filedialog.askopenfilenames(
            parent=self.root.winfo_toplevel(), title="添加图片",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.gif")],
        )
        if paths:
            self._add_images([Path(path) for path in paths])

    def _choose_files(self) -> None:
        if self._busy:
            return
        patterns = " ".join("*" + suffix for suffix in sorted(SUPPORTED_TEXT_SUFFIXES))
        paths = filedialog.askopenfilenames(parent=self.root.winfo_toplevel(), title="选择文件",
                                            filetypes=[("文本、日志和源码", patterns)])
        if paths:
            self._add_attachments(self.attachment_store.import_text_files,
                                  [Path(path) for path in paths])

    def _on_prompt_paste(self, _event: tk.Event[tk.Misc]) -> str | None:
        if self._busy:
            return None
        return self._add_images()

    def _add_images(self, paths: list[Path] | None = None) -> str | None:
        if paths:
            return self._add_attachments(self.attachment_store.import_image_files, paths)
        return self._add_attachments(self.attachment_store.capture_clipboard_images)

    def _add_attachments(self, loader, *args) -> str | None:
        try:
            items = loader(*args, 5 - len(self._pending_attachments))
        except (ValueError, OSError) as exc:
            self.status_var.set(str(exc))
            return "break"
        if not items:
            return None
        self._pending_attachments.extend(items)
        self._refresh_attachment_display()
        self._hide_prompt_placeholder()
        self.status_var.set("附件已添加。")
        return "break"

    def _clear_pending_attachments(self, attachment_id: str | None = None) -> None:
        if not self._pending_attachments:
            return
        for item in self._pending_attachments.copy():
            if attachment_id is None or item.id == attachment_id:
                self._pending_attachments.remove(item)
                try:
                    self.attachment_store.discard_draft(item)
                except OSError:
                    logger.warning("Unable to remove draft attachment copy: %s", item.id)
        self._refresh_attachment_display()
        if self._pending_attachments:
            self.status_var.set(f"待发送 {len(self._pending_attachments)} 个附件。")
        else:
            self.status_var.set("待发送附件已清空。")
            self._restore_prompt_placeholder()

    def _layout_attachment_tiles(self, _event=None) -> None:
        columns = max(1, self.attachment_tiles.winfo_width() // (TILE_WIDTH + 4))
        for i, tile in enumerate(self.attachment_tiles.winfo_children()):
            tile.grid(row=i // columns, column=i % columns, sticky="w", padx=2, pady=2)

    def _refresh_attachment_display(self) -> None:
        self._update_resume_caption()
        for tile in self.attachment_tiles.winfo_children():
            tile.destroy()
        count = len(self._pending_attachments)
        if not count:
            self.attachment_status_var.set("")
            self.attachment_frame.grid_remove()
            return
        self.attachment_status_var.set(f"待发送 · {count} 个附件")
        for number, item in numbered_attachments(self._pending_attachments):
            AttachmentTile(self.attachment_tiles, item, number, self._clear_pending_attachments)
        self._layout_attachment_tiles()
        self.attachment_frame.grid()

    def _toggle_incident_details(self) -> None:
        if self._busy or self.flow != FlowKind.INCIDENT or not self.session_id:
            return
        session = self._displayed_session
        if not isinstance(session, IncidentSession) or session.id != self.session_id:
            return
        anchor = self._chat_renderer.reading_anchor()
        self._show_incident_details = not self._show_incident_details
        self._render_incident_session(session, refresh_analysis=False)
        self._chat_renderer.restore_anchor(anchor)

    @timed_ui
    def _start_incident_remediation(self, solution_number: int | None = None) -> bool:
        """点击只授权生成方案；写权限仍由后续的批准按钮单独授予。"""
        if self._busy or self.flow != FlowKind.INCIDENT or not self.session_id:
            return False
        incident = self._displayed_session
        if not isinstance(incident, IncidentSession) or incident.id != self.session_id:
            return False
        actions = workflow_actions(incident)
        if not actions.can_remediate:
            number = actions.solution_to_recheck
            if number:
                message = f"重新核对上一轮方案 {number}"
                reference = incident.database_reference or self._active_incident_database_reference

                def recheck():
                    source = self._incident_application_for_database(reference)
                    if source.get_session(incident.id).revision != incident.revision:
                        raise ValueError("诊断结果已更新，请重新打开诊断再核对。")
                    return source.send(incident.id, message, progress_sink=self._queue_progress)

                self._append_optimistic_user_message(message, [])
                self._run_in_background(recheck, "正在只读核对所选方案")
            return False
        project_id = self._flow_projects[FlowKind.INCIDENT]
        target = self._open_task_window(flow=FlowKind.DEVELOPMENT, project_id=project_id,
                                        remediation=True)
        if target is None:
            return False
        target._restore_session_project(incident)
        target.flow_caption_var.set("异常处理 · 正在核对诊断并准备修复方案")
        target.task_title_var.set("异常处理：" + incident.problem[:48])
        target._pending_history_title = target.task_title_var.get()
        target._update_open_histories()
        source = self.incident_application

        def prepare():
            current = source.get_session(incident.id)
            if current.revision != incident.revision:
                raise ValueError("诊断结果已更新，请重新打开诊断并审阅最新方案。")
            validate_remediation(current, solution_number)
            if not target._applications_injected:
                target.application = target._build_current_development_application()
            return target.application.start_incident_remediation(
                current, progress_sink=target._queue_progress,
                **({"solution_number": solution_number} if solution_number is not None else {}),
            )

        target._run_in_background(prepare, "正在生成异常处理方案")
        return True

    def _approve(self) -> None:
        if (
            self.flow != FlowKind.DEVELOPMENT
            or self._busy
            or not self.session_id
            or self._displayed_session is None
            or self._displayed_session.id != self.session_id
            or not workflow_actions(self._displayed_session).can_approve
            or self._reviewed_approval_version is None
        ):
            return
        session_id = self.session_id
        # 捕获屏幕上已审阅的版本，避免后台排队时批准其他窗口刚更新的方案。
        expected_version = self._reviewed_approval_version
        self._run_in_background(
            lambda: self.application.approve(
                session_id,
                expected_version=expected_version,
                progress_sink=self._queue_progress,
            ),
            "Claude Code 正在执行已批准的操作",
        )

    def _recheck_approval(self) -> None:
        if self.flow != FlowKind.DEVELOPMENT or self._busy or not self.session_id:
            return
        session_id = self.session_id
        self._run_in_background(
            lambda: self.application.send(
                session_id,
                "请只读重新核对当前方案的目标文件、读取依据和审批缺口。"
                "保留已明确的需求，补齐证据后重新生成可审阅方案，等待用户批准。",
                progress_sink=self._queue_progress,
            ),
            "正在重新核对方案依据",
        )

    def _reject(self) -> None:
        if self.flow != FlowKind.DEVELOPMENT or self._busy or not self.session_id:
            return
        reason = simpledialog.askstring(
            "要求调整方案",
            "提交后将撤回当前审批，由 ACE 只读调查并更新方案。\n请填写需要调整的内容：",
            parent=self.root,
        )
        if reason is None or not reason.strip():
            return
        session_id = self.session_id
        self._run_in_background(
            lambda: self.application.reject(
                session_id,
                reason,
                progress_sink=self._queue_progress,
            ),
            "Claude Code 正在按只读范围继续",
        )

    def _resume_recovery(self) -> None:
        if self._busy or not self.session_id:
            return
        if self.flow == FlowKind.INCIDENT:
            if workflow_actions(self._displayed_session).can_resume:
                self._send_message()
            return
        session_id = self.session_id
        application = self._active_application()
        self._run_in_background(
            lambda: application.resume(
                session_id,
                RecoveryAction.READ_ONLY_INSPECT,
                progress_sink=self._queue_progress,
            ),
            "Claude Code 正在只读检查恢复现场",
        )

    def _finish_incident_trace(self) -> None:
        if self.flow != FlowKind.INCIDENT or self._trace_finish_requested:
            return
        if self._busy:
            if not self._active_task_id or self._running_trace_cycle is None:
                return
            try:
                self.incident_application.request_finish_trace(
                    self._active_task_id, expected_cycle=self._running_trace_cycle,
                )
            except (ValueError, OSError, RuntimeError) as exc:
                self.status_var.set(str(exc))
                return
            self._trace_finish_requested = True
            self._sync_controls()
            self.status_var.set("正在结束追查，按已核实的证据生成方案。")
            return
        session = self._displayed_session
        if (not isinstance(session, IncidentSession) or session.id != self.session_id
                or not session.can_finish_trace):
            return
        self._run_in_background(
            lambda: self.incident_application.finish_trace(
                session.id, expected_cycle=session.cycle_number, expected_version=session.version,
                progress_sink=self._queue_progress,
            ),
            "正在按直接原因生成方案",
        )

    def _replan_recovery(self) -> None:
        if self._busy or not self.session_id:
            return
        if self.flow == FlowKind.INCIDENT:
            if workflow_actions(self._displayed_session).can_resume:
                self._send_message(recovery_action=RecoveryAction.REPLAN)
            return
        session_id = self.session_id
        application = self._active_application()
        self._run_in_background(
            lambda: application.resume(
                session_id,
                RecoveryAction.REPLAN,
                progress_sink=self._queue_progress,
            ),
            "Claude Code 正在重新调查并制定方案",
        )

    def _cancel_recovery(self) -> None:
        if self._busy or not self.session_id:
            return
        if not messagebox.askyesno(
            "取消任务",
            (
                "确认取消此任务？现有工作区内容不会被自动回滚。"
                if self.flow == FlowKind.DEVELOPMENT
                else "确认取消此异常诊断？已读取的数据不会写回数据库。"
            ),
            parent=self.root,
        ):
            return
        session_id = self.session_id
        application = self._active_application()
        self._run_in_background(
            lambda: application.cancel(
                session_id,
                progress_sink=self._queue_progress,
            ),
            "正在取消任务",
        )

    def _request_stop(self) -> None:
        if not self._busy or not self._task_operation or self._stop_pending:
            return
        if not self._active_task_id:
            self._stop_when_ready = True
            self.status_var.set("正在初始化，任务保存后将立即请求停止。")
            return
        try:
            self._active_application().request_stop(self._active_task_id)
        except Exception as exc:
            self.status_var.set(f"停止请求保存失败：{exc}")
            self._close_after_stop = False
            return
        self._stop_pending = True
        self.stop_button.configure(text="正在停止", state="disabled")
        self.status_var.set("正在停止：等待当前操作安全结束并保存状态。")

    def _run_in_background(
        self,
        operation: Callable[[], AgentOutcome | IncidentOutcome],
        label: str,
    ) -> None:
        if self._closed or self._close_after_stop:
            return
        self._task_operation = True
        self._history_failed = False
        self._active_task_id = self.session_id
        self._analysis_generation += 1
        self._analysis_next_poll = 0.0
        self._stop_pending = False
        self._stop_when_ready = False
        self._set_busy(True, label)

        def worker() -> None:
            try:
                self._result_queue.put(("success", operation()))
            except Exception as exc:
                logger.exception(
                    "desktop_operation_failed flow=%s session_id=%s",
                    self.flow.value,
                    self.session_id,
                )
                self._result_queue.put(("error", exc))

        threading.Thread(target=worker, name="agent-turn", daemon=True).start()

    def _queue_progress(self, event: ProgressEvent) -> None:
        self._result_queue.put(("progress", event))

    def _drain_results(self) -> None:
        if self._closed:
            return
        try:
            deadline = time.monotonic() + .025
            while time.monotonic() < deadline:
                kind, payload = self._result_queue.get_nowait()
                if kind == "history":
                    generation, rows, error = payload
                    if generation == self._history_generation:
                        # 读取历史期间其他会话可完成，按 ID 合并最新快照及其余历史。
                        updates = self._history_updates or {}
                        self._history_updates = None
                        if error:
                            self.status_var.set(f"读取历史任务失败：{error}")
                        else:
                            self._refresh_overview([
                                *reversed(updates.values()),
                                *(s for s in rows if s.id not in updates),
                            ])
                            self._filter_history()
                    continue
                if kind == "progress":
                    if isinstance(payload, ProgressEvent):
                        self._present_progress(payload)
                    continue
                if kind == "analysis_events":
                    generation, identity, events = payload
                    self._analysis_poll_pending = False
                    if (generation == self._analysis_generation
                            and identity == self._analysis_identity
                            and self._busy and self._task_operation):
                        if events is None:
                            self._analysis_next_poll = time.monotonic() + 5
                        else:
                            self._analysis_dirty |= self._analysis_trace.append(events)
                            if len(events) == 200:
                                self._analysis_next_poll = 0.0
                    continue
                if kind == "git_preview":
                    self._set_busy(False)
                    if not self._close_after_stop:
                        if self._conversations.visible is self:
                            self._publish_git(payload)
                        else:
                            self._deferred_git_preview = payload
                            self.status_var.set("Git预览已就绪，切回会话后审阅。")
                    continue
                if kind in {"git_result", "git_error"}:
                    self._set_busy(False)
                    message = str(payload) if kind == "git_result" else f"Git 操作失败：{payload}"
                    self.status_var.set(message)
                    if kind == "git_error":
                        if self._conversations.visible is self:
                            messagebox.showerror("Git 操作失败", str(payload), parent=self.root)
                        else:
                            self._deferred_error = message
                    continue
                self._set_busy(False)
                resume_draft, self._resume_draft = self._resume_draft, None
                # 渲染完本轮结果后再发送排队消息，避免与当前结果处理交错。
                self.root.after(50, self._flush_queued_message)
                if kind == "success":
                    outcome = payload
                    if self.flow == FlowKind.DEVELOPMENT and not isinstance(outcome, AgentOutcome):
                        raise TypeError("Development operation returned an invalid outcome.")
                    if self.flow == FlowKind.INCIDENT and not isinstance(outcome, IncidentOutcome):
                        raise TypeError("Incident operation returned an invalid outcome.")
                    self.session_id = outcome.session_id
                    self._flow_session_ids[self.flow] = outcome.session_id
                    session = self._active_application().get_session(outcome.session_id)
                    self._pending_history_title = ""
                    self._history_failed = False
                    self._render_active_session(session)
                    self._update_open_histories(session)
                else:
                    self._history_failed = True
                    if not self.session_id and self._active_task_id:
                        self.session_id = self._active_task_id
                        self._flow_session_ids[self.flow] = self.session_id
                    if (not self.session_id and self._pending_history_title
                            and self._transcript_entries
                            and self._transcript_entries[-1][0] == "user"):
                        # 创建任务前失败，草稿和附件可编辑重发，避免留下重复的已发送消息。
                        last = len(self._transcript_entries) - 1
                        self.prompt_input.insert("1.0", self._transcript_entries[last][1])
                        self._pending_attachments = self._transcript_attachments.pop(last, [])
                        self._replace_transcript(
                            self._transcript_entries[:last],
                            message_times=self._transcript_times[:last],
                            attachments=self._transcript_attachments,
                        )
                        self._refresh_attachment_display()
                    self._update_open_histories()
                    self.status_var.set(f"操作失败：{payload}")
                    if self._conversations.visible is self:
                        messagebox.showerror("操作失败", str(payload), parent=self.root)
                    else:
                        self._deferred_error = str(payload)
                    if self.session_id:
                        try:
                            session = self._active_application().get_session(self.session_id)
                            self._render_active_session(session)
                        except Exception:
                            session = None
                        if resume_draft:
                            text, attachments, previous_count = resume_draft
                            # 已被宿主接收的附件仍归消息所有，避免重送或作为草稿被误删。
                            received = session and any(
                                item.role == MessageRole.USER
                                and (not text or item.content == text)
                                and item.attachments == attachments
                                for item in session.messages[previous_count:]
                            )
                            if not received and (text or attachments):
                                self.prompt_input.insert("1.0", text)
                                self._pending_attachments = attachments
                                self._refresh_attachment_display()
        except queue.Empty:
            pass
        finally:
            if self._close_conversation_pending and not self._busy:
                self._close_conversation_pending = False
                self._reset_conversation()
            self._poll_analysis()
            if self._close_after_stop and not self._busy:
                if not self._primary_window or len(self._window_group) == 1:
                    self._destroy_window()
                else:
                    self.root.after(100, self._drain_results)
            else:
                self.root.after(100, self._drain_results)

    def _poll_analysis(self) -> None:
        """每秒后台读取一页新事件；延迟回复按窗口、任务及轮次隔离。"""
        if (self._analysis_dirty and self._conversations.visible is self
                and not self.transcript.tag_ranges("sel")):
            self._analysis_dirty = False
            self._render_transcript(progress_only=True)
        if (self._closed or not self._busy or not self._task_operation
                or not self._active_task_id or self._analysis_poll_pending
                or time.monotonic() < self._analysis_next_poll):
            return
        application = self._active_application()
        if not callable(getattr(application, "events", None)):
            return
        identity = (self.flow, self._active_task_id)
        if identity != self._analysis_identity:
            self._restore_analysis(None)
            self._analysis_identity = identity
        generation, cursor = self._analysis_generation, self._analysis_trace.cursor
        self._analysis_poll_pending = True
        self._analysis_next_poll = time.monotonic() + 1

        def read_events() -> None:
            try:
                events = application.events(identity[1], after_sequence=cursor, limit=200)
            except Exception:
                logger.warning("analysis_events_read_failed task_id=%s", identity[1])
                events = None
            self._result_queue.put(("analysis_events", (generation, identity, events)))

        threading.Thread(target=read_events, name="analysis-events", daemon=True).start()

    def _set_busy(self, busy: bool, label: str = "") -> None:
        self._busy = busy
        self._running_trace_cycle = None
        self._trace_finish_requested = False
        if self._task_operation:
            self._analysis_dirty = True
        if not busy:
            self._task_operation = False
            self._stop_pending = False
        self._busy_label = label
        self._busy_tick = 0
        self._progress_animation_token += 1
        self._pending_progress_event = None
        if busy:
            self.workflow_detail_var.set("正在获取证据；关键阶段返回后展示推进依据和证据缺口。")
        else:
            self.activity_dot.itemconfigure(self.activity_spinner, state="hidden")
            self.activity_dot.itemconfigure(self.activity_dot_oval, state="normal")
        self._sync_controls()
        if busy:
            workflow = (
                ProgressWorkflow.DEVELOPMENT
                if self.flow == FlowKind.DEVELOPMENT
                else ProgressWorkflow.INCIDENT
            )
            self._present_progress(
                ProgressEvent.for_phase(
                    workflow,
                    ProgressPhase.PREPARING_CONTEXT,
                    task_id=self.session_id,
                ),
                immediate=True,
            )
            self._animate_busy_status()
        elif self.session_id:
            try:
                self._set_status(self._active_application().get_session(self.session_id).status)
            except Exception:
                self._set_status(None)
        else:
            self._set_status(None)

    def _animate_busy_status(self) -> None:
        if not self._busy:
            return
        self._busy_tick += 1
        if self._progress_event is None:
            self.status_var.set(
                "正在停止：等待安全边界" if self._stop_pending else self._busy_label
            )
        self.status_badge.configure(
            text=("排队中" if self._progress_event
                  and self._progress_event.phase.value == "queued" else "处理中"),
            fg=COLORS["progress_accent"],
            bg=COLORS["progress_accent_soft"],
            highlightbackground=COLORS["progress_border"],
        )
        self.root.after(450, self._animate_busy_status)

    def _present_progress(
        self,
        event: ProgressEvent,
        *,
        immediate: bool = False,
    ) -> None:
        if self._task_operation and event.task_id:
            if self._active_task_id and self._active_task_id != event.task_id:
                return  # 窗口只能接收本次任务的进度，不能改变停止或审批目标。
            first_id = self._active_task_id is None
            self._active_task_id = event.task_id
            if self.flow == FlowKind.INCIDENT and event.trace_invalidated:
                self._running_trace_cycle = None
                self._trace_finish_requested = False
                self._sync_controls()
            elif (self.flow == FlowKind.INCIDENT and event.trace_cycle is not None
                  and self._running_trace_cycle != event.trace_cycle):
                self._running_trace_cycle = event.trace_cycle
                self._sync_controls()
            if first_id and self._pending_history_title:
                self._update_open_histories()
            if self._stop_when_ready:
                self._stop_when_ready = False
                self._request_stop()
        if self._stop_pending and event.active:
            self.status_var.set("正在停止：等待当前操作安全结束并保存状态。")
            return
        if immediate or not event.active:
            self._transition_progress(event, immediate=True)
            return
        if self._progress_event is not None and event.phase == self._progress_event.phase:
            self._progress_event = event
            self.activity_detail_var.set(event.detail or "")
            self.status_var.set(event.label)
            if event.assessment_summary:
                self.workflow_detail_var.set(event.assessment_summary)
            return
        elapsed = time.monotonic() - self._progress_changed_at
        if not immediate and self._progress_event is not None and elapsed < 0.65:
            self._pending_progress_event = event
            delay_ms = max(1, round((0.65 - elapsed) * 1000))
            self.root.after(delay_ms, self._flush_pending_progress)
            return
        self._transition_progress(event, immediate=immediate)

    def _flush_pending_progress(self) -> None:
        event = self._pending_progress_event
        self._pending_progress_event = None
        if event is not None:
            self._transition_progress(event)

    def _transition_progress(
        self,
        event: ProgressEvent,
        *,
        immediate: bool = False,
    ) -> None:
        self._pending_progress_event = None
        self._progress_animation_token += 1
        token = self._progress_animation_token
        if immediate or self._progress_event is None:
            self._apply_progress_copy(event)
            self._set_progress_text_color(COLORS["text"])
            return

        fade_target = COLORS["subtle"]
        for step in range(1, 5):
            self.root.after(
                step * 32,
                lambda current=step: self._progress_fade_frame(
                    token,
                    _blend_hex(COLORS["text"], fade_target, current / 4),
                ),
            )
        self.root.after(138, lambda: self._swap_progress_copy(token, event))
        for step in range(1, 6):
            self.root.after(
                138 + step * 34,
                lambda current=step: self._progress_fade_frame(
                    token,
                    _blend_hex(fade_target, COLORS["text"], current / 5),
                ),
            )

    def _swap_progress_copy(self, token: int, event: ProgressEvent) -> None:
        if token == self._progress_animation_token:
            self._apply_progress_copy(event)

    def _progress_fade_frame(self, token: int, color: str) -> None:
        if token == self._progress_animation_token:
            self._set_progress_text_color(color)

    def _apply_progress_copy(self, event: ProgressEvent) -> None:
        self._progress_event = event
        self._progress_changed_at = time.monotonic()
        key, state = self._history_key, self._history_activity()
        if key and state:
            for page in self._window_group:
                if page._history_scope() == self._history_scope() and not page._closed:
                    page.history_indicators.states[key] = state
                    if self._conversations.visible is page:
                        page.history_indicators.paint()
        self.activity_var.set(event.label)
        self.activity_detail_var.set(event.detail or "")
        self.status_var.set(event.label)
        if event.assessment_summary:
            self.workflow_detail_var.set(event.assessment_summary)

    def _set_progress_text_color(self, color: str) -> None:
        self.activity_label.configure(fg=color)
        self.activity_detail_label.configure(fg=_blend_hex(color, COLORS["muted"], 0.55))

    def _animate_progress_pulse(self) -> None:
        if not hasattr(self, "activity_dot"):
            return
        if self._busy and self._progress_event and self._progress_event.active:
            self._progress_pulse_tick += 1
            self.activity_dot.itemconfigure(self.activity_dot_oval, state="hidden")
            self.activity_dot.itemconfigure(
                self.activity_spinner,
                state="normal",
                start=-(self._progress_pulse_tick * 24) % 360,
            )
        else:
            self._progress_pulse_tick = 0
            self.activity_dot.itemconfigure(self.activity_spinner, state="hidden")
            self.activity_dot.itemconfigure(
                self.activity_dot_oval,
                fill="#B8C2D1",
                state="normal",
            )
        if self._primary_window and self._window_group:
            # 整个工作台共享一个历史转圈时钟，仅更新可见会话的可见行。
            visible = self._visible_client
            visible.history_indicators.animate()
        self.root.after(80, self._animate_progress_pulse)

    def _set_status(self, status: AgentStatus | IncidentStatus | None) -> None:
        if isinstance(status, IncidentStatus):
            label, color = INCIDENT_STATUS_PRESENTATION[status]
        else:
            label, color = STATUS_PRESENTATION[status]
        surface, border = STATUS_SURFACES[status]
        self.status_badge.configure(
            text=label,
            fg=color,
            bg=surface,
            highlightbackground=border,
        )
        if not self._busy and status is None:
            self.status_var.set("就绪")

    def _session_scope_summary(self, session: IncidentSession) -> str:
        names = {project.id: project.name for project in self.projects}
        preferred = [
            names.get(project_id, project_id)
            for project_id in session.preferred_project_ids
        ]
        touched = [
            names.get(project_id, project_id)
            for project_id in session.touched_project_ids
            if project_id not in session.preferred_project_ids
        ]
        expanded = [
            names.get(project_id, project_id)
            for project_id in session.expanded_project_ids
        ]
        parts = ["优先：" + ("、".join(preferred) if preferred else "自动")]
        if touched:
            parts.append("已涉及（未勾选）：" + "、".join(touched))
        if expanded:
            parts.append("已扩展：" + "、".join(expanded))
        return "；".join(parts)

    def _sync_controls(self) -> None:
        """Keep controls consistent with the durable task state and current worker."""

        session = self._displayed_session
        if session is not None and session.id != self.session_id:
            session = None
        actions = workflow_actions(
            session, busy=self._busy, task_running=self._busy and self._task_operation,
        )
        budget_pause = (not self._busy and isinstance(session, IncidentSession)
                        and session.trace_budget_exhausted and actions.can_resume)
        finish_trace = (self._running_trace_cycle is not None if self._busy
                        else actions.can_finish_trace)
        if budget_pause or finish_trace:
            self.trace_controls.grid()
            if budget_pause:
                self.trace_continue.grid()
                hint = ("本轮预算已用完。直接原因已确认，是否继续追查上游根因？" if finish_trace
                        else "本轮预算已用完，直接原因尚未确认。")
                self.trace_hint.configure(text=hint)
                self.trace_hint.grid()
            else:
                self.trace_continue.grid_remove()
                self.trace_hint.grid_remove()
            if finish_trace:
                self.trace_finish.configure(
                    text="取消" if budget_pause else "结束追查并生成方案",
                    state="disabled" if self._trace_finish_requested else "normal",
                )
                self.trace_finish.grid()
            else:
                self.trace_finish.grid_remove()
        else:
            self.trace_controls.grid_remove()
        if actions.can_remediate or actions.solution_to_recheck:
            label = (f"重新核对方案 {actions.solution_to_recheck}"
                     if actions.solution_to_recheck else "进入异常处理")
            self.remediation_button.configure(text=label)
            self.remediation_button.grid()
        else:
            self.remediation_button.grid_remove()
        self.incident_details_button.configure(state="disabled" if self._busy else "normal")
        can_start_new = not self._window_group or not self._window_group[0]._close_after_stop
        can_send = (actions.can_send or (self.session_id is None and not self._busy)
                    or (isinstance(session, IncidentSession) and actions.can_resume))
        self._resize_prompt()
        self.approval_text.configure(height=12)
        self.new_task_button.configure(state="normal" if can_start_new else "disabled")
        area_locked = self.session_id is not None or self._busy
        self.area_combo.configure(
            state="readonly" if (not area_locked and can_start_new) else "disabled",
        )
        if self._busy:
            chip_state = "locked"
        elif self._project_scope_editable(session):
            chip_state = "normal" if can_start_new else "disabled"
        else:
            chip_state = "locked"
        self.project_chip.set_state(chip_state)
        # 输入框始终保持可编辑：执行中提交的消息会排队，而不是被禁用或丢弃。
        self.prompt_input.configure(state="normal")
        self.send_button.configure(state="normal" if can_send else "disabled")
        self.git_sync_button.configure(state="disabled" if self._busy else "normal")
        can_publish = (not self._busy and isinstance(session, AgentSession)
                       and session.task_state == TaskState.COMPLETED)
        self.git_publish_button.configure(state="normal" if can_publish else "disabled")
        can_review = actions.can_approve or actions.can_recheck_approval
        self.approve_button.configure(state="normal" if can_review or actions.can_resume
                                      else "disabled")
        self.reject_button.configure(state="normal" if actions.can_reject or actions.can_resume
                                     else "disabled")
        self.recovery_replan_button.configure(state="normal" if actions.can_resume else "disabled")
        self.stop_button.configure(
            text="正在停止" if self._stop_pending else "停止",
            state="normal" if actions.can_stop and not self._stop_pending else "disabled",
        )
        if actions.can_stop:
            self.send_button.grid_remove()
            self.stop_button.grid()
        else:
            self.stop_button.grid_remove()
            self.send_button.grid()
        self.model_shortcut.configure(state="disabled" if self._busy else "normal")
        self.history_search.configure(state="normal")
        self._update_responsive_layout()
        self.sessions_list.configure(state="normal")
        self.model_config_button.configure(state="normal" if not self._busy else "disabled")
        self.knowledge_database_button.configure(state="normal" if not self._busy else "disabled")
        self.development_flow_button.set_enabled(can_start_new)
        self.incident_flow_button.set_enabled(
            can_start_new and self.incident_application is not None
        )

    def _set_approval_content(self, session_id: str, content: str) -> None:
        """同一份方案仅更新按钮状态，保留折叠状态和正文阅读位置。"""
        key = (self.flow, session_id, content)
        if key != self._approval_content_key:
            self._approval_content_key = key
            self._review_reading = True
            self.approval_text.configure(state="normal")
            self.approval_text.delete("1.0", "end")
            if not hasattr(self, "_approval_renderer"):
                self._approval_renderer = ChatTranscript(self.approval_text)
                self.approval_text.tag_configure(
                    "approval_body", lmargin1=12, lmargin2=12, rmargin=12,
                    spacing1=2, spacing2=4, spacing3=5,
                )
            insert_markdown(self.approval_text, content, "approval_body")
            self.approval_text.yview_moveto(0.0)
            self.approval_text.configure(state="disabled")
        self._approval_visible = True
        self._update_responsive_layout()

    def _show_approval(self, session: AgentSession) -> None:
        approval = session.pending_approval
        self._reviewed_approval_version = session.version if approval is not None else None
        self.approval_issue.grid_remove()
        if approval is None and session.task_state in {
            TaskState.PAUSED,
            TaskState.RECOVERY_REQUIRED,
        }:
            recovery = next(
                (artifact for artifact in reversed(session.artifacts)
                 if artifact.type.value == "recovery_report"), None,
            )
            self.approval_title.configure(text="恢复任务 · 先只读核对")
            self.reject_button.configure(text="取消任务", command=self._cancel_recovery)
            self.approve_button.configure(text="继续任务（先核对）", command=self._resume_recovery)
            self.recovery_replan_button.configure(text="重新规划", command=self._replan_recovery)
            self.recovery_replan_button.grid(row=0, column=2, padx=4)
            self.approve_button.grid_configure(column=3)
            self._set_approval_content(
                session.id,
                (session.last_decision.message if session.last_decision else "任务需要恢复。")
                + "\n\n请选择只读检查当前现场、放弃旧方案后重新规划，或取消任务。\n\n"
                + (f"恢复报告：{recovery.relative_path}" if recovery is not None
                   else "可继续任务，让 ACE 先只读核对现有证据。"),
            )
            return
        if approval is None:
            self._hide_approval()
            return
        self.reject_button.configure(text="要求调整", command=self._reject)
        self.approve_button.grid_configure(column=2)
        self.recovery_replan_button.grid_remove()
        is_modify = approval.scope == ApprovalScope.MODIFY
        snapshot = session.pending_approval_snapshot
        issues = approval_recheck_reasons(session)
        self.approval_title.configure(
            text=("方案需重新核对" if issues else "修改方案" if is_modify else "验证方案"),
        )
        if issues:
            # 固定提示仅保留摘要，完整原因留在可滚动正文中，避免挤掉方案和按钮。
            summaries = [issue if len(issue) <= 100 else issue[:100] + "…" for issue in issues[:3]]
            if len(issues) > 3 or any(len(issue) > 100 for issue in issues[:3]):
                summaries.append("完整原因见方案正文。")
            self.approval_issue.configure(text="\n".join(summaries))
            self.approval_issue.grid()
        self.approve_button.configure(
            text="重新核对" if issues else "批准执行" if is_modify else "批准并验证",
            command=self._recheck_approval if issues else self._approve,
        )
        self._set_approval_content(session.id, format_approval_details(approval, snapshot))

    def _show_incident_recovery(self, session: IncidentSession) -> None:
        self.approval_issue.grid_remove()
        self.approval_title.configure(text="恢复异常诊断")
        self.reject_button.configure(text="取消诊断", command=self._cancel_recovery)
        self.approve_button.configure(text="继续调查", command=self._resume_recovery)
        self.recovery_replan_button.configure(text="重新调查", command=self._replan_recovery)
        self.recovery_replan_button.grid(row=0, column=2, padx=4)
        self.approve_button.grid_configure(column=3)
        self._set_approval_content(
            session.id,
            (session.last_decision.message if session.last_decision else "诊断需要恢复。")
            + "\n\n可在输入框补充上游操作、报错原文或截图，也可直接继续。本次恢复以只读方式调查。",
        )

    def _hide_approval(self) -> None:
        self._reviewed_approval_version = None
        self._approval_visible = False
        self._approval_content_key = None
        self.recovery_replan_button.grid_remove()
        self.approve_button.grid_configure(column=2)
        self.approval_issue.grid_remove()
        self._review_reading = True
        self._update_responsive_layout()

    def _focus_prompt(self, _event: tk.Event[tk.Misc]) -> None:
        self.prompt_input.focus_set()
        self.prompt_placeholder.place_forget()

    def _hide_prompt_placeholder(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        self.prompt_placeholder.place_forget()

    def _restore_prompt_placeholder(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        if not self.prompt_input.get("1.0", "end-1c").strip():
            self.prompt_placeholder.place(x=13, y=11)

    def _on_return(self, event: tk.Event[tk.Text]) -> str | None:
        if event.state & 0x0001:  # Shift+Enter keeps the normal newline behavior.
            return None
        self._send_message()
        return "break"

    def _on_control_return(self, _event: tk.Event[tk.Text]) -> str:
        self._send_message()
        return "break"

    def _on_close(self) -> None:
        if self._primary_window and len(self._window_group) > 1:
            self._close_after_stop = True
            for child in list(self._window_group)[1:]:
                child._on_close()
        if self._busy:
            self._close_after_stop = True
            if self._task_operation:
                self._request_stop()
            else:
                self.status_var.set("正在等待当前操作结束并保存，完成后关闭窗口。")
            return
        if self._primary_window and len(self._window_group) > 1:
            self.status_var.set("正在等待各会话停止并保存，完成后退出。")
            return
        self._destroy_window()

    def _destroy_window(self) -> None:
        """仅清理本窗口的定时回调，避免销毁子窗影响其他会话的消息循环。"""
        self._closed = True
        if self._project_picker is not None:
            self._project_picker.hide()
        commands = set(self.root._tclCommands or ())
        for timer in self.root.tk.call("after", "info"):
            callback = self.root.tk.call("after", "info", timer)[0]
            if callback in commands:
                self.root.after_cancel(timer)
        primary = self._window_group[0]
        if self in self._window_group:
            self._window_group.remove(self)
        if not self._primary_window and self._pending_history_title:
            self._update_open_histories()
        self.root.destroy()
        if (not self._primary_window and not primary._close_after_stop
                and primary._visible_client is self):
            primary._show_conversation()
