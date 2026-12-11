"""最小区域维护：新建、编辑、删除区域并勾选项目成员。"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox
from typing import Any

from autocoding_agent.interfaces.desktop.widgets import action_button
from autocoding_agent.interfaces.desktop_theme import COLORS
from autocoding_agent.workspace_config import AreaProjectBinding, WorkspaceConfigError


class AreaEditorDialog:
    """阶段 1 只维护名称、说明和项目成员；别名/角色/优先级留到后续阶段。"""

    def __init__(
        self,
        parent: tk.Misc,
        service: Any,
        projects: list[Any],
        *,
        on_saved: Callable[[], None] | None = None,
        sources_by_project: dict[str, set[str]] | None = None,
        affected_tasks: Callable[[str, set[str]], int] | None = None,
    ) -> None:
        self.service = service
        self.projects = projects
        self.on_saved = on_saved
        self.sources_by_project = sources_by_project or {}
        self.affected_tasks = affected_tasks
        self._editing_id: str | None = None
        self._metadata_project: str | None = None
        self._binding_metadata: dict[str, dict[str, Any]] = {}
        self.window = tk.Toplevel(parent)
        self.window.title("区域维护")
        self.window.configure(bg=COLORS["window"])
        self.window.geometry("680x460")
        self.window.transient(parent.winfo_toplevel())
        self.window.grab_set()
        self._build()
        self._reload()

    def _build(self) -> None:
        frame = tk.Frame(self.window, bg=COLORS["window"], padx=18, pady=16)
        frame.pack(fill="both", expand=True)
        frame.grid_columnconfigure(1, weight=1)
        frame.grid_rowconfigure(0, weight=1)

        self.area_list = tk.Listbox(
            frame, width=22, exportselection=False, activestyle="none",
            bg="#FFFFFF", fg=COLORS["text"], selectbackground=COLORS["panel_hover"],
            selectforeground=COLORS["text"], borderwidth=0, highlightthickness=1,
            highlightbackground=COLORS["border"], font=("Microsoft YaHei UI", 10),
        )
        self.area_list.grid(row=0, column=0, sticky="nsew")
        self.area_list.bind("<<ListboxSelect>>", self._load_selected)

        form = tk.Frame(frame, bg=COLORS["window"])
        form.grid(row=0, column=1, sticky="nsew", padx=(16, 0))
        form.grid_columnconfigure(0, weight=1)
        form.grid_rowconfigure(3, weight=1)

        tk.Label(form, text="区域名称", bg=COLORS["window"], fg=COLORS["muted"],
                 font=("Microsoft YaHei UI", 9)).grid(row=0, sticky="w")
        self.name_var = tk.StringVar()
        tk.Entry(form, textvariable=self.name_var, font=("Microsoft YaHei UI", 10),
                 relief="flat", bg="#FFFFFF", highlightthickness=1,
                 highlightbackground=COLORS["border"]).grid(
            row=1, sticky="ew", pady=(4, 10))

        tk.Label(form, text="说明（可选）", bg=COLORS["window"], fg=COLORS["muted"],
                 font=("Microsoft YaHei UI", 9)).grid(row=2, sticky="w")
        self.description_var = tk.StringVar()
        tk.Entry(form, textvariable=self.description_var, font=("Microsoft YaHei UI", 10),
                 relief="flat", bg="#FFFFFF", highlightthickness=1,
                 highlightbackground=COLORS["border"]).grid(
            row=3, sticky="new", pady=(4, 10))

        tk.Label(form, text="项目成员（可多选）", bg=COLORS["window"], fg=COLORS["muted"],
                 font=("Microsoft YaHei UI", 9)).grid(row=4, sticky="w")
        self.project_list = tk.Listbox(
            form, selectmode="extended", exportselection=False, activestyle="none",
            bg="#FFFFFF", fg=COLORS["text"], selectbackground=COLORS["panel_hover"],
            selectforeground=COLORS["text"], borderwidth=0, highlightthickness=1,
            highlightbackground=COLORS["border"], font=("Microsoft YaHei UI", 10),
        )
        self.project_list.grid(row=5, sticky="nsew", pady=(4, 10))
        self.project_list.bind("<<ListboxSelect>>", self._on_project_selection)
        form.grid_rowconfigure(5, weight=1)

        meta = tk.Frame(form, bg=COLORS["window"])
        meta.grid(row=6, sticky="ew", pady=(0, 10))
        meta.grid_columnconfigure(1, weight=1)
        meta.grid_columnconfigure(3, weight=1)
        self.alias_var = tk.StringVar()
        self.role_var = tk.StringVar()
        self.priority_var = tk.StringVar(value="0")
        self.business_source_var = tk.StringVar()
        self.menu_source_var = tk.StringVar()
        fields = [
            ("别名", self.alias_var, 0, 0),
            ("角色", self.role_var, 0, 2),
            ("优先级", self.priority_var, 1, 0),
            ("默认业务源", self.business_source_var, 1, 2),
            ("默认菜单源", self.menu_source_var, 2, 0),
        ]
        for label, variable, row, column in fields:
            tk.Label(
                meta, text=label, bg=COLORS["window"], fg=COLORS["muted"],
                font=("Microsoft YaHei UI", 9),
            ).grid(row=row, column=column, sticky="w", pady=2)
            tk.Entry(
                meta, textvariable=variable, font=("Microsoft YaHei UI", 9),
                relief="flat", bg="#FFFFFF", highlightthickness=1,
                highlightbackground=COLORS["border"],
            ).grid(row=row, column=column + 1, sticky="ew", padx=(4, 10))

        actions = tk.Frame(form, bg=COLORS["window"])
        actions.grid(row=7, sticky="ew")
        action_button(
            actions, "新建", self._new_area,
            background="#FFFFFF", active_background="#F5F6F8",
        ).grid(row=0, column=0, padx=(0, 8))
        action_button(
            actions, "保存", self._save,
            background=COLORS["accent"], active_background=COLORS["accent_hover"],
        ).grid(row=0, column=1, padx=(0, 8))
        action_button(
            actions, "删除", self._delete,
            background="#FFFFFF", active_background="#F5F6F8",
        ).grid(row=0, column=2, padx=(0, 8))
        action_button(
            actions, "关闭", self.window.destroy,
            background="#FFFFFF", active_background="#F5F6F8",
        ).grid(row=0, column=3)

        for project in self.projects:
            self.project_list.insert("end", project.name)

    def _reload(self) -> None:
        self.areas = self.service.list_areas()
        self.area_list.delete(0, "end")
        for area in self.areas:
            self.area_list.insert("end", area.name)
        if self._editing_id:
            index = next(
                (i for i, area in enumerate(self.areas) if area.id == self._editing_id), None,
            )
            if index is not None:
                self.area_list.selection_set(index)
                self.area_list.see(index)
                self._load_selected(None)

    def _load_selected(self, _event: tk.Event | None) -> None:
        selection = self.area_list.curselection()
        if not selection:
            return
        area = self.areas[selection[0]]
        self._editing_id = area.id
        self._metadata_project = None
        self.name_var.set(area.name)
        self.description_var.set(area.description)
        self._binding_metadata = {
            binding.project_id: {
                "alias": binding.alias,
                "role": binding.role,
                "priority": binding.priority,
                "default_business_source": binding.default_business_source,
                "default_menu_source": binding.default_menu_source,
            }
            for binding in area.bindings
        }
        self.project_list.selection_clear(0, "end")
        members = set(area.project_ids)
        for index, project in enumerate(self.projects):
            if project.id in members:
                self.project_list.selection_set(index)
        self._on_project_selection(None)

    def _on_project_selection(self, _event: tk.Event | None) -> None:
        self._capture_binding_fields()
        selection = self.project_list.curselection()
        if len(selection) != 1:
            self._metadata_project = None
            self._clear_binding_fields()
            return
        project_id = self.projects[selection[0]].id
        self._metadata_project = project_id
        data = self._binding_metadata.get(project_id, {})
        self.alias_var.set(data.get("alias") or "")
        self.role_var.set(data.get("role") or "")
        self.priority_var.set(str(data.get("priority") or 0))
        self.business_source_var.set(data.get("default_business_source") or "")
        self.menu_source_var.set(data.get("default_menu_source") or "")

    def _capture_binding_fields(self) -> None:
        if not self._metadata_project:
            return
        try:
            priority = int(self.priority_var.get().strip() or 0)
        except ValueError:
            priority = 0
        self._binding_metadata[self._metadata_project] = {
            "alias": self.alias_var.get().strip() or None,
            "role": self.role_var.get().strip() or None,
            "priority": priority,
            "default_business_source": self.business_source_var.get().strip() or None,
            "default_menu_source": self.menu_source_var.get().strip() or None,
        }

    def _clear_binding_fields(self) -> None:
        self.alias_var.set("")
        self.role_var.set("")
        self.priority_var.set("0")
        self.business_source_var.set("")
        self.menu_source_var.set("")

    def _new_area(self) -> None:
        self._editing_id = None
        self._metadata_project = None
        self._binding_metadata = {}
        self.area_list.selection_clear(0, "end")
        self.name_var.set("")
        self.description_var.set("")
        self.project_list.selection_clear(0, "end")
        self._clear_binding_fields()

    def _save(self) -> None:
        selected = [
            self.projects[index].id
            for index in self.project_list.curselection()
        ]
        current = next(
            (area for area in self.areas if area.id == self._editing_id), None,
        )
        if current is not None and set(current.project_ids) - set(selected):
            removed = set(current.project_ids) - set(selected)
            affected = (
                self.affected_tasks(current.id, removed)
                if self.affected_tasks is not None else 0
            )
            detail = f"，其中 {affected} 个历史/运行任务引用这些项目" if affected else ""
            if not messagebox.askyesno(
                "区域维护",
                f"将解绑 {len(removed)} 个项目{detail}；解绑不会删除项目或历史任务。继续保存？",
                parent=self.window,
            ):
                return
        try:
            self._capture_binding_fields()
            bindings = [
                AreaProjectBinding(project_id=project_id, **metadata)
                for project_id, metadata in self._binding_metadata.items()
                if project_id in selected
            ]
            for binding in bindings:
                bound = self.sources_by_project.get(binding.project_id)
                if bound is None:
                    continue
                for source_id in (
                    binding.default_business_source, binding.default_menu_source,
                ):
                    if source_id and source_id not in bound:
                        raise WorkspaceConfigError(
                            f"默认数据源 {source_id} 不属于项目 {binding.project_id} 的已有绑定。"
                        )
            area = self.service.save_area(
                self.name_var.get(), selected, self.description_var.get(),
                area_id=self._editing_id, bindings=bindings,
            )
        except (WorkspaceConfigError, ValueError) as exc:
            messagebox.showerror("区域维护", str(exc), parent=self.window)
            return
        self._editing_id = area.id
        self._reload()
        if self.on_saved is not None:
            self.on_saved()

    def _delete(self) -> None:
        if not self._editing_id:
            messagebox.showinfo("区域维护", "请先选择要删除的区域。", parent=self.window)
            return
        if not messagebox.askyesno(
            "区域维护", "删除区域不会删除项目，但相关任务将保留历史。继续？",
            parent=self.window,
        ):
            return
        try:
            self.service.delete_area(self._editing_id)
        except WorkspaceConfigError as exc:
            messagebox.showerror("区域维护", str(exc), parent=self.window)
            return
        self._new_area()
        self._reload()
        if self.on_saved is not None:
            self.on_saved()
