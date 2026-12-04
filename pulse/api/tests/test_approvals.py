"""W2-A5-2：审批工作流（状态机、留痕、三条件强制单条复核、合规硬拦截）。"""

from __future__ import annotations

from pulse.api.app import ADMIN_ACTORS_ENV
from pulse.services.compliance import MediaView, VariantView
from pulse.services.media.review import PublishAuditLedger, PublishReviewGate
from pulse.shared.models import MediaItem


def _variant_id(created: dict) -> str:
    return created["variants"][0]["id"]


def _attach(app, variant_id: str, *, file_name: str, license_status: str = "owned", flags=()):
    """直接往变体上挂一条素材记录（夹具里不走生成链路）。"""
    app.content.store.attach_media(
        variant_id,
        [
            MediaItem(
                kind="image",
                url=f"s3://pulse-media/{file_name}",
                mime="image/jpeg",
                width=1200,
                height=900,
                license_status=license_status,
            )
        ],
        media_meta=[
            {"file_name": file_name, "review_flags": list(flags), "review_source": "vision"}
        ],
    )


def test_submit_moves_draft_to_pending_review(app, created):
    variant_id = _variant_id(created)

    response = app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    assert response.status == 200
    assert response.body["status"] == "pending_review"


def test_submit_twice_is_conflict(app, created):
    variant_id = _variant_id(created)
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    again = app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    assert again.status == 409


def test_approve_requires_pending_review(app, created):
    variant_id = _variant_id(created)

    response = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "brand_reviewer"},
    )

    assert response.status == 409
    assert "pending_review" in response.body["error"]["message"]


def test_approve_requires_actor_for_audit_trail(app, created):
    variant_id = _variant_id(created)
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    response = app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "approve", "actor": "  "}
    )

    assert response.status == 403
    assert "留痕" in response.body["error"]["message"]


def test_reject_and_needs_revision_set_status(app, created):
    variant_id = _variant_id(created)
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    rejected = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "needs_revision", "actor": "ops", "diff": {"hashtags": ["老标签", "新标签"]}},
    )

    assert rejected.status == 200
    assert rejected.body["status"] == "needs_revision"
    assert rejected.body["approval"]["diff"]["hashtags"] == ["老标签", "新标签"]


def test_compliance_block_prevents_approval_but_admin_can_override(
    app, created, compliance, monkeypatch
):
    # 管理员权限只认服务端白名单，请求体里的 is_admin 不再生效
    monkeypatch.setenv(ADMIN_ACTORS_ENV, "admin")
    variant_id = _variant_id(created)
    variant = app.content.store.get_variant(variant_id)
    compliance.check(
        VariantView(
            variant_id=variant_id,
            platform="linkedin",
            text="x" * 700,
            hashtags=("#casting", "#foundry", "#machining"),
            media=(MediaView(license_status="pending"),),
        )
    )
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    refused = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "ops"},
    )
    overridden = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "admin", "is_admin": True},
    )

    assert refused.status == 403
    assert refused.body["error"]["details"]["blocking"] == ["copyright.license_pending"]
    assert overridden.status == 200
    assert overridden.body["status"] == "approved"
    del variant


def test_batch_approve_refuses_variants_hit_by_warning_trigger(app, created, compliance):
    variant_id = _variant_id(created)
    compliance.check(
        VariantView(
            variant_id=variant_id,
            platform="linkedin",
            text=("x" * 100) + " a world-class team",
            hashtags=("#casting", "#foundry", "#machining"),
            media=(MediaView(license_status="owned"),),
        )
    )
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    response = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "batch_approve", "actor": "ops", "variant_ids": [variant_id]},
    )

    assert response.status == 200
    assert response.body["approved"] == []
    assert response.body["refused"][0]["variant_id"] == variant_id
    assert "compliance_warning" in response.body["refused"][0]["reason"]


