"""P1 一致性：人工重投必须把"已判终态失败"的排期一起收回来。

契约 §3.2 里 `failed` 是排期终态、没有回边；但人工重投是操作员对那次失败的
**显式撤回**，调度器在提交重投前做补偿回滚（failed → scheduled），否则任务重投
成功后排期会永远停在 failed，看板与真实发布状态互相矛盾（A6 审计 P1-SCH-6）。
"""

from __future__ import annotations


def test_retry_job_reopens_failed_schedule_and_republishes(scheduled, dispatcher):
    schedule = scheduled()
    outcome = dispatcher.enqueue_schedule(schedule.id)
    dispatcher.mark_dispatching(outcome.job_id)
    dispatcher.apply_publish_result(
        outcome.job_id, {"ok": False, "status": "failed", "error_class": "validation_error"}
    )
    assert dispatcher.jobs.get(outcome.job_id).status_value.value == "failed"
    assert dispatcher.schedules.get(schedule.id).status_value.value == "failed"

    retried = dispatcher.retry_job(outcome.job_id)

    assert retried.status.value == "retrying"
    assert dispatcher.schedules.get(schedule.id).status_value.value == "scheduled"

    dispatcher.mark_dispatching(outcome.job_id)
    dispatcher.apply_publish_result(
        outcome.job_id,
        {"ok": True, "status": "published", "platform_post_id": "pf_retry_1"},
    )

    assert dispatcher.jobs.get(outcome.job_id).status_value.value == "published"
    assert dispatcher.schedules.get(schedule.id).status_value.value == "published"


def test_retry_job_does_not_touch_terminal_published_schedule(scheduled, dispatcher):
    """已发布的排期不能被重投逻辑倒回 scheduled（只撤回 failed）。"""

    import pytest

    schedule = scheduled()
    outcome = dispatcher.enqueue_schedule(schedule.id)
    dispatcher.mark_dispatching(outcome.job_id)
    dispatcher.apply_publish_result(
        outcome.job_id,
        {"ok": True, "status": "published", "platform_post_id": "pf_done_1"},
    )
    assert dispatcher.schedules.get(schedule.id).status_value.value == "published"

    with pytest.raises(Exception):  # published 的 job 不是 failed，重投本身就该被拒
        dispatcher.retry_job(outcome.job_id)
    assert dispatcher.schedules.get(schedule.id).status_value.value == "published"


def test_account_snapshot_reads_registry_without_raising(dispatcher):
    snapshot = dispatcher.account_snapshot("acct_linkedin_01")

    assert snapshot is not None
    assert snapshot.platform == "linkedin"
    assert dispatcher.account_snapshot("acct_missing") is None
    assert dispatcher.account_snapshot("") is None
