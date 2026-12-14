"""对话记录区域，负责消息排版、进度控件与选择复制。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable

from autocoding_agent.interfaces.chat_transcript import ChatTranscript
from autocoding_agent.interfaces.desktop.widgets import GlassPanel
from autocoding_agent.interfaces.desktop_theme import COLORS, Tooltip
from autocoding_agent.interfaces.workspace_controls import SlimScrollbar


class TranscriptPanel:
    def __init__(
        self, panes: tk.PanedWindow, *, activity: tk.StringVar, detail: tk.StringVar,
        workflow_detail: tk.StringVar, open_analysis: Callable[[str], None],
    ) -> None:
        self.transcript_panel = GlassPanel(
            panes,
            fill=COLORS["glass"],
            radius=0,
            padding=6,
        )
        panes.add(self.transcript_panel, minsize=280, stretch="always")
        self.transcript_panel.configure(bg=COLORS["surface"])
        transcript_frame = self.transcript_panel.content
        transcript_frame.grid_rowconfigure(1, weight=1)
        transcript_frame.grid_columnconfigure(0, weight=1)
        chat_toolbar = tk.Frame(transcript_frame, bg=COLORS["surface"])
        chat_toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", padx=12, pady=(4, 8))
        self.token_var = tk.StringVar(self.transcript_panel, value="")
        tk.Label(
            chat_toolbar, text="对话记录", bg=COLORS["surface"], fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        tk.Label(
            chat_toolbar, textvariable=self.token_var, bg=COLORS["surface"],
            fg=COLORS["subtle"], font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(10, 0))
        for label, action in (
            ("收起长文", lambda: self.renderer.collapse_all()),
            ("展开全部", lambda: self.renderer.expand_all()),
            ("最新回应", lambda: self.transcript.yview("latest_reply")),
        ):
            toolbar_button = tk.Button(
                chat_toolbar, text=label, command=action, relief="flat", borderwidth=0,
                bg=COLORS["surface"], fg=COLORS["muted"], cursor="hand2",
                font=("Microsoft YaHei UI", 9), padx=8, pady=3,
            )
            toolbar_button.pack(side="right")
            if label == "最新回应":
                self.latest_reply_button = toolbar_button

        self.activity_frame = tk.Frame(
            transcript_frame,
            bg=COLORS["progress_accent_soft"],
            highlightthickness=1,
            highlightbackground=COLORS["progress_border"],
        )
        self.activity_frame.grid(
            row=2,
            column=0,
            columnspan=2,
            sticky="ew",
            padx=4,
            pady=(3, 8),
        )
        self.activity_frame.grid_columnconfigure(2, weight=1)
        tk.Label(
            self.activity_frame,
            text="当前状态",
            font=("Microsoft YaHei UI", 8, "bold"),
            fg=COLORS["muted"],
            bg=COLORS["progress_accent_soft"],
        ).grid(row=0, column=0, sticky="w", padx=(14, 9), pady=9)
        self.activity_dot = tk.Canvas(
            self.activity_frame,
            width=16,
            height=16,
            bg=COLORS["progress_accent_soft"],
            highlightthickness=0,
            borderwidth=0,
        )
        self.activity_dot.grid(row=0, column=1, padx=(0, 7))
        self.activity_dot_oval = self.activity_dot.create_oval(
            4,
            4,
            12,
            12,
            fill=COLORS["progress_accent"],
            outline="",
        )
        activity_copy = tk.Frame(
            self.activity_frame,
            bg=COLORS["progress_accent_soft"],
        )
        activity_copy.grid(row=0, column=2, sticky="ew", padx=(0, 14), pady=6)
        self.activity_label = tk.Label(
            activity_copy,
            textvariable=activity,
            font=("Microsoft YaHei UI", 9, "bold"),
            fg=COLORS["text"],
            bg=COLORS["progress_accent_soft"],
            anchor="w",
        )
        self.activity_label.pack(side="left", anchor="w")
        self.activity_detail_label = tk.Label(
            activity_copy,
            textvariable=detail,
            font=("Microsoft YaHei UI", 8),
            fg=COLORS["muted"],
            bg=COLORS["progress_accent_soft"],
            anchor="w",
        )
        self.activity_detail_label.pack(side="left", anchor="w", padx=(10, 0))
        self.activity_spinner = self.activity_dot.create_arc(
            2,
            2,
            14,
            14,
            start=0,
            extent=260,
            style="arc",
            outline=COLORS["progress_accent"],
            width=2,
            state="hidden",
        )
        self.workflow_detail_label = tk.Label(
            self.activity_frame,
            textvariable=workflow_detail,
            font=("Microsoft YaHei UI", 8),
            fg=COLORS["muted"],
            bg=COLORS["progress_accent_soft"],
            anchor="nw",
            justify="left",
            wraplength=560,
            height=2,
        )
        self.workflow_detail_label.grid(
            row=1,
            column=0,
            columnspan=3,
            sticky="ew",
            padx=14,
            pady=(0, 8),
        )
        Tooltip(self.workflow_detail_label, workflow_detail)
        self.activity_frame.bind(
            "<Configure>",
            lambda event: self.workflow_detail_label.configure(
                wraplength=max(220, event.width - 28)
            ),
        )
        self.transcript = tk.Text(
            transcript_frame,
            height=1,
            bg=COLORS["glass"],
            fg=COLORS["text"],
            insertbackground=COLORS["text"],
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            wrap="word",
            padx=16,
            pady=14,
            spacing1=2,
            spacing3=6,
            font=("Microsoft YaHei UI", 10),
            cursor="xterm",
            takefocus=True,
            exportselection=False,
            selectbackground=COLORS["progress_accent"],
            selectforeground="#FFFFFF",
        )
        self.transcript.grid(row=1, column=0, sticky="nsew")
        transcript_scroll = SlimScrollbar(
            transcript_frame, command=self.transcript.yview
        )
        transcript_scroll.grid(row=1, column=1, sticky="ns")
        self.transcript.configure(yscrollcommand=transcript_scroll.set)
        self.transcript.tag_configure(
            "user_name",
            foreground="#475467",
            font=("Microsoft YaHei UI", 9, "bold"),
            lmargin1=16,
            lmargin2=16,
            rmargin=72,
            spacing1=14,
        )
        self.transcript.tag_configure(
            "assistant_name",
            foreground=COLORS["accent"],
            font=("Microsoft YaHei UI", 9, "bold"),
            lmargin1=16,
            lmargin2=16,
            rmargin=56,
            spacing1=14,
        )
        self.transcript.tag_configure(
            "system_name",
            foreground=COLORS["warning"],
            font=("Microsoft YaHei UI", 9, "bold"),
            lmargin1=16,
            lmargin2=16,
            rmargin=56,
            spacing1=14,
        )
        self.transcript.tag_configure(
            "message", foreground=COLORS["text"], font=("Microsoft YaHei UI", 10)
        )
        self.transcript.tag_configure(
            "user_message",
            foreground=COLORS["text"],
            background=COLORS["accent_soft"],
            font=("Microsoft YaHei UI", 10),
            lmargin1=16,
            lmargin2=16,
            rmargin=72,
            spacing1=7,
            spacing3=9,
        )
        self.transcript.tag_configure(
            "assistant_message",
            foreground=COLORS["text"],
            background=COLORS["surface"],
            font=("Microsoft YaHei UI", 10),
            lmargin1=16,
            lmargin2=16,
            rmargin=56,
            spacing1=7,
            spacing3=9,
        )
        self.transcript.tag_configure(
            "system_message",
            foreground=COLORS["text"],
            background=COLORS["warning_soft"],
            font=("Microsoft YaHei UI", 10),
            lmargin1=16,
            lmargin2=16,
            rmargin=56,
            spacing1=7,
            spacing3=9,
        )
        self.transcript.tag_configure(
            "muted", foreground=COLORS["muted"], font=("Microsoft YaHei UI", 9)
        )
        self.transcript.tag_configure(
            "metadata",
            foreground=COLORS["text"],
            background=COLORS["surface_subtle"],
            lmargin1=16,
            lmargin2=16,
            rmargin=56,
            spacing1=9,
            spacing3=9,
        )
        # Role tags paint card backgrounds. Keep Tk's special selection tag above them so
        # selected message bodies are as visible as selected sender headings.
        self.transcript.tag_raise("sel")
        self.transcript.configure(state="disabled")
        self.transcript.bind("<Button-1>", self._focus_transcript, add="+")
        self.transcript.bind("<Control-c>", self._copy_selected_transcript)
        self.transcript.bind("<Control-C>", self._copy_selected_transcript)
        self.transcript.bind("<Control-a>", self._select_all_transcript)
        self.transcript.bind("<Control-A>", self._select_all_transcript)
        self.transcript.bind("<Button-3>", self._show_transcript_menu)
        self.transcript_menu = tk.Menu(self.transcript, tearoff=False)
        self.transcript_menu.add_command(
            label="复制所选文本", command=self._copy_selected_transcript
        )
        self.transcript_menu.add_command(label="全选对话", command=self._select_all_transcript)


        self.renderer = ChatTranscript(self.transcript, open_analysis=open_analysis)

    def _focus_transcript(self, _event: tk.Event[tk.Text]) -> None:
        self.transcript.focus_set()

    def _copy_selected_transcript(self, _event: tk.Event[tk.Text] | None = None) -> str:
        try:
            selected = self.transcript.get("sel.first", "sel.last")
        except tk.TclError:
            return "break"
        self.transcript.clipboard_clear()
        self.transcript.clipboard_append(selected)
        return "break"

    def _select_all_transcript(self, _event: tk.Event[tk.Text] | None = None) -> str:
        self.transcript.tag_add("sel", "1.0", "end-1c")
        self.transcript.mark_set("insert", "1.0")
        self.transcript.see("1.0")
        return "break"

    def _show_transcript_menu(self, event: tk.Event[tk.Text]) -> str:
        has_selection = bool(self.transcript.tag_ranges("sel"))
        self.transcript_menu.entryconfigure(
            "复制所选文本", state="normal" if has_selection else "disabled"
        )
        try:
            self.transcript_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.transcript_menu.grab_release()
        return "break"