def test_batch_approve_refuses_everything_when_brand_guide_changed(app, created):
    variant_id = _variant_id(created)
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    response = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={
            "action": "batch_approve",
            "actor": "ops",
            "variant_ids": [variant_id],
            "brand_guide_changed": True,
        },
    )

    assert response.status == 200
    assert response.body["approved"] == []
    assert "brand_guide_changed" in response.body["refused"][0]["reason"]


def test_batch_approve_accepts_clean_variants(app, created):
    variant_id = _variant_id(created)
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    response = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "batch_approve", "actor": "ops", "variant_ids": [variant_id]},
    )

    assert response.status == 200
    assert response.body["approved"] == [variant_id]
    assert app.content.store.get_variant(variant_id).status.value == "approved"


def test_approval_history_is_queryable_with_actor_and_diff(app, created):
    variant_id = _variant_id(created)
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )
    app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "brand_reviewer", "diff": {"caption.text": ["a", "b"]}},
    )

    history = app.approvals.history(variant_id)

    assert [item.action for item in history] == ["approve"]
    assert history[0].actor == "brand_reviewer"
    assert history[0].diff == {"caption.text": ["a", "b"]}


# ---- 素材审核闸门（第 4 步）


def test_approval_runs_compliance_check_on_attached_media(app, created):
    """审批时真的会跑一遍合规——以前只读旧结论，等于门是假的。"""
    variant_id = _variant_id(created)
    _attach(app, variant_id, file_name="pending.jpg", license_status="pending")
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    refused = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "ops"},
    )

    assert refused.status == 403
    assert refused.body["error"]["details"]["blocking"] == ["copyright.license_pending"]


def test_customer_document_asset_blocks_approval_and_lands_in_ledger(
    app, created, tmp_path, monkeypatch
):
    monkeypatch.setenv(ADMIN_ACTORS_ENV, "admin")
    variant_id = _variant_id(created)
    ledger = PublishAuditLedger(tmp_path / "publish_review.sqlite3")
    gate = PublishReviewGate(ledger)
    app.review = gate
    app.approvals.review = gate
    _attach(app, variant_id, file_name="order-label.jpg", flags=("customer_doc",))
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    refused = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "ops"},
    )
    overridden = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "admin", "is_admin": True},
    )

    assert refused.status == 403
    assert "素材审核未通过" in refused.body["error"]["message"]
    # 涉密素材没有"管理员豁免"这一说，管理员也过不去
    assert overridden.status == 403
    rows = ledger.history(variant_id=variant_id)
    assert rows and rows[0]["file_name"] == "order-label.jpg"
    assert rows[0]["decision"] == "block"


def test_body_declared_admin_is_ignored_without_server_whitelist(
    app, created, compliance, monkeypatch
):
    """请求体自报 `is_admin` 不能绕过合规硬拦截（A6 审计 F-13）。"""

    monkeypatch.delenv(ADMIN_ACTORS_ENV, raising=False)
    variant_id = _variant_id(created)
    compliance.check(
        VariantView(
            variant_id=variant_id,
            platform="linkedin",
            text="x" * 700,
            hashtags=("#casting", "#foundry", "#machining"),
            media=(MediaView(license_status="pending"),),
        )
    )
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    response = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "ops", "is_admin": True},
    )

    assert response.status == 403
    assert "合规硬拦截" in response.body["error"]["message"]


def test_third_party_mark_warning_does_not_block_approval(app, created, tmp_path):
    variant_id = _variant_id(created)
    gate = PublishReviewGate(PublishAuditLedger(tmp_path / "publish_review.sqlite3"))
    app.review = gate
    app.approvals.review = gate
    _attach(app, variant_id, file_name="worker.jpg", flags=("third_party_mark",))
    app.handle(
        "PATCH", f"/api/v1/variants/{variant_id}/status", body={"action": "submit", "actor": "ops"}
    )

    response = app.handle(
        "PATCH",
        f"/api/v1/variants/{variant_id}/status",
        body={"action": "approve", "actor": "ops"},
    )

    assert response.status == 200
    assert response.body["status"] == "approved"
