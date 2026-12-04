"""P1 接口层一致性回归：事务性、账号归属、错误语义、并发与不可预测的 OAuth state。

对应 A6 全仓审计里 API 层的 P1 项（A6 审计 P1-API-1/3/4/6/8）。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from .conftest import BRIEF, AccountView


def _approve(app, variant_id):
    return app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "brand_reviewer"},
    )


def test_brief_rejects_unbound_platform_before_writing_any_variant(app, content):
    """多平台派生要么全成功、要么一个变体都不落库（不能留半成品）。"""

    body = dict(BRIEF)
    body["platforms"] = ["linkedin", "reddit"]

    response = app.handle("POST", "/api/v1/briefs", body=body, actor="ops")

    assert response.status == 409
    assert "reddit" in response.body["error"]["message"]
    assert content.store.list_variants() == ()


def test_schedule_rejects_account_from_another_platform(app, approved, registry):
    """账号归属平台必须和变体一致：LinkedIn 文案不能排到 YouTube 账号。"""

    registry.rows["acct_yt_02"] = AccountView(id="acct_yt_02", platform="youtube")

    response = app.handle(
        "POST",
        f"/api/v1/variants/{approved}/schedule",
        body={"account_id": "acct_yt_02"},
    )

    assert response.status == 409
    assert "youtube" in response.body["error"]["message"]


def test_schedule_rejects_unknown_account(app, approved):
    response = app.handle(
        "POST",
        f"/api/v1/variants/{approved}/schedule",
        body={"account_id": "acct_ghost"},
    )

    assert response.status == 404
    assert "acct_ghost" in response.body["error"]["message"]


def test_schedule_rolls_back_when_enqueue_fails(app, approved, dispatcher, monkeypatch):
    """入队失败时刚建的排期必须收回，不能留 pending 脏记录。"""

    def boom(*args, **kwargs):
        raise RuntimeError("queue down")

    monkeypatch.setattr(dispatcher, "enqueue_schedule", boom)

    response = app.handle(
        "POST",
        f"/api/v1/variants/{approved}/schedule",
        body={"scheduled_at": "2026-09-23T09:30:00+05:30"},
    )

    assert response.status == 500
    records = dispatcher.schedules.list_schedules()
    assert len(records) == 1
    assert records[0].status_value.value == "cancelled"


def test_get_variants_storage_failure_is_500_not_404(app, monkeypatch):
    def boom(_content_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(app.content.store, "get_content", boom)

    response = app.handle("GET", "/api/v1/contents/b_missing/variants")

    assert response.status == 500
    assert response.body["error"]["code"] == "internal_error"


def test_approval_storage_failure_is_500_not_404(app, created, monkeypatch):
    def boom(_variant_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(app.approvals.content, "get_variant", boom)
    variant_id = created["variants"][0]["id"]

    response = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "submit", "actor": "ops"},
    )

    assert response.status == 500
    assert response.body["error"]["code"] == "internal_error"


def test_oauth_state_is_random_and_session_bound(app):
    first = app.handle("POST", "/api/v1/accounts/acct_li_01/oauth", body={})
    second = app.handle("POST", "/api/v1/accounts/acct_li_01/oauth", body={})

    state_a = first.body["oauth"]["state"]
    state_b = second.body["oauth"]["state"]

    assert state_a != state_b
    assert len(state_a) >= 24
    assert state_a in app._oauth_sessions
    assert state_b in app._oauth_sessions
    assert "client_secret" in first.body["oauth"]["missing"]
    assert first.body["oauth"]["client_secret_provided"] is False


def test_concurrent_approvals_are_serialized(app, created):
    """并发双击审批只能有一个成功，审批台账不能出现重复记录。"""

    variant_id = created["variants"][0]["id"]
    app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "submit", "actor": "ops"},
    )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: _approve(app, variant_id), range(8)))

    assert sum(1 for item in results if item.status == 200) == 1
    assert sum(1 for item in results if item.status == 409) == 7
    assert len(app.approvals.history(variant_id)) == 1
