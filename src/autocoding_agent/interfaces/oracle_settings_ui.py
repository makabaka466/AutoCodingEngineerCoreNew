"""Oracle 连接编辑；常用参数在首屏，低频参数收在高级选项中。"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from uuid import uuid4

from autocoding_agent.datasource_models import DataSourceDefinition
from autocoding_agent.oracle_config import OracleConnectionConfig


class OracleSettingsDialog:
    def __init__(self, parent, service, definition=None, on_saved=None) -> None:
        self.parent = parent
        self.service = service
        self.definition = definition
        self.on_saved = on_saved
        self.source_id = definition.datasource_id if definition else f"ds-{uuid4().hex}"
        self.connection = service.connection(self.source_id, "oracle")
        state = self.connection.inspect()
        self.window = tk.Toplevel(parent)
        self.window.title("Oracle 数据源")
        self.window.transient(parent)
        self.window.grab_set()
        self.window.protocol("WM_DELETE_WINDOW", self._close)
        self.window.grid_columnconfigure(1, weight=1)
        values = definition.model_dump() if definition else {}
        if state.config is not None:
            values.update(state.config.model_dump())
        values.setdefault("port", 1521)
        values.setdefault("mode", "thin")
        values.setdefault("identifier_type", "service_name")
        values.setdefault("connection_timeout_seconds", 10)
        self.variables = {
            key: tk.StringVar(value=str(values.get(key, "")))
            for key in (
                "name", "environment", "schema_name", "subproject", "purpose",
                "server", "port", "identifier_type", "database", "username", "password",
                "mode", "client_lib_dir", "connection_timeout_seconds",
            )
        }
        self._control_states: list[tuple[tk.Widget, str]] = []
        self.results = queue.Queue()
        self.testing = False
        self._build_basic_form()
        self._build_advanced_form()
        self.status = tk.StringVar(
            value="密码已保存，留空保持" if state.has_password else "请填写连接信息"
        )
        ttk.Label(self.window, textvariable=self.status, wraplength=560).grid(
            row=8, columnspan=2, padx=12, pady=8, sticky="w",
        )
        buttons = ttk.Frame(self.window)
        buttons.grid(row=9, columnspan=2, padx=12, pady=12)
        self.test_button = ttk.Button(buttons, text="测试连接", command=self._test)
        self.test_button.pack(side="left", padx=8)
        self.save_button = ttk.Button(buttons, text="保存数据源", command=self._save)
        self.save_button.pack(side="left", padx=8)

    def _entry(self, parent, variable, *, show="", width=44) -> ttk.Entry:
        entry = ttk.Entry(parent, textvariable=variable, width=width, show=show)
        self._control_states.append((entry, "normal"))
        return entry

    def _label(self, text: str, row: int) -> None:
        ttk.Label(self.window, text=text).grid(
            row=row, column=0, padx=12, pady=5, sticky="w",
        )

    def _build_basic_form(self) -> None:
        v = self.variables
        self._label("数据源名称", 0)
        self._entry(self.window, v["name"]).grid(
            row=0, column=1, padx=12, pady=5, sticky="ew",
        )

        self._label("实际环境", 1)
        environment = ttk.Combobox(
            self.window,
            textvariable=v["environment"],
            values=("开发", "测试", "生产", "预发布"),
            width=42,
        )
        environment.grid(row=1, column=1, padx=12, pady=5, sticky="ew")
        self._control_states.append((environment, "normal"))

        self._label("监听地址", 2)
        address_row = ttk.Frame(self.window)
        address_row.grid(row=2, column=1, sticky="ew", padx=12, pady=5)
        address_row.grid_columnconfigure(0, weight=1)
        self._entry(address_row, v["server"]).grid(row=0, column=0, sticky="ew")
        ttk.Label(address_row, text="端口").grid(row=0, column=1, padx=(10, 4))
        self._entry(address_row, v["port"], width=8).grid(row=0, column=2)

        self._label("连接标识", 3)
        identifier_row = ttk.Frame(self.window)
        identifier_row.grid(row=3, column=1, sticky="ew", padx=12, pady=5)
        identifier_row.grid_columnconfigure(2, weight=1)
        for column, text, value in (
            (0, "Service Name", "service_name"),
            (1, "SID", "sid"),
        ):
            radio = ttk.Radiobutton(
                identifier_row, text=text, variable=v["identifier_type"], value=value,
            )
            radio.grid(row=0, column=column, padx=(0, 10) if column == 0 else (0, 8))
            self._control_states.append((radio, "normal"))
        self._entry(identifier_row, v["database"]).grid(
            row=0, column=2, sticky="ew",
        )

        self._label("只读账号", 4)
        self._entry(self.window, v["username"]).grid(
            row=4, column=1, padx=12, pady=5, sticky="ew",
        )
        self._label("密码", 5)
        self._entry(self.window, v["password"], show="●").grid(
            row=5, column=1, padx=12, pady=5, sticky="ew",
        )

        self.advanced_var = tk.BooleanVar(value=False)
        toggle = ttk.Checkbutton(
            self.window,
            text="高级选项（Owner / 子项目 / 用途 / 驱动模式 / 超时）",
            variable=self.advanced_var,
            command=self._toggle_advanced,
        )
        toggle.grid(row=6, columnspan=2, padx=12, pady=(6, 2), sticky="w")
        self._control_states.append((toggle, "normal"))

    def _build_advanced_form(self) -> None:
        v = self.variables
        self.advanced_frame = ttk.Frame(self.window)
        self.advanced_frame.grid(
            row=7, columnspan=2, padx=12, pady=(0, 4), sticky="ew",
        )
        self.advanced_frame.grid_columnconfigure(1, weight=1)
        self.advanced_frame.grid_remove()

        fields = [
            ("schema_name", "Owner / Schema"),
            ("subproject", "所属子项目"),
            ("purpose", "用途"),
        ]
        for row, (key, label) in enumerate(fields):
            ttk.Label(self.advanced_frame, text=label).grid(
                row=row, column=0, padx=(0, 10), pady=4, sticky="w",
            )
            self._entry(self.advanced_frame, v[key]).grid(
                row=row, column=1, pady=4, sticky="ew",
            )

        mode_row = len(fields)
        ttk.Label(self.advanced_frame, text="驱动模式").grid(
            row=mode_row, column=0, padx=(0, 10), pady=4, sticky="w",
        )
        mode = ttk.Combobox(
            self.advanced_frame,
            textvariable=v["mode"],
            values=("thin", "thick"),
            state="readonly",
            width=10,
        )
        mode.grid(row=mode_row, column=1, pady=4, sticky="w")
        mode.bind("<<ComboboxSelected>>", self._sync_oracle_mode)
        self._control_states.append((mode, "readonly"))

        client_row = mode_row + 1
        ttk.Label(self.advanced_frame, text="Thick 客户端目录").grid(
            row=client_row, column=0, padx=(0, 10), pady=4, sticky="w",
        )
        self.client_lib_entry = self._entry(
            self.advanced_frame, v["client_lib_dir"],
        )
        self.client_lib_entry.grid(row=client_row, column=1, pady=4, sticky="ew")

        timeout_row = client_row + 1
        ttk.Label(self.advanced_frame, text="连接超时（秒）").grid(
            row=timeout_row, column=0, padx=(0, 10), pady=4, sticky="w",
        )
        self._entry(
            self.advanced_frame, v["connection_timeout_seconds"], width=10,
        ).grid(row=timeout_row, column=1, pady=4, sticky="w")
        self._sync_oracle_mode()

    def _toggle_advanced(self) -> None:
        if self.advanced_var.get():
            self.advanced_frame.grid()
        else:
            self.advanced_frame.grid_remove()

    def _sync_oracle_mode(self, _event: tk.Event[tk.Misc] | None = None) -> None:
        thin = self.variables["mode"].get() == "thin"
        if thin:
            self.variables["client_lib_dir"].set("")
        self.client_lib_entry.configure(
            state="disabled" if thin or self.testing else "normal",
        )

    def _config(self):
        names = OracleConnectionConfig.model_fields
        return OracleConnectionConfig.model_validate(
            {key: self.variables[key].get() for key in names}
        )

    def _test(self):
        if self.testing:
            return
        try:
            config = self._config()
        except ValueError:
            self.status.set("请检查地址、端口、连接标识、账号及模式配置")
            return
        password = self.variables["password"].get()
        self.testing = True
        for control, _state in self._control_states:
            control.configure(state="disabled")
        for control in (self.test_button, self.save_button):
            control.configure(state="disabled")
        self.status.set("正在连接并读取数据库版本…")

        def work():
            try:
                result = self.connection.test(config, password)
            except Exception as exc:
                result = str(exc)
            self.results.put(result)

        threading.Thread(target=work, daemon=True).start()
        self.window.after(100, self._poll)

    def _poll(self):
        if not self.window.winfo_exists():
            return
        try:
            result = self.results.get_nowait()
        except queue.Empty:
            self.window.after(100, self._poll)
            return
        self.testing = False
        self.status.set(result)
        for control, state in self._control_states:
            control.configure(state=state)
        for control in (self.test_button, self.save_button):
            control.configure(state="normal")
        self._sync_oracle_mode()

    def _save(self):
        if self.testing:
            return
        try:
            config = self._config()
            definition = DataSourceDefinition(
                datasource_id=self.source_id,
                database_type="oracle",
                **{
                    key: self.variables[key].get()
                    for key in ("name", "environment", "schema_name", "subproject", "purpose")
                },
            )
            self.service.save_source(definition, config, self.variables["password"].get())
            self.variables["password"].set("")
            if self.on_saved is not None:
                self.on_saved()
        except Exception as exc:
            messagebox.showerror("Oracle 数据源未保存", str(exc), parent=self.window)
            return
        self._close()

    def _close(self):
        self.window.destroy()
        if self.parent.winfo_exists():
            self.parent.grab_set()
