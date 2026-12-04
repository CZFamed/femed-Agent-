"""P0 硬化：在飞快照、配额退补、重复投递防双发（A6 审计 F-01~F-05）。"""

from __future__ import annotations

from datetime import datetime

import pytest

from pulse.services.scheduler import InvalidSchedule
from pulse.services.scheduler.celery_app import TASK_PUBLISH_DISPATCH
from pulse.services.scheduler.tasks import publish_dispatch
from pulse.shared.enums import PublishJobStatus

from .conftest import IST, RecordingSink


# ---------------------------------------------------------------------------
# 1. 在飞任务不允许重排/立即发布（不能先投递再炸）
# ---------------------------------------------------------------------------


def test_reschedule_refused_while_job_in_flight(scheduled, dispatcher, queue):
    schedule = scheduled()
    outcome = dispatcher.enqueue_schedule(schedule.id)
    dispatcher.mark_dispatching(outcome.job_id)
    submissions = len(queue.submissions_for(TASK_PUBLISH_DISPATCH))

    with pytest.raises(InvalidSchedule, match="正在投递/发布中"):
        dispatcher.reschedule_schedule(
            schedule.id, scheduled_at=datetime(2026, 9, 25, 8, 0, tzinfo=IST)
        )

    # 没有二次投递
    assert len(queue.submissions_for(TASK_PUBLISH_DISPATCH)) == submissions


def test_publish_now_refused_while_job_in_flight(scheduled, dispatcher, queue):
    schedule = scheduled()
    outcome = dispatcher.enqueue_schedule(schedule.id)
    dispatcher.mark_dispatching(outcome.job_id)
    submissions = len(queue.submissions_for(TASK_PUBLISH_DISPATCH))

    with pytest.raises(InvalidSchedule, match="不能立即发布"):
        dispatcher.publish_now(schedule.id)

    assert len(queue.submissions_for(TASK_PUBLISH_DISPATCH)) == submissions


# ---------------------------------------------------------------------------
# 2. 配额预扣失败要退回（不能白烧 YouTube 配额）
# ---------------------------------------------------------------------------


def test_rate_limited_enqueue_refunds_reserved_quota(dispatcher, registry, scheduled):
    registry.rows["acct_linkedin_01"].quota_config = {"unit_costs": {"linkedin": 7.0}}
    first = scheduled(variant_id="var_q_001")
    second = scheduled(
        variant_id="var_q_002",
        scheduled_at=datetime(2026, 9, 24, 9, 30, tzinfo=IST),
    )

    dispatcher.enqueue_schedule(first.id)
    with pytest.raises(Exception, match="限流|冷却"):
        dispatcher.enqueue_schedule(second.id)

    consumed = dispatcher.quota_snapshot("acct_linkedin_01")["quota"]["consumed"]
    assert consumed == 7.0  # 第二次预扣已退回


def test_duplicate_unified_post_claim_refunds_quota(dispatcher, registry, scheduled):
    first = scheduled(variant_id="var_q_011")
    second = scheduled(
        variant_id="var_q_012",
        account_id="acct_youtube_01",
        scheduled_at=datetime(2026, 9, 23, 9, 30, tzinfo=IST),
    )

    outcome = dispatcher.enqueue_schedule(first.id)
    unified_post_id = dispatcher.jobs.get(outcome.job_id).unified_post_id
    duplicate = dispatcher.enqueue_schedule(second.id, unified_post_id=unified_post_id)

    assert duplicate.duplicate is True
    assert duplicate.job_id is None
    assert "已退回本次预扣配额" in duplicate.reason
    # YouTube 默认成本 1600：claim 失败后必须退回
    assert dispatcher.quota_snapshot("acct_youtube_01")["quota"]["consumed"] == 0.0


def test_queue_submit_failure_marks_job_failed_and_refunds(
    dispatcher, registry, queue, scheduled, monkeypatch
):
    registry.rows["acct_linkedin_01"].quota_config = {"unit_costs": {"linkedin": 5.0}}
    schedule = scheduled(variant_id="var_q_021")

    def boom(*args, **kwargs):
        raise RuntimeError("队列不可用")

    monkeypatch.setattr(queue, "submit", boom)

    with pytest.raises(RuntimeError):
        dispatcher.enqueue_schedule(schedule.id)

    job = dispatcher.jobs.get_by_schedule(schedule.id)
    assert job is not None
    assert job.status_value is PublishJobStatus.FAILED
    assert "队列投递失败" in (job.error_message or "")
    assert dispatcher.quota_snapshot("acct_linkedin_01")["quota"]["consumed"] == 0.0


# ---------------------------------------------------------------------------
# 3. 重复 dispatch 消息不能双发（mark_dispatching CAS）
# ---------------------------------------------------------------------------


def test_duplicate_dispatch_message_is_skipped(dispatcher, scheduled):
    schedule = scheduled()
    outcome = dispatcher.enqueue_schedule(schedule.id)
    unified_post_id = dispatcher.jobs.get(outcome.job_id).unified_post_id
    sink = RecordingSink()

    first = publish_dispatch(dispatcher, outcome.job_id, unified_post_id, sink=sink)
    second = publish_dispatch(dispatcher, outcome.job_id, unified_post_id, sink=sink)

    assert first["dispatched"] is True
    assert second["dispatched"] is False
    assert second["reason"].startswith("任务已被其它投递抢占")
    assert len(sink.calls) == 1
