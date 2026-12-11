"""会话窗口与侧栏共用的 Tk 控件。"""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from collections.abc import Callable
from dataclasses import dataclass, field

from autocoding_agent.interfaces.desktop_theme import COLORS
from autocoding_agent.interfaces.workspace_controls import rounded_points


class GlassPanel(tk.Canvas):
    """Rounded, layered surface that approximates frosted glass in native Tk."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        fill: str = COLORS["glass"],
        radius: int = 22,
        padding: int = 14,
        width: int = 0,
        height: int = 0,
        autosize_height: bool = False,
    ) -> None:
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=parent.cget("bg"),
            highlightthickness=0,
            borderwidth=0,
        )
        self._fill = fill
        self._radius = radius
        self._padding = padding
        self._autosize_height = autosize_height
        self.content = tk.Frame(self, bg=fill)
        self._content_window = self.create_window(
            padding,
            padding,
            anchor="nw",
            window=self.content,
        )
        self.bind("<Configure>", self._redraw)
        if autosize_height:
            self.content.bind("<Configure>", self._sync_height)
            self.after_idle(self._apply_requested_height)
        self._redraw()

    def _sync_height(self, _event: tk.Event[tk.Misc]) -> None:
        self.after_idle(self._apply_requested_height)

    def _apply_requested_height(self) -> None:
        requested = self.content.winfo_reqheight() + self._padding * 2 + 5
        if requested > 1 and int(float(self.cget("height"))) != requested:
            super().configure(height=requested)

    def _redraw(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        width = max(self.winfo_width(), self.winfo_reqwidth(), 40)
        height = max(self.winfo_height(), self.winfo_reqheight(), 40)
        self.delete("glass_surface")
        # 主正文使用平面背景，输入区等圆角容器保留极轻边界。
        if self._radius == 0:
            self.itemconfigure(self._content_window, width=max(1, width-self._padding*2),
                               height=max(1, height-self._padding*2))
            return
        self.create_polygon(
            rounded_points(5, 7, width - 2, height - 2, self._radius),
            smooth=True,
            splinesteps=24,
            fill=COLORS["shadow_soft"],
            outline="",
            tags="glass_surface",
        )
        self.create_polygon(
            rounded_points(2, 2, width - 5, height - 5, self._radius),
            smooth=True,
            splinesteps=24,
            fill=self._fill,
            outline=COLORS["border"],
            width=1,
            tags="glass_surface",
        )
        self.tag_lower("glass_surface")
        inner_width = max(1, width - self._padding * 2 - 5)
        inner_height = max(1, height - self._padding * 2 - 5)
        self.coords(self._content_window, self._padding, self._padding)
        window_options: dict[str, object] = {"width": inner_width}
        if not self._autosize_height:
            window_options["height"] = inner_height
        self.itemconfigure(self._content_window, **window_options)


def _fit_sidebar_title(title: str, font: tkfont.Font, width: int) -> str:
    """从短前缀探测，超长需求只测量接近可视宽度的文本。"""
    high = min(32, len(title))
    while high < len(title) and font.measure(title[:high] + "…") <= width:
        high = min(2 * high, len(title))
    if high == len(title) and font.measure(title) <= width:
        return title
    low = 0
    while low < high:
        mid = (low + high + 1) // 2
        if font.measure(title[:mid] + "…") <= width:
            low = mid
        else:
            high = mid - 1
    return title[:low] + "…"


class RoundedButton(tk.Canvas):
    """Keyboard-accessible rounded button that keeps the small Tk dependency surface."""

    _OPTION_ALIASES = {
        "bg": "background",
        "fg": "foreground",
        "active_background": "activebackground",
        "activeforeground": "foreground",
    }

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command: Callable[[], None],
        *,
        background: str,
        active_background: str,
        foreground: str,
        anchor: str = "center",
        width: int = 0,
        outline: str | None = None,
        dropdown: bool = False,
    ) -> None:
        self._outline = outline
        self._dropdown = dropdown
        self._minimum_width = width or 60
        self._label_font = tkfont.Font(root=parent, font=("Microsoft YaHei UI", 9, "bold"))
        requested_width = self._text_width(text)
        super().__init__(
            parent,
            width=requested_width,
            height=max(36, self._label_font.metrics("linespace") + 10),
            bg=parent.cget("bg"),
            highlightthickness=0,
            borderwidth=0,
            cursor="hand2",
            takefocus=1,
        )
        # Do not shadow tkinter.Misc._options(), which Canvas drawing relies on.
        self._button_options: dict[str, object] = {
            "text": text,
            "command": command,
            "background": background,
            "activebackground": active_background,
            "foreground": foreground,
            "disabledforeground": COLORS["subtle"],
            "state": "normal",
            "anchor": anchor,
        }
        self._hovered = False
        self._focused = False
        self.bind("<Configure>", lambda _event: self._redraw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._invoke)
        self.bind("<Return>", self._invoke)
        self.bind("<space>", self._invoke)
        self.bind("<FocusIn>", self._on_focus)
        self.bind("<FocusOut>", self._on_focus)
        self._redraw()

    def _text_width(self, text: str) -> int:
        # 下拉项目名在侧栏内省略；操作按钮按实际字体预留两侧空间。
        if self._dropdown:
            return self._minimum_width
        return max(self._minimum_width, self._label_font.measure(text) + 32)

    def configure(  # type: ignore[override]
        self,
        cnf: dict[str, object] | None = None,
        **kwargs: object,
    ) -> object:
        if cnf:
            kwargs = {**cnf, **kwargs}
        if not kwargs:
            return super().configure()
        canvas_options: dict[str, object] = {}
        for key, value in kwargs.items():
            normalized = self._OPTION_ALIASES.get(key, key)
            if normalized in self._button_options:
                if normalized == "text" and value != self._button_options["text"]:
                    canvas_options["width"] = self._text_width(str(value))
                self._button_options[normalized] = value
            else:
                canvas_options[key] = value
        if canvas_options:
            super().configure(**canvas_options)
        self.configure_cursor()
        self._redraw()
        return None

    config = configure

    def cget(self, key: str) -> object:  # type: ignore[override]
        normalized = self._OPTION_ALIASES.get(key, key)
        if normalized in self._button_options:
            return self._button_options[normalized]
        return super().cget(key)

    def invoke(self) -> None:
        if self._button_options["state"] != "disabled":
            command = self._button_options["command"]
            if callable(command):
                command()

    def configure_cursor(self) -> None:
        self.configure_base(
            cursor="hand2" if self._button_options["state"] != "disabled" else "arrow"
        )

    def configure_base(self, **kwargs: object) -> None:
        super().configure(**kwargs)

    def _on_enter(self, _event: tk.Event[tk.Misc]) -> None:
        self._hovered = True
        self._redraw()

    def _on_leave(self, _event: tk.Event[tk.Misc]) -> None:
        self._hovered = False
        self._redraw()

    def _on_focus(self, event: tk.Event[tk.Misc]) -> None:
        self._focused = event.type == tk.EventType.FocusIn
        self._redraw()

    def _invoke(self, _event: tk.Event[tk.Misc]) -> None:
        self.invoke()

    def _redraw(self) -> None:
        if not hasattr(self, "_button_options"):
            return
        self.delete("all")
        state = str(self._button_options["state"])
        fill = str(self._button_options["background"])
        foreground = str(self._button_options["foreground"])
        if state == "disabled":
            fill = COLORS["panel"]
            foreground = str(self._button_options["disabledforeground"])
        elif self._hovered:
            fill = str(self._button_options["activebackground"])
        outline = (
            COLORS["border_strong"] if self._focused else (self._outline or fill)
        )
        canvas_width = self.winfo_width() if self.winfo_width() > 1 else self.winfo_reqwidth()
        canvas_height = self.winfo_height() if self.winfo_height() > 1 else self.winfo_reqheight()
        self._rounded_rectangle(
            2,
            2,
            canvas_width - 2,
            canvas_height - 2,
            radius=10,
            fill=fill,
            outline=outline,
            width=2 if self._focused else 1,
        )
        left_aligned = self._button_options["anchor"] == "w"
        label = str(self._button_options["text"])
        if self._dropdown:
            x, y = canvas_width - 19, canvas_height / 2
            self.create_line(x - 4, y - 2, x, y + 2, x + 4, y - 2, fill=foreground, width=1.5)
            label = _fit_sidebar_title(label, self._label_font, canvas_width - 46)
        self.create_text(
            16 if left_aligned else canvas_width / 2,
            canvas_height / 2,
            text=label,
            fill=foreground,
            font=self._label_font,
            anchor="w" if left_aligned else "center",
        )

    def _rounded_rectangle(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        radius: float,
        **kwargs: object,
    ) -> None:
        self.create_polygon(
            rounded_points(x1, y1, x2, y2, radius),
            smooth=True,
            splinesteps=24,
            **kwargs,
        )


def action_button(
    parent: tk.Misc,
    text: str,
    command: Callable[[], None],
    *,
    background: str,
    active_background: str,
    anchor: str = "center",
    width: int = 0,
) -> RoundedButton:
    primary = background == COLORS["accent"]
    foreground = "#FFFFFF" if primary else COLORS["text"]
    return RoundedButton(
        parent,
        text=text,
        command=command,
        foreground=foreground,
        background=background,
        active_background=active_background,
        anchor=anchor,
        width=width,
    )


class ProjectSummaryChip(tk.Canvas):
    """输入卡内的项目范围摘要；悬停展开浮层，点击或键盘固定。"""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        on_activate: Callable[[bool], None] | None = None,
        on_enter: Callable[[], None] | None = None,
        on_leave: Callable[[], None] | None = None,
    ) -> None:
        """on_activate 收到 True 表示键盘触发，鼠标点击不固定浮层。"""
        self._text = "项目 · 未选择"
        self._state = "normal"
        self._hovered = False
        self._focused = False
        self._on_activate = on_activate
        self._on_enter = on_enter
        self._on_leave = on_leave
        self._font = tkfont.Font(root=parent, font=("Microsoft YaHei UI", 9))
        super().__init__(
            parent,
            width=120,
            height=32,
            bg=parent.cget("bg"),
            highlightthickness=0,
            borderwidth=0,
            takefocus=1,
            cursor="hand2",
        )
        self.bind("<Configure>", lambda _event: self._redraw())
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)
        self.bind("<Button-1>", self._click)
        self.bind("<Return>", self._keyboard_activate)
        self.bind("<space>", self._keyboard_activate)
        self._redraw()

    def set_summary(self, text: str) -> None:
        if text == self._text:
            return
        self._text = text
        width = max(104, min(320, self._font.measure(text) + 44))
        self.configure(width=width)
        self._redraw()

    def set_state(self, state: str) -> None:
        if state not in {"normal", "locked", "disabled"}:
            state = "normal"
        if state == self._state:
            return
        self._state = state
        self.configure(cursor="arrow" if state == "disabled" else "hand2")
        self._redraw()

    @property
    def state(self) -> str:
        return self._state

    def _redraw(self) -> None:
        width = self.winfo_width() if self.winfo_width() > 1 else int(float(self.cget("width")))
        height = self.winfo_height() if self.winfo_height() > 1 else 32
        if width < 5 or height < 5:
            return
        self.delete("all")
        if self._state == "disabled":
            fill = COLORS["panel"]
        elif self._hovered or self._focused:
            fill = COLORS["panel_hover"]
        else:
            fill = COLORS["surface_subtle"]
        outline = COLORS["border_strong"] if self._focused else COLORS["border"]
        self.create_polygon(
            rounded_points(1, 1, width - 2, height - 2, 10),
            smooth=True,
            splinesteps=24,
            fill=fill,
            outline=outline,
            width=2 if self._focused else 1,
        )
        foreground = COLORS["text"] if self._state == "normal" else COLORS["muted"]
        label = _fit_sidebar_title(self._text, self._font, max(40, width - 40))
        self.create_text(12, height / 2, text=label, anchor="w", font=self._font,
                         fill=foreground)
        x, y = width - 15, height / 2
        self.create_line(x - 4, y - 2, x, y + 2, x + 4, y - 2,
                         fill=COLORS["muted"], width=1.5)

    def _enter(self, _event: tk.Event[tk.Canvas]) -> None:
        self._hovered = True
        self._redraw()
        if self._on_enter is not None:
            self._on_enter()

    def _leave(self, _event: tk.Event[tk.Canvas]) -> None:
        self._hovered = False
        self._redraw()
        if self._on_leave is not None:
            self._on_leave()

    def _focus_in(self, _event: tk.Event[tk.Canvas]) -> None:
        self._focused = True
        self._redraw()

    def _focus_out(self, _event: tk.Event[tk.Canvas]) -> None:
        self._focused = False
        self._redraw()

    def _click(self, _event: tk.Event[tk.Canvas]) -> None:
        self.focus_set()
        if self._state == "disabled" or self._on_activate is None:
            return
        self._on_activate(False)

    def _keyboard_activate(self, _event: tk.Event[tk.Canvas]) -> None:
        if self._state == "disabled" or self._on_activate is None:
            return
        self._on_activate(True)


@dataclass
class ProjectPickerRow:
    key: str
    label: str
    detail: str = ""
    checked: bool = False
    mode: str = "check"
    enabled: bool = True


@dataclass
class ProjectPickerState:
    title: str = "项目范围"
    rows: list[ProjectPickerRow] = field(default_factory=list)
    footer: str = ""
    read_only: bool = False


class ProjectPicker:
    """圆角项目浮层：悬停展开只读预览，点击或键盘固定后勾选。"""

    WIDTH = 344
    ROW_HEIGHT = 34
    TITLE_HEIGHT = 28
    FOOTER_HEIGHT = 26
    PADDING = 10

    def __init__(
        self,
        owner: tk.Misc,
        *,
        provide: Callable[[], ProjectPickerState],
        on_toggle: Callable[[str], None],
    ) -> None:
        self.owner = owner.winfo_toplevel()
        self.provide = provide
        self.on_toggle = on_toggle
        self.window: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None
        self.anchor: tk.Misc | None = None
        self._pinned = False
        self._grabbed = False
        self._close_job: str | None = None
        self._hover_job: str | None = None
        self._hover = -1
        self._focus = 0
        self._first = 0
        self._state = ProjectPickerState()
        self._visible = 0
        self._width = self.WIDTH
        self._height = 0
        self._label_font: tkfont.Font | None = None
        self._title_font: tkfont.Font | None = None
        self._detail_font: tkfont.Font | None = None
        self._footer_font: tkfont.Font | None = None

    @property
    def visible(self) -> bool:
        return self.window is not None and self.window.winfo_exists()

    @property
    def pinned(self) -> bool:
        return self._pinned

    def show(self, anchor: tk.Misc, *, pinned: bool = False) -> None:
        self.cancel_close()
        if self.visible:
            self.anchor = anchor
            self._pinned = self._pinned or pinned
            if self._pinned:
                self._stop_hover_watch()
                self._grab()
            else:
                self._start_hover_watch()
            self.refresh()
            self.window.lift()
            return
        self.anchor = anchor
        self._pinned = pinned
        window = tk.Toplevel(self.owner)
        window.withdraw()
        window.overrideredirect(True)
        window.transient(self.owner)
        key_color = "#ff00fe"
        if window.tk.call("tk", "windowingsystem") == "win32":
            window.attributes("-transparentcolor", key_color)
        else:
            key_color = COLORS["window"]
        canvas = tk.Canvas(window, bg=key_color, bd=0, highlightthickness=0, takefocus=1)
        canvas.pack(fill="both", expand=True)
        self.window, self.canvas = window, canvas
        self._label_font = tkfont.Font(window, family="Microsoft YaHei UI", size=9)
        self._title_font = tkfont.Font(window, family="Microsoft YaHei UI", size=9,
                                       weight="bold")
        self._detail_font = tkfont.Font(window, family="Microsoft YaHei UI", size=8)
        self._footer_font = tkfont.Font(window, family="Microsoft YaHei UI", size=8)
        canvas.bind("<Motion>", self._motion)
        canvas.bind("<ButtonRelease-1>", self._click)
        canvas.bind("<Enter>", lambda _event: self.cancel_close())
        canvas.bind("<Leave>", lambda _event: self.schedule_close())
        window.bind("<Configure>", lambda _event: self._paint())
        window.bind("<Escape>", lambda _event: self.hide())
        window.bind("<MouseWheel>", self._wheel)
        for sequence in ("<Up>", "<Down>", "<Home>", "<End>", "<Return>", "<space>"):
            window.bind(sequence, self._key)
        self._focus = 0
        self._first = 0
        self.refresh()
        window.deiconify()
        window.lift()
        if self._pinned:
            self._grab()
        else:
            self._start_hover_watch()

    def refresh(self) -> None:
        if not self.visible:
            return
        state = self.provide()
        self._state = state
        rows = len(state.rows)
        footer = self.FOOTER_HEIGHT if state.footer else 0
        anchor = self.anchor
        if anchor is None or not anchor.winfo_exists():
            self.hide()
            return
        anchor_x = anchor.winfo_rootx()
        anchor_y = anchor.winfo_rooty()
        screen_width = anchor.winfo_screenwidth()
        screen_height = anchor.winfo_screenheight()
        full = self.PADDING * 2 + self.TITLE_HEIGHT + rows * self.ROW_HEIGHT + footer
        above = max(0, anchor_y - 8)
        visible = rows
        if full > above:
            visible = max(0, (above - self.PADDING * 2 - self.TITLE_HEIGHT - footer)
                          // self.ROW_HEIGHT)
            visible = min(rows, max(3 if rows else 0, visible))
        height = self.PADDING * 2 + self.TITLE_HEIGHT + visible * self.ROW_HEIGHT + footer
        if not rows:
            height += self.ROW_HEIGHT
        width = self.WIDTH
        x = max(8, min(anchor_x, screen_width - width - 8))
        up = anchor_y - height - 6 >= 8
        y = anchor_y - height - 6 if up else anchor_y + anchor.winfo_height() + 6
        y = max(8, min(y, screen_height - height - 8))
        self._width, self._height = width, height
        self._visible = visible
        self._first = max(0, min(self._first, max(0, rows - visible)))
        self._focus = max(0, min(self._focus, max(0, rows - 1)))
        self.window.geometry(f"{width}x{height}+{x}+{y}")
        self.window.update_idletasks()
        self._paint()

    def schedule_close(self, delay: int = 280) -> None:
        if self._pinned:
            return
        self.cancel_close()
        self._close_job = self.owner.after(delay, self._close)

    def cancel_close(self) -> None:
        if self._close_job is not None:
            try:
                self.owner.after_cancel(self._close_job)
            except (tk.TclError, ValueError):
                pass
            self._close_job = None

    def _start_hover_watch(self) -> None:
        self._stop_hover_watch()
        self._hover_job = self.owner.after(200, self._watch_hover)

    def _stop_hover_watch(self) -> None:
        if self._hover_job is not None:
            try:
                self.owner.after_cancel(self._hover_job)
            except (tk.TclError, ValueError):
                pass
            self._hover_job = None

    def _watch_hover(self) -> None:
        """兜底关闭：透明窗口偶尔丢失 Leave 事件时，按指针位置判定。"""
        self._hover_job = None
        if not self.visible or self._pinned:
            return
        pointer = self.window.winfo_pointerxy()
        if self._inside(self.anchor, pointer) or self._inside(self.window, pointer):
            self._hover_job = self.owner.after(200, self._watch_hover)
            return
        self.schedule_close(80)

    @staticmethod
    def _inside(widget: tk.Misc | None, pointer: tuple[int, int]) -> bool:
        if widget is None or not widget.winfo_exists():
            return False
        x, y = pointer
        left, top = widget.winfo_rootx(), widget.winfo_rooty()
        return (left <= x < left + widget.winfo_width()
                and top <= y < top + widget.winfo_height())

    def hide(self) -> None:
        self.cancel_close()
        self._stop_hover_watch()
        restore_focus = self._pinned
        if self._grabbed and self.window is not None:
            try:
                self.window.grab_release()
            except tk.TclError:
                pass
            self._grabbed = False
        if self.window is not None:
            try:
                self.window.destroy()
            except tk.TclError:
                pass
        self.window = None
        self.canvas = None
        self._pinned = False
        self._hover = -1
        if restore_focus and self.anchor is not None and self.anchor.winfo_exists():
            self.anchor.focus_set()

    def _close(self) -> None:
        self._close_job = None
        self.hide()

    def _grab(self) -> None:
        if self.window is None:
            return
        try:
            self.window.grab_set()
            self._grabbed = True
        except tk.TclError:
            self._grabbed = False
        try:
            (self.canvas or self.window).focus_force()
        except tk.TclError:
            pass

    def _paint(self) -> None:
        canvas = self.canvas
        if canvas is None or not canvas.winfo_exists():
            return
        state = self._state
        width, height = self._width, self._height
        canvas.delete("all")
        canvas.create_polygon(
            rounded_points(3, 4, width - 2, height - 1, 14),
            smooth=True, splinesteps=24, fill="#EFF2F6", outline="",
        )
        canvas.create_polygon(
            rounded_points(1, 1, width - 4, height - 4, 14),
            smooth=True, splinesteps=24, fill="#FFFFFF", outline=COLORS["border"],
        )
        canvas.create_text(
            16, self.PADDING + 8, text=state.title, anchor="w",
            font=self._title_font, fill=COLORS["text"],
        )
        if state.read_only:
            canvas.create_text(
                width - 16, self.PADDING + 8, text="只读", anchor="e",
                font=self._footer_font, fill=COLORS["subtle"],
            )
        top = self.PADDING + self.TITLE_HEIGHT
        if not state.rows:
            canvas.create_text(
                width / 2, top + self.ROW_HEIGHT / 2, text="当前区域没有可用项目",
                font=self._label_font, fill=COLORS["subtle"],
            )
        for index in range(self._first, min(len(state.rows), self._first + self._visible)):
            row = state.rows[index]
            row_top = top + (index - self._first) * self.ROW_HEIGHT
            center = row_top + self.ROW_HEIGHT / 2
            highlighted = (
                index == self._hover
                if not state.read_only
                else False
            ) or (self._pinned and index == self._focus)
            if highlighted:
                canvas.create_polygon(
                    rounded_points(8, row_top + 2, width - 8, row_top + self.ROW_HEIGHT - 2, 8),
                    smooth=True, splinesteps=24, fill=COLORS["panel_hover"], outline="",
                )
            self._paint_indicator(canvas, row, center)
            label = self._fit(row.label, self._label_font, max(60, width - 160))
            canvas.create_text(
                44, center, text=label, anchor="w", font=self._label_font,
                fill=COLORS["text"] if row.enabled else COLORS["subtle"],
            )
            if row.detail:
                canvas.create_text(
                    width - 16, center,
                    text=self._fit(row.detail, self._detail_font, 92),
                    anchor="e", font=self._detail_font, fill=COLORS["subtle"],
                )
        if state.footer:
            canvas.create_text(
                16, height - self.PADDING - 8,
                text=self._fit(state.footer, self._footer_font, width - 32),
                anchor="w", font=self._footer_font, fill=COLORS["muted"],
            )

    def _paint_indicator(self, canvas: tk.Canvas, row: ProjectPickerRow,
                         center: float) -> None:
        color = COLORS["accent"] if row.checked else COLORS["subtle"]
        left = 18
        if row.mode == "check":
            canvas.create_polygon(
                rounded_points(left, center - 8, left + 16, center + 8, 4),
                smooth=True, splinesteps=12,
                fill=COLORS["accent"] if row.checked else "#FFFFFF",
                outline=color, width=2 if not row.checked else 0,
            )
            if row.checked:
                canvas.create_line(
                    left + 4, center, left + 7, center + 3, left + 12, center - 4,
                    fill="#FFFFFF", width=2, capstyle="round", joinstyle="round",
                )
        else:
            canvas.create_oval(
                left, center - 8, left + 16, center + 8,
                outline=color, width=2,
            )
            if row.checked:
                canvas.create_oval(
                    left + 5, center - 3, left + 11, center + 3,
                    fill=COLORS["accent"], outline="",
                )

    def _motion(self, event: tk.Event[tk.Canvas]) -> None:
        if self._state.read_only:
            return
        index = self._index_at(event.y)
        if index != self._hover:
            self._hover = index
            self._paint()

    def _click(self, event: tk.Event[tk.Canvas]) -> None:
        if (event.x < 0 or event.y < 0
                or event.x > self._width or event.y > self._height):
            self.hide()
            return
        if self._state.read_only:
            return
        index = self._index_at(event.y)
        if index is None:
            return
        row = self._state.rows[index]
        if not row.enabled:
            return
        self._focus = index
        self.on_toggle(row.key)
        self.refresh()

    def _key(self, event: tk.Event[tk.Toplevel]) -> str:
        rows = self._state.rows
        if not rows:
            return "break"
        if event.keysym in {"Up", "Down", "Home", "End"}:
            if event.keysym == "Up":
                self._focus = max(0, self._focus - 1)
            elif event.keysym == "Down":
                self._focus = min(len(rows) - 1, self._focus + 1)
            elif event.keysym == "Home":
                self._focus = 0
            else:
                self._focus = len(rows) - 1
            if self._focus < self._first:
                self._first = self._focus
            elif self._focus >= self._first + self._visible:
                self._first = self._focus - self._visible + 1
            self._paint()
        elif event.keysym in {"Return", "space"}:
            row = rows[self._focus]
            if row.enabled and not self._state.read_only:
                self.on_toggle(row.key)
                self.refresh()
        return "break"

    def _wheel(self, event: tk.Event[tk.Toplevel]) -> str:
        rows = len(self._state.rows)
        if rows <= self._visible:
            return "break"
        step = -1 if event.delta > 0 else 1
        first = max(0, min(rows - self._visible, self._first + step))
        if first != self._first:
            self._first = first
            self._paint()
        return "break"

    def _index_at(self, y: int) -> int | None:
        top = self.PADDING + self.TITLE_HEIGHT
        if y < top:
            return None
        index = self._first + (y - top) // self.ROW_HEIGHT
        if index >= self._first + self._visible or index >= len(self._state.rows):
            return None
        return index

    @staticmethod
    def _fit(text: str, font: tkfont.Font, width: int) -> str:
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1]
        return text + "…"
