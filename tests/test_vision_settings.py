"""双模型设置只用临时程序、模拟环境和本地回放，避免读取业务配置或发送真实请求。"""

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_desktop_ui import FakeWorkspaceService
from test_desktop_ui import root as root
from test_desktop_ui import tk_root as tk_root
from test_model_setup import FakeEnvironment, _claude_executable, _successful_runner

from autocoding_agent import model_setup
from autocoding_agent.config import Settings
from autocoding_agent.embedding_setup import EmbeddingConnectionConfig, EmbeddingSetupState
from autocoding_agent.interfaces.system_settings_ui import SystemSettingsDialog
from autocoding_agent.model.runtime.activity import RuntimeActivity
from autocoding_agent.model_setup import ClaudeModelSetupService, ModelSetupError
from autocoding_agent.sqlserver_config import SQLServerConfigState
from autocoding_agent.workspace_knowledge import MarkdownKnowledgeService


@pytest.fixture
def service(tmp_path, monkeypatch):
    environment = FakeEnvironment({
        "AUTO_CODING_CLAUDE_COMMAND": str(_claude_executable(tmp_path)),
        "AUTO_CODING_CLAUDE_MODEL": "reason",
        "ANTHROPIC_AUTH_TOKEN": "fake-saved",
        "ANTHROPIC_BASE_URL": "https://example.test/anthropic",
    })
    settings = Settings(data_dir=tmp_path / "state", _env_file=None)
    monkeypatch.setattr(model_setup, "get_settings", Mock(return_value=settings))
    return ClaudeModelSetupService(environment, runner=_successful_runner())


def test_optional_vision_setting_preserved_by_legacy_save_and_cleared_explicitly(service):
    old = service.inspect()
    assert old.ready and old.vision_model == ""
    fields = dict(command=old.installation.command, endpoint=old.endpoint, model="pro", api_key="")
    updated = service.save(**fields, vision_model="  vision  ")
    assert (updated.model, updated.vision_model) == ("pro", "vision")
    assert service.save(**fields).vision_model == "vision"
    assert "AUTO_CODING_VISION_MODEL" not in service.environment.saved[-1]
    assert service.save(**fields, vision_model="   ").vision_model == ""
    assert service.environment.values["AUTO_CODING_VISION_MODEL"] == ""
    assert service.environment.values["ANTHROPIC_AUTH_TOKEN"] == "fake-saved"


@pytest.mark.parametrize("raw", [None, "  ", "  vision-test  "])
def test_settings_read_optional_vision_model(monkeypatch, raw):
    if raw is not None:
        monkeypatch.setenv("AUTO_CODING_VISION_MODEL", raw)
    assert Settings(_env_file=None).vision_model == (raw or "").strip()


@pytest.mark.parametrize(("vision", "delivered", "wrong", "error"), [
    (False, False, False, None),
    (True, True, False, None),
    (True, False, False, "未收到有效读图记录"),
    (True, True, True, "答案不正确"),
])
def test_probe_uses_an_isolated_challenge_and_requires_evidence(
    service, monkeypatch, vision, delivered, wrong, error,
):
    state = service.inspect()
    candidate = "draft-vision" if vision else "draft-reason"
    monkeypatch.setattr(model_setup.secrets, "randbelow", lambda _: 42)
    calls = []

    def observed(turn, response_model, run_id, event_sink):
        calls.append(turn)
        if vision:
            event_sink(RuntimeActivity(
                run_id=run_id, kind="tool_finished", tool_name="Read", summary="读图",
                data={"image_number": 1, "image_delivered": delivered, "is_error": False},
            ))
        answer = "100042" if vision else "159"
        return SimpleNamespace(output=response_model(answer="0" if wrong else answer))

    runtime = Mock()
    runtime.run_structured_observed = observed
    monkeypatch.setattr(model_setup, "ClaudeCodeRuntime", Mock(return_value=runtime))
    fields = dict(command=state.installation.command, endpoint=state.endpoint, model=candidate,
                  vision=vision, api_key="fake-draft")
    if error:
        with pytest.raises(ModelSetupError, match=error):
            service.test(**fields)
    else:
        assert candidate in service.test(**fields)
    [turn] = calls
    assert turn.vision_only is vision
    assert turn.model_override == turn.environment["ANTHROPIC_MODEL"] == candidate
    assert turn.environment["ANTHROPIC_AUTH_TOKEN"] == "fake-draft"
    assert turn.tools == turn.allowed_tools == (["Read"] if vision else [])
    assert len(turn.attachment_paths) == int(vision)
    assert not turn.history and not turn.additional_dirs and not turn.runtime_session_id
    assert "100042" not in turn.user_message + turn.system_prompt
    assert not Path(turn.workspace).exists()
    assert not service.environment.saved and service.inspect() == state


