"""右侧相互切换的调查详情和方案审阅视图。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable

from autocoding_agent.interfaces.chat_transcript import ChatTranscript
from autocoding_agent.interfaces.desktop.widgets import action_button
from autocoding_agent.interfaces.desktop_theme import COLORS
from autocoding_agent.interfaces.workspace_controls import SlimScrollbar


class ReviewPanels:
    def __init__(
        self, panes: tk.PanedWindow, *, close_analysis: Callable, return_to_review: Callable,
        open_analysis: Callable, toggle_review: Callable, approve: Callable,
        reject: Callable, replan: Callable,
    ) -> None:
        self.analysis_panel = tk.Frame(panes, bg=COLORS["surface"])
        self.analysis_panel.grid_columnconfigure(0, weight=1)
        self.analysis_panel.grid_rowconfigure(1, weight=1)
        analysis_header = tk.Frame(self.analysis_panel, bg=COLORS["surface"])
        analysis_header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=8)
        tk.Label(analysis_header, text="调查详情", bg=COLORS["surface"], fg=COLORS["text"],
                 font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
        close_detail = action_button(analysis_header, "收起", close_analysis,
                                    background=COLORS["surface"],
                                    active_background=COLORS["panel_hover"])
        close_detail.pack(side="right")
        self.analysis_review_button = action_button(
            analysis_header, "待审批方案", return_to_review,
            background=COLORS["panel"], active_background=COLORS["panel_hover"],
        )
        self.analysis_text = tk.Text(
            self.analysis_panel, wrap="word", width=1, relief="flat", bd=0,
            highlightthickness=0, font=("Microsoft YaHei UI", 10), bg=COLORS["surface"],
            fg=COLORS["text"], padx=8, pady=6, exportselection=False,
        )
        self.analysis_text.grid(row=1, column=0, sticky="nsew")
        analysis_scroll = SlimScrollbar(self.analysis_panel, command=self.analysis_text.yview)
        analysis_scroll.grid(row=1, column=1, sticky="ns")
        self.analysis_text.configure(yscrollcommand=analysis_scroll.set)
        self.detail_renderer = ChatTranscript(self.analysis_text, detail_view=True)

        self.approval_frame = tk.Frame(
            panes,
            bg=COLORS["surface"],
            highlightthickness=1,
            highlightbackground=COLORS["border_soft"],
        )
        self.approval_frame.grid_columnconfigure(0, weight=1)
        self.approval_frame.grid_rowconfigure(1, weight=1)
        approval_header = tk.Frame(self.approval_frame, bg=COLORS["surface"])
        approval_header.grid(row=0, column=0, columnspan=2, sticky="ew", padx=16, pady=(12, 5))
        approval_header.grid_columnconfigure(0, weight=1)
        self.approval_title = tk.Label(
            approval_header,
            text="修改方案",
            anchor="w",
            font=("Microsoft YaHei UI", 10, "bold"),
            fg=COLORS["warning"],
            bg=COLORS["surface"],
        )
        self.approval_title.grid(row=0, column=0, sticky="ew")
        self.review_analysis_button = action_button(
            approval_header, "调查详情", open_analysis,
            background=COLORS["surface"], active_background=COLORS["panel_hover"],
        )
        self.collapse_approval_button = action_button(
            approval_header, "收起方案", toggle_review,
            background=COLORS["surface"], active_background=COLORS["panel_hover"],
        )
        self.collapse_approval_button.grid(row=0, column=2, padx=(8, 0))
        self.approval_text = tk.Text(
            self.approval_frame,
            height=9,
            width=1,
            wrap="word",
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            font=("Microsoft YaHei UI", 11),
            fg=COLORS["text"],
            bg=COLORS["surface"],
            insertbackground=COLORS["text"],
            padx=10,
            pady=6,
        )
        self.approval_text.grid(row=1, column=0, sticky="nsew", padx=(8, 0))
        approval_scroll = SlimScrollbar(
            self.approval_frame, command=self.approval_text.yview
        )
        approval_scroll.grid(row=1, column=1, sticky="ns", padx=(0, 8))
        self.approval_text.configure(yscrollcommand=approval_scroll.set, state="disabled")

        approval_actions = tk.Frame(self.approval_frame, bg=COLORS["surface"])
        approval_actions.grid(row=2, column=0, columnspan=2, sticky="ew", padx=10, pady=(7, 11))
        approval_actions.grid_columnconfigure(0, weight=1)
        self.approval_issue = tk.Label(
            approval_actions, text="", anchor="w", justify="left", wraplength=380,
            fg=COLORS["warning"], bg=COLORS["surface"], font=("Microsoft YaHei UI", 9),
        )
        self.approval_issue.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(5, 0))
        self.approval_issue.grid_remove()
        self.approval_frame.bind(
            "<Configure>",
            lambda event: self.approval_issue.configure(wraplength=max(180, event.width - 40)),
        )
        self.reject_button = action_button(
            approval_actions,
            "要求调整",
            reject,
            background=COLORS["panel"],
            active_background=COLORS["panel_hover"],
        )
        self.reject_button.grid(row=0, column=1, padx=4)
        self.approve_button = action_button(
            approval_actions,
            "批准执行",
            approve,
            background=COLORS["accent"],
            active_background=COLORS["accent_hover"],
        )
        self.approve_button.grid(row=0, column=2, padx=4)
        self.recovery_replan_button = action_button(
            approval_actions,
            "重新规划",
            replan,
            background="#E8EEF9",
            active_background="#D8E4F7",
        )
        approval_header.bind("<Configure>", self.layout_controls)
        approval_actions.bind("<Configure>", self.layout_controls)

    def layout_controls(self, _event=None) -> None:
        """面板窄于实测文本宽度时分行，保留全部按钮和提示。"""
        header = self.approval_title.master
        show_analysis = bool(self.review_analysis_button.winfo_manager())
        header_needed = (self.approval_title.winfo_reqwidth()
                         + self.collapse_approval_button.winfo_reqwidth() + 12)
        if show_analysis:
            header_needed += self.review_analysis_button.winfo_reqwidth() + 8
        narrow = 1 < header.winfo_width() < header_needed
        self.approval_title.grid_configure(columnspan=3 if narrow else 1)
        self.collapse_approval_button.grid_configure(row=int(narrow))
        if show_analysis:
            self.review_analysis_button.grid_configure(row=int(narrow))

        buttons = [self.reject_button]
        if self.recovery_replan_button.winfo_manager():
            buttons.append(self.recovery_replan_button)
        buttons.append(self.approve_button)
        action_width = self.approve_button.master.winfo_width()
        stacked = 1 < action_width < sum(btn.winfo_reqwidth() + 8 for btn in buttons)
        for index, btn in enumerate(buttons):
            btn.grid_configure(row=index if stacked else 0, column=1 if stacked else index + 1,
                               sticky="e", pady=2 if stacked else 0)
        if self.approval_issue.winfo_manager():
            self.approval_issue.grid_configure(row=len(buttons) if stacked else 1)
