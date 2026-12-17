"""契约补充：backed_up 必有完整快照，last_success 等于 snapshots[] 中第一个 complete 条目的 creation（按 createtxg 从新到旧顺序）。

宿主机/容器侧（code_vault_common）与本机 agent（zfs-vault-agent，从 code_vault_common 导入）两个入口都要满足。
"""

from __future__ import annotations

import pytest

from conftest import CODE_VAULT_COMMON_PATH, SYSTEM_DIR, load_script_module
from test_vault_sync import make_round_record

T_NEW, T_OLD = "2026-12-13T10:00:00Z", "2026-12-13T09:00:00Z"
COMPLETE_NEW = {"name": "code-20261213-100000", "creation": T_NEW, "complete": True}
PARTIAL_NEW = {"name": "code-20261213-100000", "creation": T_NEW, "complete": False}
COMPLETE_OLD = {"name": "code-20261213-090000", "creation": T_OLD, "complete": True}


@pytest.fixture(scope="module", params=["common", "agent"])
def validate(request):
    if request.param == "common":
        mod = load_script_module(CODE_VAULT_COMMON_PATH, "cvc_consistency")
    else:
        mod = load_script_module(SYSTEM_DIR / "zfs-vault-agent", "agent_consistency")
    return lambda rep: mod.validate_vault_report(rep, expected_source="desktop")[1]


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(status="backed_up", last_success=None, snapshots=[COMPLETE_NEW]),
        dict(status="backed_up", last_success=T_NEW, snapshots=[PARTIAL_NEW]),
        dict(status="backed_up", last_success=T_OLD, last_snapshot=T_NEW, snapshots=[COMPLETE_NEW, COMPLETE_OLD]),
        dict(status="backed_up", last_success=T_NEW, last_snapshot=T_OLD, snapshots=[COMPLETE_OLD, COMPLETE_NEW]),
    ],
    ids=["no_last_success", "no_complete_snapshot", "last_success_not_newest_complete", "rollback_list_order_mismatch"],
)
def test_inconsistent_backed_up_rejected(validate, kwargs):
    assert validate(make_round_record(**kwargs)) is not None


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(status="backed_up", last_success=T_NEW, snapshots=[COMPLETE_NEW, COMPLETE_OLD]),
        dict(status="backed_up", last_success=T_OLD, last_snapshot=T_OLD, snapshots=[COMPLETE_OLD, COMPLETE_NEW]),
        dict(status="partial", last_success=None, last_snapshot=T_NEW, snapshots=[PARTIAL_NEW]),
        dict(status="partial", last_success=T_OLD, last_snapshot=T_NEW, snapshots=[PARTIAL_NEW, COMPLETE_OLD]),
        dict(status="failed", last_success=T_OLD, last_snapshot=T_OLD, snapshots=[COMPLETE_OLD]),
    ],
    ids=["backed_up", "rollback_first_complete_accepted", "first_partial", "partial_after_complete", "failed"],
)
def test_consistent_reports_accepted(validate, kwargs):
    assert validate(make_round_record(**kwargs)) is None