@pytest.mark.parametrize("has_endpoint", [True, False])
def test_changed_endpoint_cannot_probe_or_save_with_stored_key(service, monkeypatch, has_endpoint):
    runtime = Mock()
    monkeypatch.setattr(model_setup, "ClaudeCodeRuntime", runtime)
    if not has_endpoint:
        service.environment.values.pop("ANTHROPIC_BASE_URL")
    before = service.inspect()
    fields = dict(command=before.installation.command, endpoint="https://other.test",
                  model="draft", api_key="  ")
    with pytest.raises(ModelSetupError, match="API 地址已变更"):
        service.test(**fields)
    runtime.assert_not_called()
    for vision_model in ("", "vision"):
        with pytest.raises(ModelSetupError, match="API 地址已变更"):
            service.save(**fields, vision_model=vision_model)
    if has_endpoint:
        with pytest.raises(ModelSetupError, match="API 地址已变更"):
            service.save(**fields)
    assert not service.environment.saved and service.inspect() == before


def test_save_can_reuse_key_on_same_endpoint_and_replace_it_when_switching(service):
    before = service.inspect()
    fields = dict(command=before.installation.command, model=before.model, vision_model="vision")
    service.save(**fields, endpoint=f"{before.endpoint}/", api_key="")
    assert "ANTHROPIC_AUTH_TOKEN" not in service.environment.saved[-1]
    state = service.save(**fields, endpoint="https://other.test", api_key="fake-replacement")
    assert state.endpoint == "https://other.test"
    assert service.environment.values["ANTHROPIC_AUTH_TOKEN"] == "fake-replacement"


def test_dialog_probes_unsaved_models_in_background_and_restores_controls(
    root, tmp_path, service, monkeypatch,
):
    service.environment.values["AUTO_CODING_VISION_MODEL"] = "vision"
    dialog = SystemSettingsDialog(
        root, service,
        SimpleNamespace(inspect=SQLServerConfigState, drivers=lambda: [],
                        settings=model_setup.get_settings()),
        embedding_service=SimpleNamespace(
            inspect=EmbeddingSetupState, defaults=EmbeddingConnectionConfig,
        ),
        knowledge_service=MarkdownKnowledgeService(tmp_path / "knowledge"),
        workspace_service=FakeWorkspaceService(tmp_path),
    )
    assert (dialog.model_name_var.get(), dialog.vision_model_var.get()) == ("reason", "vision")
    dialog.model_name_var.set("next-reason")
    dialog.vision_model_var.set("next-vision")
    dialog.model_detect_button.invoke()
    workers = []

    def probe(**kwargs):
        workers.append((threading.get_ident(), kwargs["model"], kwargs["vision"]))
        if not kwargs["vision"]:
            raise ModelSetupError("模拟推理失败")
        return "模拟识图成功"

    monkeypatch.setattr(service, "test", probe)
    for button, status in [
        (dialog.model_test_button, "模拟推理失败"),
        (dialog.vision_test_button, "模拟识图成功"),
    ]:
        button.invoke()
        assert dialog.model_save_button.cget("state") == "disabled"
        assert dialog.vision_test_button.cget("state") == "disabled"
        deadline = time.monotonic() + 3
        while dialog.model_save_button.cget("state") == "disabled" and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        assert dialog.model_status_var.get() == status
        assert dialog.model_test_button.cget("state") == "normal"
        assert dialog.vision_model_entry.cget("state") == "normal"

    assert all(thread_id != threading.get_ident() for thread_id, _, _ in workers)
    assert [(name, vision) for _, name, vision in workers] == [
        ("next-reason", False), ("next-vision", True),
    ]
    assert not service.environment.saved
    dialog.model_save_button.invoke()
    saved = service.inspect()
    assert (saved.model, saved.vision_model) == ("next-reason", "next-vision")
    dialog.vision_model_var.set("   ")
    dialog.model_save_button.invoke()
    saved = service.inspect()
    assert (saved.model, saved.vision_model) == ("next-reason", "")
