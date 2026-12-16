"""Environment-backed runtime configuration."""

from __future__ import annotations

import os
import shutil
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from autocoding_agent.database_models import (
    DEFAULT_QUERY_MAX_ROWS,
    DEFAULT_QUERY_TIMEOUT_SECONDS,
)


def _default_claude_command() -> str:
    """Prefer a directly executable Claude binary, especially on Windows."""

    return resolve_claude_command(None)


def _windows_user_environment(name: str) -> str | None:
    """Read a newly saved user environment value before the current process is restarted."""

    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value) if value else None
    except OSError:
        return None


def resolve_claude_command(configured: str | None) -> str:
    """Resolve a runnable Claude binary even when a parent process has a stale value."""

    candidates = [
        configured,
        os.getenv("AUTO_CODING_CLAUDE_COMMAND"),
        _windows_user_environment("AUTO_CODING_CLAUDE_COMMAND"),
        os.getenv("AUTO_TASK_AGENT_CLAUDE_CODE_COMMAND"),
        _windows_user_environment("AUTO_TASK_AGENT_CLAUDE_CODE_COMMAND"),
        shutil.which("claude.exe"),
        shutil.which("claude"),
        r"D:\claude\node_modules\@anthropic-ai\claude-code\bin\claude.exe",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if not path.is_file():
            continue
        if os.name == "nt" and path.suffix.casefold() not in {".exe", ".com"}:
            continue
        return str(path.resolve())
    return (configured or "claude").strip() or "claude"


def _default_hermes_home() -> Path:
    configured = os.getenv("HERMES_HOME") or _windows_user_environment("HERMES_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".hermes"


def _default_hermes_command() -> str:
    home = _default_hermes_home()
    candidates = [
        os.getenv("AUTO_CODING_HERMES_COMMAND"),
        shutil.which("hermes.exe"),
        shutil.which("hermes"),
        home / "bin" / "hermes.exe",
        home / "bin" / "hermes",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            return str(path.resolve())
    return "hermes"


class Settings(BaseSettings):
    """Configuration that may change between machines or model providers."""

    claude_command: str = Field(default_factory=_default_claude_command)
    claude_model: str = "deepseek-v4-pro"
    vision_model: str = Field(
        default="", description="独立图片识别模型。留空时沿用原有的单模型调用流程。",
    )
    claude_timeout_seconds: int = Field(default=600, ge=10)
    agent_max_model_calls_per_run: int = Field(
        default=100,
        ge=10,
        le=500,
        description="单次运行允许的模型调用上限；达到后保存进展并暂停。",
    )
    agent_max_tool_output_chars_per_run: int = Field(
        default=1_000_000,
        ge=10_000,
        le=1_000_000,
        description="单次运行累计工具输出字符上限；达到后保存进展并暂停。",
    )
    agent_search_budget: int = Field(
        default=100,
        ge=10,
        le=200,
        description="单轮源码搜索基础额度；有新搜索进展时自动延长。",
    )
    agent_search_hard_limit: int = Field(
        default=200,
        ge=10,
        le=500,
        description="单轮源码搜索的硬上限，自动延长不能超过该值。",
    )
    agent_search_extension: int = Field(
        default=25,
        ge=5,
        le=100,
        description="搜索有进展时每次延长的调用额度。",
    )
    agent_model_call_extensions: int = Field(
        default=2,
        ge=0,
        le=5,
        description="异常只读调查达到模型调用上限后，按证据进展自动延长的次数。",
    )
    compact_phase_prompts: bool = Field(
        default=True,
        description="按阶段精简内置提示词与模型输出结构，关闭后恢复完整说明与字段。",
    )
    max_budget_usd: float | None = Field(default=None, gt=0)
    hermes_skills_enabled: bool = True
    hermes_command: str = Field(default_factory=_default_hermes_command)
    hermes_home: Path = Field(default_factory=_default_hermes_home)
    hermes_use_ace_provider: bool = True
    hermes_model: str = "deepseek-v4-flash"
    hermes_skill_allowed_categories: str = "software-development,github,research"
    hermes_skill_timeout_seconds: int = Field(default=120, ge=10, le=600)
    hermes_skill_max_output_chars: int = Field(default=12000, ge=1000, le=16000)
    hermes_skill_max_turns: int = Field(default=4, ge=1, le=12)
    hermes_skill_max_rounds: int = Field(default=1, ge=1, le=2)
    data_dir: Path = Field(default_factory=lambda: Path.home() / ".autocoding-agent")
    incident_sqlite_path: Path | None = None
    database_max_rows: int = Field(default=DEFAULT_QUERY_MAX_ROWS, ge=1, le=1000)
    database_query_timeout_seconds: int = Field(
        default=DEFAULT_QUERY_TIMEOUT_SECONDS,
        ge=1,
        le=60,
    )
    database_max_query_rounds: int = Field(
        default=3, ge=1, le=5,
        description="开发任务只读查询轮次上限；为失败后的自动纠正留出余量。",
    )
    development_max_query_repair_rounds: int = Field(
        default=1, ge=0, le=3,
        description="开发任务只读查询失败后，自动回灌错误并允许纠正的次数。",
    )
    development_max_live_db_queries: int = Field(
        default=20,
        ge=1,
        le=100,
        description="开发只读调查中 ace-db 工具允许执行的查询总数上限。",
    )
    incident_max_page_query_rounds: int = Field(default=2, ge=1, le=5)
    incident_max_business_query_rounds: int = Field(default=2, ge=1, le=5)
    incident_max_query_repair_rounds: int = Field(default=1, ge=0, le=3)
    incident_max_live_db_queries: int = Field(
        default=20,
        ge=1,
        le=100,
        description="异常只读调查中 ace-db 工具允许执行的查询总数上限。",
    )
    agent_max_replan_rounds: int = Field(default=2, ge=1, le=10)
    runtime_lease_seconds: int = Field(default=30, ge=5, le=3600)
    max_concurrent_tasks: int = Field(
        default=3, ge=1, le=16, description="共享数据目录内的全局执行上限，超出后排队。",
    )

    @field_validator("vision_model")
    @classmethod
    def normalize_vision_model(cls, value: str) -> str:
        return value.strip()

    model_config = SettingsConfigDict(
        env_prefix="AUTO_CODING_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    """Return one immutable-in-practice settings object per process."""

    return Settings()
