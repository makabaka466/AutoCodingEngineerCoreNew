"""区域异常转开发验收的模型回放。宿主负责调查取证、审批、写入审计和结果归属。"""

import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

from autocoding_agent.adapters.claude_code import _stream_activities
from autocoding_agent.core.models import (
    AgentDecision,
    AgentMode,
    ImplementationReview,
    RequirementReview,
    RuntimeResult,
)
from autocoding_agent.model.approval.proposal import ApprovalRequest, ChangeProposal, ProposedChange
from autocoding_agent.model.database.query import DataQuery
from autocoding_agent.model.investigation.assessment import WorkflowAssessment, WorkflowEvidence
from autocoding_agent.model.investigation.entry import InvestigationEntry


@contextmanager
def _tool(turn, run_id, sink, name, reference, inputs):
    """通过正式流解析器生成事件，包含真实工具结果、返回码及宿主推导的项目。"""
    assert name in turn.tools
    context = {}
    args = dict(run_id=run_id, workspace=turn.workspace, workspace_roots=turn.workspace_roots,
                root_projects=turn.root_projects, tool_context=context)
    started = {"type": "tool_use", "id": reference, "name": name, "input": inputs}
    for event in _stream_activities(
        {"type": "assistant", "message": {"content": [started]}}, **args,
    ):
        sink(event)
    result = {}
    yield result
    finished = {"type": "tool_result", "tool_use_id": reference,
                "is_error": bool(result.get("exit_code"))}
    for event in _stream_activities(
        {"type": "user", "message": {"content": [finished]}, "tool_use_result": result}, **args,
    ):
        sink(event)


class AreaDevelopmentRuntime:
    def __init__(self, backend: Path):
        self.backend = backend
        self.turns = []

    def run_observed(self, turn, run_id, event_sink):
        self.turns.append(turn)
        repair = self.backend / "Repair.sql"
        old = "UPDATE test SET is_valid=-1 WHERE sn=:sn;"
        new = "UPDATE test SET is_valid=-1 WHERE sn=:sn AND row_id=:row_id;"
        script = Path(os.path.relpath(self.backend / "check_repair.py", turn.workspace)).as_posix()
        pytest_args = ["-m", "pytest", "-q", "-p", "no:cacheprovider", script]
        command = subprocess.list2cmdline(["python", *pytest_args])

        if turn.mode == AgentMode.IMPLEMENT:
            with _tool(turn, run_id, event_sink, "Edit", "fix-row-filter",
                       {"file_path": str(repair), "old_string": old, "new_string": new}):
                source = repair.read_text(encoding="utf-8")
                assert source.count(old) == 1
                repair.write_text(source.replace(old, new), encoding="utf-8")
            with _tool(turn, run_id, event_sink, "Read", "read-repair",
                       {"file_path": str(repair)}):
                assert new in repair.read_text(encoding="utf-8")
            decision = AgentDecision(
                status="approval_required", message="修改已完成，申请运行 B 的业务验证。",
                changed_files=[repair.name],
                approval=ApprovalRequest(scope="verify", reason="验证同一 SN 的其他行不受影响。",
                                         proposed_actions=[command]),
                implementation_review=ImplementationReview(requirements=[
                    RequirementReview(
                        change_id="R1", status="satisfied",
                        evidence_paths=[repair.name],
                    )
                ]),
            )
        elif turn.mode == AgentMode.VERIFY:
            # 只回放模型对宿主真实结果的引用。测试不得代填退出码或再次运行 pytest。
            assert "Bash" not in turn.tools
            [check] = json.loads(turn.user_message.rsplit("\n", 1)[1])
            assert check["command"] == command and check["project_id"] == "ace-two"
            assert check["exit_code"] == 0 and "1 passed" in check["output"], check
            decision = AgentDecision(
                status="completed", message="B 项目的行更新验证通过。",
                assessment=WorkflowAssessment(
                    phase="verifying_change", result="verified", reason="实际执行 B 的验证脚本。",
                    evidence=[WorkflowEvidence(kind="validation", reference=check["reference"],
                                               project_id="ace-two")],
                ),
            )
        elif turn.user_message.startswith("异常处理："):
            decision = AgentDecision(status="needs_input", message="本次是否只修复后续保存？")
        elif "仅修复后续保存" in turn.user_message:
            decision = AgentDecision(
                status="query_required", message="复查 B 的目标行。",
                queries=[DataQuery(
                    name="recheck_state", project_id="ace-two", datasource_id="ds-two",
                    purpose="核对两个失效行。", parameters={"sn": "SN-001"},
                    sql="SELECT sn,row_id,is_valid FROM test WHERE sn=:sn",
                )],
            )
        else:
            # 宿主只有实际完成查询才会把原始结果交给调查回合。
            [result] = json.loads(turn.user_message.split("\n\n", 1)[1])
            assert result["query_name"] == "recheck_state"
            assert result["source"]["datasource_id"] == "ds-two"
            assert sorted((r["sn"], r["row_id"], r["is_valid"]) for r in result["rows"]) == [
                ("SN-001", 1, -1), ("SN-001", 2, -1),
            ]
            screen = Path(turn.workspace) / "Screen.cs"
            for path, expected in ((screen, "缺少有效测试记录"), (repair, old)):
                with _tool(turn, run_id, event_sink, "Read", f"read-{path.stem}",
                           {"file_path": str(path)}):
                    assert expected in path.read_text(encoding="utf-8")
            decision = AgentDecision(
                status="approval_required", message="请审阅 B 项目返修保存的范围调整。",
                entry=InvestigationEntry(
                    kind="code", state="confirmed", label="有效测试记录检查",
                    reason="页面检查有效记录数，与报错文案一致。", source_paths=[screen.name],
                    evidence=[WorkflowEvidence(kind="code", project_id="ace-one",
                                               reference=screen.name)],
                ),
                approval=ApprovalRequest(
                    scope="modify", reason="同 SN 的其他测试行也被失效。",
                    proposal=ChangeProposal(
                        summary="返修保存时增加行号条件。", expected_result="仅目标行失效。",
                        impact=["只影响 B 的后续保存。历史记录保留原值。"], validation=[command],
                        changes=[ProposedChange(project_id="ace-two", path=repair.name,
                                                area="返修保存", current=old, proposed=new)],
                    ),
                ),
            )
        return RuntimeResult(decision=decision, runtime_session_id="area-development")
