"""P0 硬化：可重试错误必须能真正重发、异步回执不能被可重试错误卡死（A6 审计 F-06~F-08）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pulse.services.publish.adapters.fake import FakeAdapter, FakeBehaviour
from pulse.services.publish.gateway import PublishGateway
from pulse.shared.enums import PublishJobStatus

BASE_TIME = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)


class FixedClock:
    def __init__(self, start: datetime = BASE_TIME) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def _gateway(adapter: FakeAdapter, clock: FixedClock | None = None) -> PublishGateway:
    return PublishGateway([adapter], now=clock or FixedClock())


async def test_retryable_failure_is_republished_after_backoff(make_post, credential) -> None:
    """退避窗口内重投按幂等跳过；窗口过了再投必须真的再调平台。"""

    adapter = FakeAdapter(behaviour=FakeBehaviour.RATE_LIMITED)
    clock = FixedClock()
    gateway = _gateway(adapter, clock)
    post = make_post()

    first = await gateway.dispatch(post, credential)
    assert first.status is PublishJobStatus.RETRYING

    # 退避窗口内的重复消息：幂等，不再打平台（避免限流被自己加剧）
    within = await gateway.dispatch(post, credential)
    assert within.duplicate is True
    assert adapter.publish_calls_count == 1

    # 过了退避窗口：必须真正重发，且 attempts 要递增
    clock.advance(3600)
    second = await gateway.dispatch(post, credential)

    assert second.status is PublishJobStatus.RETRYING
    assert second.duplicate is False
    assert adapter.publish_calls_count == 2
    assert gateway._store.get(post.unified_post_id).attempts == 2


async def test_published_duplicate_is_not_republished(make_post, credential) -> None:
    adapter = FakeAdapter(behaviour=FakeBehaviour.PUBLISHED)
    gateway = _gateway(adapter)
    post = make_post()

    first = await gateway.dispatch(post, credential)
    second = await gateway.dispatch(post, credential)

    assert first.status is PublishJobStatus.PUBLISHED
    assert second.duplicate is True
    assert adapter.publish_calls_count == 1


async def test_finalize_retryable_error_keeps_pending_finalize(make_post, credential) -> None:
    """轮询撞上可重试错误：保持 pending_finalize 等下一轮，不能落 retrying 后永久短路。"""

    adapter = FakeAdapter(
        behaviour=FakeBehaviour.PENDING_THEN_PUBLISHED,
        finalize_behaviour=FakeBehaviour.TRANSIENT,
    )
    gateway = _gateway(adapter)
    post = make_post()
    await gateway.dispatch(post, credential)

    outcome = await gateway.finalize(post.unified_post_id, credential)

    assert outcome.status is PublishJobStatus.PENDING_FINALIZE
    assert outcome.alert is not None
    assert gateway._store.get(post.unified_post_id).status is PublishJobStatus.PENDING_FINALIZE


async def test_pending_finalize_converges_after_transient(make_post, credential) -> None:
    adapter = FakeAdapter(
        behaviour=FakeBehaviour.PENDING_THEN_PUBLISHED,
        finalize_behaviour=FakeBehaviour.TRANSIENT,
    )
    gateway = _gateway(adapter)
    post = make_post()
    await gateway.dispatch(post, credential)

    await gateway.finalize(post.unified_post_id, credential)
    adapter.finalize_behaviour = FakeBehaviour.PUBLISHED
    outcome = await gateway.finalize(post.unified_post_id, credential)

    assert outcome.status is PublishJobStatus.PUBLISHED
    assert len(adapter.finalize_calls) == 2
