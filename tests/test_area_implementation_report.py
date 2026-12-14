"""跨项目实施核对只采信与审批项目、文件路径均一致的实际变化。"""

from pathlib import Path

import pytest

from autocoding_agent.model.approval.proposal import ApprovalRequest, ChangeProposal, ProposedChange
from autocoding_agent.model.development.session import AgentSession
from autocoding_agent.services.approval.snapshot import audit_implementation, snapshot_approval


def _review(tmp_path: Path, *projects: str):
    roots = {"ace-one": str(tmp_path / "mes"), "ace-two": str(tmp_path / "backend")}
    for root in roots.values():
        (Path(root) / "src").mkdir(parents=True)
    session = AgentSession(
        workspace=roots["ace-one"], goal="修复返修逻辑", area_id="area",
        authorized_roots=list(roots.values()), project_roots=roots,
    )
    changes = []
    for project in projects:
        (Path(roots[project]) / "src/repair.sql").write_text("old", encoding="utf-8")
        changes.append(ProposedChange(
            project_id=project, path="src/repair.sql", area="返修", current="old", proposed="new",
        ))
    snapshot = snapshot_approval(session, ApprovalRequest(
        scope="modify", reason="按行更新",
        proposal=ChangeProposal(
            summary="修复返修", expected_result="只更新选中行", changes=changes,
        ),
    ))
    assert not snapshot.issues
    return session, snapshot


@pytest.mark.parametrize("reference", [
    "src/repair.sql", r"src\repair.sql", "../backend/src/repair.sql", "ace-two:src/repair.sql",
])
def test_secondary_project_change_is_not_reported_twice(tmp_path, reference):
    session, snapshot = _review(tmp_path, "ace-two")
    target = tmp_path / "backend/src/repair.sql"
    target.write_text("new", encoding="utf-8")

    report = audit_implementation(session, snapshot, "edit", [reference, str(target)])

    assert report.changed_paths == ("ace-two:src/repair.sql",)
    assert not report.reported_only_paths


def test_ambiguous_report_cannot_borrow_evidence_from_another_project(tmp_path):
    session, snapshot = _review(tmp_path, "ace-one", "ace-two")
    target = tmp_path / "backend/src/repair.sql"
    target.write_text("new", encoding="utf-8")

    report = audit_implementation(session, snapshot, "edit", [
        "src/repair.sql", "ace-one:src/repair.sql", "ace-two:src/repair.sql", str(target),
    ])

    assert report.changed_paths == ("ace-two:src/repair.sql",)
    assert report.unchanged_paths == ("ace-one:src/repair.sql",)
    assert report.reported_only_paths == ("ace-one:src/repair.sql", "src/repair.sql")
    assert report.partial


def test_unchanged_secondary_project_still_requires_evidence(tmp_path):
    session, snapshot = _review(tmp_path, "ace-two")
    report = audit_implementation(session, snapshot, "edit", [
        "src/repair.sql", "ace-other:src/repair.sql", "src/extra.sql",
    ])

    assert report.changed_paths == ()
    assert report.reported_only_paths == (
        "ace-other:src/repair.sql", "ace-two:src/repair.sql", "src/extra.sql",
    )
