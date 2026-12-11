"""ACE 桌面启动入口。工作台的布局与交互位于 interfaces.desktop.workspace。"""

from __future__ import annotations

import ctypes
import logging
import tkinter as tk
from tkinter import messagebox

from autocoding_agent.embedding_setup import EmbeddingSetupService
from autocoding_agent.interfaces.desktop.workspace import (
    COLORS,
    PROJECT_AUTO_KEY,
    DesktopClient,
    FlowKind,
    FlowPill,
    GlassPanel,
    RoundedButton,
    _format_query_observation,
    format_approval_details,
    incident_session_list_label,
    session_list_label,
)
from autocoding_agent.interfaces.desktop_diagnostics import monitor_mainloop
from autocoding_agent.interfaces.system_settings_ui import SystemSettingsDialog
from autocoding_agent.knowledge_rag.service import build_configured_rag_service
from autocoding_agent.model_setup import ClaudeModelSetupService, ModelSetupState
from autocoding_agent.sqlserver_service import SQLServerConnectionService
from autocoding_agent.workspace_config import WorkspaceConfigService

__all__ = [
    "COLORS", "PROJECT_AUTO_KEY", "DesktopClient", "FlowKind", "FlowPill", "GlassPanel",
    "RoundedButton", "_format_query_observation", "format_approval_details",
    "incident_session_list_label", "main", "session_list_label",
]

logger = logging.getLogger("autocoding_agent.desktop")

_INSTANCE_MUTEX_NAME = "Local\\AutoCodingEngineerDesktopClient"
_instance_mutex: int | None = None


def _enable_windows_dpi_awareness() -> None:
    if not hasattr(ctypes, "windll"):
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def _acquire_single_instance() -> bool:
    """保留一个桌面进程；同进程内可创建多个独立会话窗口。"""

    global _instance_mutex
    if not hasattr(ctypes, "windll"):
        return True
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    handle = kernel32.CreateMutexW(None, False, _INSTANCE_MUTEX_NAME)
    if not handle:
        return True
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _instance_mutex = int(handle)
    return True


def _release_single_instance() -> None:
    global _instance_mutex
    if _instance_mutex is None or not hasattr(ctypes, "windll"):
        return
    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(_instance_mutex))
    _instance_mutex = None


def main() -> None:
    """Start the native desktop client."""

    if hasattr(ctypes, "windll"):
        # 在创建任何窗口前声明 ACE 身份，使任务栏使用应用窗口图标而非 Python 分组。
        try:
            set_app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
            set_app_id.argtypes = [ctypes.c_wchar_p]
            set_app_id.restype = ctypes.c_long
            if set_app_id("AutoCodingEngineer.ACE.Desktop") != 0:
                logger.warning("Unable to set ACE taskbar application identity")
        except (AttributeError, OSError):
            logger.warning("ACE taskbar application identity unavailable")
    _enable_windows_dpi_awareness()
    if not _acquire_single_instance():
        duplicate_root = tk.Tk()
        duplicate_root.withdraw()
        messagebox.showinfo(
            "AutoCoding Engineer",
            "客户端已经在运行，请切换到已有窗口。",
            parent=duplicate_root,
        )
        duplicate_root.destroy()
        return
    root = tk.Tk()
    root.withdraw()
    setup_service = ClaudeModelSetupService()
    embedding_service = EmbeddingSetupService()
    sqlserver_service = SQLServerConnectionService()
    workspace_service = WorkspaceConfigService()
    client: DesktopClient | None = None

    def launch_client(_state: ModelSetupState | None = None) -> None:
        nonlocal client
        if not root.winfo_exists() or client is not None:
            return
        root.deiconify()
        root.state("normal")
        root.lift()
        root.focus_force()
        client = DesktopClient(
            root,
            setup_service=setup_service,
            sqlserver_service=sqlserver_service,
            workspace_service=workspace_service,
            embedding_service=embedding_service,
            rag_service=build_configured_rag_service(embedding_setup=embedding_service),
        )
        if not workspace_service.inspect().configured:
            root.after(100, lambda: client and client._open_system_settings("workspace"))

    try:
        setup_state = setup_service.inspect()
        if setup_state.ready:
            launch_client(setup_state)
        else:
            SystemSettingsDialog(
                root,
                setup_service,
                sqlserver_service,
                initial_section="model",
                embedding_service=embedding_service,
                workspace_service=workspace_service,
                required_model_setup=True,
                on_model_saved=launch_client,
            )
    except Exception as exc:
        root.withdraw()
        messagebox.showerror("客户端启动失败", str(exc), parent=root)
        root.destroy()
        _release_single_instance()
        raise
    stop_monitor = monitor_mainloop(root)
    try:
        root.mainloop()
    finally:
        stop_monitor()
        _release_single_instance()


if __name__ == "__main__":
    main()
