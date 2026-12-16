"""Claude Code discovery and model-provider configuration."""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel

from autocoding_agent.adapters.claude_code import ClaudeCodeRuntime
from autocoding_agent.adapters.process_options import hidden_window_options
from autocoding_agent.config import get_settings
from autocoding_agent.model.runtime.activity import RuntimeActivity, RuntimeEventKind
from autocoding_agent.model.runtime.turn import AgentMode, RuntimeTurn

logger = logging.getLogger("autocoding_agent.model_setup")

DEFAULT_ENDPOINT = "https://api.deepseek.com/anthropic"
DEFAULT_MODEL = "deepseek-v4-pro"


class ModelSetupError(ValueError):
    """A safe validation or persistence error suitable for the configuration UI."""


class EnvironmentStore(Protocol):
    """Small persistence boundary so secrets never need to enter project files."""

    def get(self, name: str) -> str | None: ...

    def set_many(self, values: Mapping[str, str]) -> None: ...


class UserEnvironmentStore:
    """Read process/user variables and persist configuration for the current user."""

    def get(self, name: str) -> str | None:
        process_value = os.environ.get(name)
        if process_value:
            return process_value
        if os.name != "nt":
            return None
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value, _kind = winreg.QueryValueEx(key, name)
        except (FileNotFoundError, OSError):
            return None
        return str(value) if value else None

    def set_many(self, values: Mapping[str, str]) -> None:
        # 识图模型允许显式清空，其他空值（尤其是密钥）仍表示保留原配置。
        cleaned = {
            name: value.strip() for name, value in values.items()
            if value.strip() or name == "AUTO_CODING_VISION_MODEL"
        }
        if os.name == "nt":
            try:
                import winreg

                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                    for name, value in cleaned.items():
                        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
            except OSError as exc:
                raise ModelSetupError(f"无法保存 Windows 用户配置：{exc}") from exc
        for name, value in cleaned.items():
            os.environ[name] = value


@dataclass(frozen=True)
class ClaudeInstallation:
    """Validated Claude Code executable information."""

    found: bool
    command: str | None = None
    version: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class ModelSetupState:
    """Secret-free state consumed by the desktop setup page."""

    installation: ClaudeInstallation
    endpoint: str
    model: str
    has_api_key: bool
    ready: bool
    vision_model: str = ""


class _ProbeAnswer(BaseModel):
    """只验收简短的挑战答案，探测结果不进入任务历史。"""

    answer: str


Runner = Callable[..., subprocess.CompletedProcess[str]]


