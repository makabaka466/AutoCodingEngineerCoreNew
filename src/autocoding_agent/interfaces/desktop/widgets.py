"""会话窗口与侧栏共用的 Tk 控件。"""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from collections.abc import Callable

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
