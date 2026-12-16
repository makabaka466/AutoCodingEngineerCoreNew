"""底部消息输入区。每个会话独立持有输入控件和附件托盘。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable

from autocoding_agent.interfaces.desktop.widgets import (
    GlassPanel,
    ProjectSummaryChip,
    action_button,
)
from autocoding_agent.interfaces.desktop_theme import COLORS, IconButton, Tooltip


class MessageComposer:
    def __init__(
        self, main: tk.Frame, *, attachment_status: tk.StringVar, remediate: Callable,
        toggle_details: Callable, clear_attachments: Callable, show_context: Callable,
        open_model: Callable, send: Callable, stop: Callable, sync_git: Callable,
        publish_git: Callable, resume_trace: Callable, finish_trace: Callable,
        open_projects: Callable, leave_projects: Callable,
    ) -> None:
        self.composer_panel = GlassPanel(
            main,
            fill=COLORS["input"],
            radius=24,
            padding=8,
            autosize_height=True,
        )
        self.composer_panel.grid(
            row=3,
            column=0,
            sticky="ew",
            padx=(28, 28),
            pady=(8, 10),
        )
        self.composer_frame = self.composer_panel.content
        self.composer_frame.grid_columnconfigure(0, weight=1)

        composer_header = tk.Frame(self.composer_frame, bg=COLORS["input"])
        composer_header.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        composer_header.grid_columnconfigure(0, weight=1)
        incident_actions = tk.Frame(composer_header, bg=COLORS["input"])
        self.incident_actions = incident_actions
        incident_actions.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.remediation_button = action_button(
            incident_actions, "进入异常处理", remediate,
            background=COLORS["accent"], active_background=COLORS["accent_hover"],
        )
        self.remediation_button.grid(row=0, column=0, padx=(0, 8))
        self.remediation_button.grid_remove()
        self.incident_details_button = action_button(
            incident_actions, "查看诊断详情", toggle_details,
            background="#E8EEF9", active_background="#D8E4F7",
        )
        self.incident_details_button.grid(row=0, column=1)
        self.incident_details_button.grid_remove()

        self.trace_controls = tk.Frame(composer_header, bg=COLORS["input"])
        self.trace_controls.grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.trace_continue = action_button(
            self.trace_controls, "继续调查", resume_trace,
            background=COLORS["accent"], active_background=COLORS["accent_hover"],
        )
        self.trace_continue.grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.trace_finish = action_button(
            self.trace_controls, "结束追查并生成方案", finish_trace,
            background=COLORS["surface_subtle"], active_background=COLORS["panel_hover"],
        )
        self.trace_finish.grid(row=0, column=1, sticky="w")
        Tooltip(self.trace_finish, "结束上游追查，按已确认的直接原因生成方案")
        self.trace_hint = tk.Label(
            self.trace_controls, fg=COLORS["muted"], bg=COLORS["input"],
            font=("Microsoft YaHei UI", 9), anchor="w", justify="left", wraplength=430,
        )
        self.trace_hint.grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 0))
        self.trace_controls.grid_remove()

        self.prompt_input = tk.Text(
            self.composer_frame,
            height=2,
            bg=COLORS["input"],
            fg=COLORS["text"],
            insertbackground=COLORS["text"],
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            wrap="word",
            font=("Microsoft YaHei UI", 10),
            padx=12,
            pady=10,
            undo=True,
        )
        self.prompt_input.grid(row=3, column=0, sticky="ew", padx=2)
        self.prompt_placeholder = tk.Label(
            self.prompt_input,
            text="描述任务目标、约束条件，以及相关文件或页面线索…",
            font=("Microsoft YaHei UI", 9),
            fg=COLORS["subtle"],
            bg=COLORS["input"],
            cursor="xterm",
        )
        self.prompt_placeholder.place(x=13, y=11)
        self.prompt_input.bind("<FocusIn>", lambda _: self.composer_panel.configure(
            highlightthickness=1, highlightbackground=COLORS["border_strong"]), add="+")
        self.prompt_input.bind("<FocusOut>", lambda _: self.composer_panel.configure(
            highlightthickness=0), add="+")

        # 澄清选项：模型给出候选答复时显示可点选按钮 + 自由输入框。
        self.clarify_frame = tk.Frame(self.composer_frame, bg=COLORS["surface_subtle"])
        self.clarify_frame.grid(row=4, column=0, sticky="ew", padx=14, pady=(0, 6))
        self.clarify_frame.grid_remove()

        self.attachment_frame = tk.Frame(self.composer_frame, bg=COLORS["accent_soft"])
        self.attachment_frame.grid(row=5, column=0, sticky="ew", padx=14, pady=(0, 6))
        self.attachment_frame.grid_columnconfigure(0, weight=1)
        tk.Label(
            self.attachment_frame,
            textvariable=attachment_status,
            font=("Microsoft YaHei UI", 8, "bold"),
            fg=COLORS["accent"],
            bg=COLORS["accent_soft"],
            anchor="w",
            padx=10,
            pady=6,
        ).grid(row=0, column=0, sticky="ew")
        tk.Button(
            self.attachment_frame,
            text="清除",
            command=clear_attachments,
            font=("Microsoft YaHei UI", 8),
            fg=COLORS["muted"],
            bg=COLORS["accent_soft"],
            activebackground=COLORS["panel_hover"],
            relief="flat",
            borderwidth=0,
            cursor="hand2",
        ).grid(row=0, column=1, padx=(4, 8))
        self.attachment_tiles = tk.Frame(self.attachment_frame, bg=COLORS["input"])
        self.attachment_tiles.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.attachment_frame.grid_remove()

        action_row = tk.Frame(self.composer_frame, bg=COLORS["input"])
        action_row.grid(row=6, column=0, sticky="ew", padx=12, pady=(0, 11))
        action_row.grid_columnconfigure(2, weight=1)
        self.context_button = IconButton(
            action_row, "plus", "添加图片、文件或使用项目工具", show_context)
        self.context_button.grid(row=0, column=0, sticky="w")
        self.project_chip = ProjectSummaryChip(
            action_row,
            on_activate=open_projects,
            on_enter=lambda: open_projects(False),
            on_leave=leave_projects,
        )
        self.project_chip.grid(row=0, column=1, sticky="w", padx=(6, 0))
        self.model_shortcut = tk.Button(
            action_row, text="模型设置",
            command=open_model, bg=COLORS["input"],
            fg=COLORS["muted"], relief="flat", bd=0, font=("Microsoft YaHei UI", 9),
            cursor="hand2")
        self.model_shortcut.grid(row=0, column=3, sticky="e", padx=8)
        Tooltip(self.model_shortcut, "当前模型配置 · 点击打开设置")
        self.send_button = action_button(
            action_row,
            "发送任务",
            send,
            background=COLORS["accent"],
            active_background=COLORS["accent_hover"],
        )
        self.send_button.grid(row=0, column=4, sticky="e")
        self.stop_button = action_button(
            action_row, "停止", stop,
            background="#FBE8E6", active_background="#F4D4CF",
        )
        self.stop_button.grid(row=0, column=4, sticky="e")
        self.stop_button.grid_remove()
        self.stop_button.configure(state="disabled")
        self.git_sync_button = action_button(
            action_row, "更新代码", sync_git,
            background="#E8EEF9", active_background="#D8E4F7",
        )
        # 版本操作保留命令与权限状态，通过上下文菜单访问。
        self.git_publish_button = action_button(
            action_row, "提交并推送", publish_git,
            background="#E8EEF9", active_background="#D8E4F7",
        )