class ClaudeModelSetupService:
    """Detect Claude Code and maintain the user's provider configuration."""

    def __init__(
        self,
        environment: EnvironmentStore | None = None,
        runner: Runner = subprocess.run,
    ) -> None:
        self.environment = environment or UserEnvironmentStore()
        self._runner = runner

    def inspect(self, command: str | None = None) -> ModelSetupState:
        """Return startup readiness without exposing the configured API key."""

        installation = self.detect(command)
        endpoint = self.environment.get("ANTHROPIC_BASE_URL") or DEFAULT_ENDPOINT
        model = (
            self.environment.get("AUTO_CODING_CLAUDE_MODEL")
            or self.environment.get("ANTHROPIC_MODEL")
            or DEFAULT_MODEL
        )
        has_api_key = bool(
            self.environment.get("ANTHROPIC_AUTH_TOKEN")
            or self.environment.get("ANTHROPIC_API_KEY")
        )
        ready = bool(installation.found and endpoint.strip() and model.strip() and has_api_key)
        return ModelSetupState(
            installation=installation,
            endpoint=endpoint,
            model=model,
            has_api_key=has_api_key,
            ready=ready,
            vision_model=(self.environment.get("AUTO_CODING_VISION_MODEL") or "").strip(),
        )

    def detect(self, command: str | None = None) -> ClaudeInstallation:
        """Find a real executable and verify it with a hidden `--version` call."""

        candidates = [command] if command else list(self._candidate_commands())
        last_error: str | None = None
        for candidate in candidates:
            if not candidate:
                continue
            path = Path(candidate).expanduser()
            if not self._is_executable_file(path):
                last_error = "所选文件不是可直接运行的 Claude Code 程序。"
                continue
            resolved = str(path.resolve())
            try:
                completed = self._runner(
                    [resolved, "--version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                    check=False,
                    **hidden_window_options(),
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                last_error = f"Claude Code 检测失败：{exc}"
                continue
            if completed.returncode == 0:
                version = (completed.stdout or completed.stderr).strip().splitlines()
                logger.info("claude_detection_succeeded command=%s", resolved)
                return ClaudeInstallation(
                    found=True,
                    command=resolved,
                    version=version[0] if version else "已安装",
                )
            last_error = "Claude Code 无法正常运行，请重新安装或选择正确的 claude.exe。"
        logger.warning("claude_detection_failed")
        return ClaudeInstallation(
            found=False,
            error=last_error or "未检测到 Claude Code，请先安装或手动选择 claude.exe。",
        )

    def _validated_provider(
        self,
        *,
        command: str,
        endpoint: str,
        model: str,
        api_key: str,
        allow_initial_binding: bool = False,
    ) -> dict[str, str]:
        """保存和独立探测共用相同的程序、服务地址和密钥校验。"""

        installation = self.detect(command.strip())
        if not installation.found or not installation.command:
            raise ModelSetupError(
                installation.error or "请选择可正常运行的 Claude Code 程序。"
            )
        endpoint = endpoint.strip().rstrip("/")
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ModelSetupError("API 地址必须是完整的 http:// 或 https:// 地址。")
        model = model.strip()
        if not model:
            raise ModelSetupError("模型名称不能为空。")
        existing_key = self.environment.get("ANTHROPIC_AUTH_TOKEN") or self.environment.get(
            "ANTHROPIC_API_KEY"
        )
        api_key = api_key.strip()
        if not api_key and not existing_key:
            raise ModelSetupError("请输入 API Key。")
        if not api_key:
            # 仅旧版保存接口允许首次为已有密钥绑定地址。设置页和测试以展示的默认地址为准。
            saved_endpoint = self.environment.get("ANTHROPIC_BASE_URL")
            if not saved_endpoint and not allow_initial_binding:
                saved_endpoint = DEFAULT_ENDPOINT
            if saved_endpoint and endpoint != saved_endpoint.strip().rstrip("/"):
                raise ModelSetupError("API 地址已变更，请输入该地址的密钥。")

        values = {
            "AUTO_CODING_CLAUDE_COMMAND": installation.command,
            "AUTO_CODING_CLAUDE_MODEL": model,
            "ANTHROPIC_BASE_URL": endpoint,
            "ANTHROPIC_MODEL": model,
        }
        if api_key:
            values["ANTHROPIC_AUTH_TOKEN"] = api_key
        return values

    def save(
        self,
        *,
        command: str,
        endpoint: str,
        model: str,
        api_key: str,
        vision_model: str | None = None,
    ) -> ModelSetupState:
        """旧调用方省略识图模型时保留配置，设置页显式传空则回到单模型。"""
        values = self._validated_provider(
            command=command, endpoint=endpoint, model=model, api_key=api_key,
            allow_initial_binding=vision_model is None,
        )
        if vision_model is not None:
            values["AUTO_CODING_VISION_MODEL"] = vision_model.strip()
        self.environment.set_many(values)
        get_settings.cache_clear()
        logger.info(
            "model_configuration_saved command=%s model=%s api_key_updated=%s",
            values["AUTO_CODING_CLAUDE_COMMAND"],
            values["AUTO_CODING_CLAUDE_MODEL"],
            bool(api_key.strip()),
        )
        return self.inspect(values["AUTO_CODING_CLAUDE_COMMAND"])

    def test(
        self, *, command: str, endpoint: str, model: str, api_key: str = "", vision: bool = False,
    ) -> str:
        """只在临时会话中探测表单里的候选模型，不写入配置或修改其他任务的环境。"""
        values = self._validated_provider(
            command=command, endpoint=endpoint, model=model, api_key=api_key,
        )
        endpoint = values["ANTHROPIC_BASE_URL"]
        token = values.get("ANTHROPIC_AUTH_TOKEN") or self.environment.get("ANTHROPIC_AUTH_TOKEN")
        model = values["ANTHROPIC_MODEL"]
        environment = {
            "ANTHROPIC_BASE_URL": endpoint,
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_AUTH_TOKEN": token or "",
            "ANTHROPIC_API_KEY": "" if token else self.environment.get("ANTHROPIC_API_KEY") or "",
        }
        settings = get_settings().model_copy(update={
            "claude_command": values["AUTO_CODING_CLAUDE_COMMAND"],
            "claude_model": model,
            "claude_timeout_seconds": 60,
        })
        role = "图片识别" if vision else "推理"
        with tempfile.TemporaryDirectory(prefix="ace-model-test-") as temp:
            directory = Path(temp).resolve()
            paths = []
            if vision:
                # 答案只出现在合成图内，避免仅靠提示词就通过测试。
                expected = str(100000 + secrets.randbelow(900000))
                sample = directory / "image_1.png"
                with Image.new("RGB", (512, 144), "white") as image:
                    ImageDraw.Draw(image).text(
                        (256, 72), expected, font=ImageFont.load_default(size=92),
                        fill="black", anchor="mm",
                    )
                    image.save(sample)
                paths = [str(sample)]
                question = f"请用 Read 读取这张图片，返回其中的六位数字。图片路径为 {sample}"
            else:
                number = 100 + secrets.randbelow(900)
                expected = str(number + 17)
                question = f"请计算 {number} + 17 并返回结果。"
            tools = ["Read"] if vision else []
            turn = RuntimeTurn(
                session_id=str(uuid4()), workspace=str(directory), mode=AgentMode.INSPECT,
                user_message=question, system_prompt="仅测试连接。answer 只填数字字符串。",
                tools=tools, allowed_tools=tools, attachment_paths=paths,
                model_override=model, vision_only=vision, environment=environment,
            )
            events: list[RuntimeActivity] = []
            try:
                result = ClaudeCodeRuntime(settings).run_structured_observed(
                    turn, _ProbeAnswer, str(uuid4()), events.append,
                )
            except Exception as exc:
                # 供应商错误可能含凭据或完整请求，界面和日志只显示安全摘要。
                raise ModelSetupError(
                    f"{role}模型连接失败，请检查服务地址、密钥和模型名称。"
                ) from exc
            if vision and not any(
                event.kind == RuntimeEventKind.TOOL_FINISHED and event.tool_name == "Read"
                and event.data.get("image_number") == 1 and event.data.get("image_delivered")
                and event.data.get("is_error") is False for event in events
            ):
                raise ModelSetupError("未收到有效读图记录，请检查模型是否支持图片。")
            if result.output.answer.strip() != expected:
                raise ModelSetupError(f"{role}模型已响应，但测试答案不正确。")
        return f"{role}模型测试通过 · {model}"

    def _candidate_commands(self) -> tuple[str | None, ...]:
        appdata = os.environ.get("APPDATA")
        return (
            self.environment.get("AUTO_CODING_CLAUDE_COMMAND"),
            self.environment.get("AUTO_TASK_AGENT_CLAUDE_CODE_COMMAND"),
            shutil.which("claude.exe"),
            shutil.which("claude"),
            r"D:\claude\node_modules\@anthropic-ai\claude-code\bin\claude.exe",
            str(Path(appdata) / "npm" / "claude.exe") if appdata else None,
        )

    @staticmethod
    def _is_executable_file(path: Path) -> bool:
        if not path.is_file():
            return False
        return os.name != "nt" or path.suffix.casefold() in {".exe", ".com"}
