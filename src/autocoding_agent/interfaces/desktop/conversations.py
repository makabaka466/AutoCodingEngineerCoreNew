"""同一个桌面窗口中的会话页。每页继续独立持有草稿、滚动位置和执行队列。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from autocoding_agent.interfaces.desktop.workspace import DesktopClient


class ConversationPages:
    def __init__(self, primary: DesktopClient, pages: list[DesktopClient]) -> None:
        self.primary = primary
        self.pages = pages
        self.visible = primary

    def in_scope(self, scope) -> list[DesktopClient]:
        """只把同一区域、同一种流程中仍打开的页面展示到历史面板。"""
        return [page for page in self.pages if not page._closed and page._history_scope() == scope]

    def activate(self, page: DesktopClient) -> None:
        previous = self.visible
        if previous is not page and previous._project_picker is not None:
            previous._project_picker.hide()
        if previous is not page and previous is not self.primary and not previous._closed:
            previous.root.place_forget()
        if page is not self.primary:
            page.root.place(x=0, y=0, relwidth=1, relheight=1)
            page.root.lift()
        self.visible = page
