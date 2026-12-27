"""Comprehensive tests for v1.1.0 Celery workers, signed Phase 3 PO handoffs, and /metrics."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.benchmarks.models import PricingBenchmark
from app.core.config import Settings
from app.core.database import init_db
from app.core.models import ApprovalRequest, AuditLog, Vendor
from app.handoffs.finance_po import (
    CORRELATION_ID_HEADER,
    DELIVERY_ID_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    SignatureVerificationError,
    SSRFValidationError,
    build_signed_headers,
    load_po_handoff_schema,
    sign_handoff_payload,
    validate_handoff_target_url,
    validate_po_handoff_envelope,
    verify_handoff_signature,
)
from app.main import create_app
from app.purchasing.models import BudgetAccount
from app.workers.celery_app import SCHEDULE_BY_KEY, celery_app
from app.workers.tasks import audit_chain_integrity_check_task


@pytest.mark.asyncio
async def test_worker_schedules_and_all_periodic_tasks_inline(
    app_instance: FastAPI,
    seeded_client: AsyncClient,
) -> None:
    """Verify schedule listing and inline execution of all 4 periodic worker tasks."""
    # 1. Verify Celery Beat schedule contains all 4 periodic tasks
    beat_schedule = celery_app.conf.beat_schedule
    for expected_key in (
        "renewal_window_alerts",
        "budget_variance_po_sla_sweep",
        "sku_benchmark_staleness_check",
        "audit_chain_integrity_check",
    ):
        assert expected_key in SCHEDULE_BY_KEY
        assert expected_key in beat_schedule

    # 2. GET /api/v1/workers/schedules
    sched_resp = await seeded_client.get("/api/v1/workers/schedules")
    assert sched_resp.status_code == 200
    sched_data = sched_resp.json()
    assert sched_data["execution_mode"] == "inline"
    assert len(sched_data["schedules"]) == 4
    keys = {item["task_key"] for item in sched_data["schedules"]}
    assert keys == set(SCHEDULE_BY_KEY.keys())

    # 3. Seed an old pending PO approval (>48h), high-utilization budget, and stale SKU benchmark
    async with app_instance.state.session_factory() as db:
        pending_po_approval = (
            await db.execute(
                select(ApprovalRequest)
                .where(
                    ApprovalRequest.entity_type == "purchase_order",
                    ApprovalRequest.status == "pending",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        assert pending_po_approval is not None
        pending_po_approval.created_at = datetime.now(UTC) - timedelta(hours=72)

        db.add(
            BudgetAccount(
                cost_center_code="CC-CRIT-999",
                department="High Util Ops",
                fiscal_year=2026,
                annual_budget=100_000.0,
                committed_amount=96_500.0,
                owner_name="Morgan Blake",
            )
        )
        db.add(
            PricingBenchmark(
                sku_code="STALE-SKU-001",
                sku_name="Legacy Analytics Seat",
                category="Data & Analytics",
                unit_type="seat/month",
                volume_tier="51-250",
                quoted_unit_price=120.0,
                effective_year=2024,
                created_at=datetime.now(UTC) - timedelta(days=180),
            )
        )
        await db.commit()

    # 4. Run each worker task via API
    r_renewals = await seeded_client.post("/api/v1/workers/tasks/renewal_window_alerts/run")
    assert r_renewals.status_code == 200
    renewals_body = r_renewals.json()
    assert renewals_body["status"] == "completed"
    assert renewals_body["result"]["active_renewals"] >= 1
    assert set(renewals_body["result"]["window_counts"].keys()) == {
        "overdue",
        "within_30_days",
        "within_60_days",
        "within_90_days",
    }

    r_budget = await seeded_client.post("/api/v1/workers/tasks/budget_variance_po_sla_sweep/run")
    assert r_budget.status_code == 200
    budget_body = r_budget.json()
    assert budget_body["result"]["budget_alerts_count"] >= 1
    assert any(
        a["cost_center_code"] == "CC-CRIT-999" for a in budget_body["result"]["budget_alerts"]
    )
    assert budget_body["result"]["sla_breaches_count"] >= 1

    r_stale = await seeded_client.post("/api/v1/workers/tasks/sku_benchmark_staleness_check/run")
    assert r_stale.status_code == 200
    stale_body = r_stale.json()
    assert stale_body["result"]["stale_count"] >= 1
    assert "STALE-SKU-001" in stale_body["result"]["stale_skus"]

    r_audit = await seeded_client.post("/api/v1/workers/tasks/audit_chain_integrity_check/run")
    assert r_audit.status_code == 200
    audit_body = r_audit.json()
    assert audit_body["result"]["valid"] is True
    assert audit_body["result"]["total_entries"] >= 1

    # 5. Unknown worker task returns 404
    r_unknown = await seeded_client.post("/api/v1/workers/tasks/nonexistent_task/run")
    assert r_unknown.status_code == 404


def test_celery_eager_standalone_task_execution(tmp_path: Path) -> None:
    """Verify Celery task wrapper runs offline in eager mode against a SQLite database."""
    db_file = tmp_path / "celery_eager.db"
    celery_app.conf.task_always_eager = True
    async_result = audit_chain_integrity_check_task.apply(
        kwargs={"database_url": f"sqlite+aiosqlite:///{db_file}"}
    )
    output = async_result.get()
    assert output["task"] == "audit_chain_integrity_check"
    assert output["valid"] is True
    assert output["total_entries"] == 0


@pytest.mark.asyncio
async def test_canonical_contract_schema_parity(seeded_client: AsyncClient) -> None:
    """Verify root and packaged contract JSON schemas match and are exposed via API."""
    repo_root = Path(__file__).resolve().parents[2]
    root_schema_path = repo_root / "contracts" / "procurement_po_approved.v1.json"
    packaged_schema_path = (
        repo_root / "backend" / "app" / "handoffs" / "schemas" / "procurement_po_approved.v1.json"
    )
    assert root_schema_path.is_file()
    assert packaged_schema_path.is_file()
    assert root_schema_path.read_text(encoding="utf-8") == packaged_schema_path.read_text(
        encoding="utf-8"
    )

    loaded = load_po_handoff_schema()
    assert loaded["properties"]["event_type"]["const"] == "procurement.po.approved.v1"
    assert loaded["properties"]["source_agent"]["const"] == "ai-procurement-manager"
    assert loaded["properties"]["target_agent"]["const"] == "ai-finance-ops"
    assert loaded["additionalProperties"] is False

    resp = await seeded_client.get("/api/v1/handoffs/finance-po/contract")
    assert resp.status_code == 200
    assert resp.json() == loaded


def test_hmac_signature_generation_and_verification() -> None:
    """Verify canonical `{timestamp}.{raw_body}` HMAC-SHA256 signing and replay protection."""
    raw_body = b'{"event_type":"procurement.po.approved.v1","delivery_id":"dlv-12345678"}'
    secret = "super-secret-workforce-signing-key-32bytes"
    now_ts = int(time.time())

    ts_header, sig_header = sign_handoff_payload(raw_body, secret, timestamp=now_ts)
    assert ts_header == str(now_ts)
    assert sig_header.startswith("v1=")
    assert len(sig_header) == 3 + 64

    verified_ts = verify_handoff_signature(
        raw_body,
        secret,
        ts_header,
        sig_header,
        now=now_ts + 10,
    )
    assert verified_ts == now_ts

    # Tampered body rejected
    with pytest.raises(SignatureVerificationError, match="mismatch"):
        verify_handoff_signature(raw_body + b" ", secret, ts_header, sig_header, now=now_ts)

    # Wrong secret rejected
    with pytest.raises(SignatureVerificationError, match="mismatch"):
        verify_handoff_signature(raw_body, "wrong-secret", ts_header, sig_header, now=now_ts)

    # Expired timestamp (>300s) rejected
    with pytest.raises(SignatureVerificationError, match="replay window"):
        verify_handoff_signature(raw_body, secret, ts_header, sig_header, now=now_ts + 301)

    # Missing headers rejected
    with pytest.raises(SignatureVerificationError, match="Missing required headers"):
        verify_handoff_signature(raw_body, secret, None, sig_header, now=now_ts)

    # Bad prefix rejected
    with pytest.raises(SignatureVerificationError, match="must start with"):
        verify_handoff_signature(raw_body, secret, ts_header, sig_header[3:], now=now_ts)

    headers = build_signed_headers(
        raw_body,
        secret,
        delivery_id="dlv-12345678",
        correlation_id="corr-PO-20261001",
        timestamp=now_ts,
    )
    assert headers[TIMESTAMP_HEADER] == ts_header
    assert headers[SIGNATURE_HEADER] == sig_header
    assert headers[DELIVERY_ID_HEADER] == "dlv-12345678"
    assert headers[CORRELATION_ID_HEADER] == "corr-PO-20261001"


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "http://127.0.0.1:8000/api/v1/handoffs/procurement-to-finance",
        "http://localhost:8000/api/v1/handoffs/procurement-to-finance",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal/hook",
        "http://192.168.1.50/hook",
        "http://[::1]:8000/hook",
        "http://metadata.google.internal/computeMetadata/v1/",
        "file:///etc/passwd",
        "ftp://finance-ops.example.com/upload",
        "https://user:pass@finance-ops.example.com/hook",
    ],
)
def test_ssrf_url_validation_rejects_unsafe_targets(unsafe_url: str) -> None:
    """Ensure SSRF validator blocks loopback, private RFC1918, metadata IPs, and bad schemes."""
    with pytest.raises(SSRFValidationError):
        validate_handoff_target_url(unsafe_url)


@pytest.mark.asyncio
async def test_po_handoff_hitl_409_gating_ssrf_and_live_mock_transport(
    app_instance: FastAPI,
    seeded_client: AsyncClient,
) -> None:
    """Test HTTP 409 HITL gating (>= $10k), SSRF block, dry-run, live dispatch, and idempotency."""
    async with app_instance.state.session_factory() as db:
        vendor = (await db.execute(select(Vendor).limit(1))).scalar_one()
        budget = (await db.execute(select(BudgetAccount).limit(1))).scalar_one()

    # 1. Create a low-value PO (< $10,000) -> succeeds in offline dry-run without HITL approval
    low_po_resp = await seeded_client.post(
        "/api/v1/purchasing/orders",
        json={
            "po_number": "PO-2026-4501",
            "vendor_id": vendor.id,
            "cost_center_code": budget.cost_center_code,
            "requester_name": "Nadia Patel",
            "line_items": [
                {
                    "sku_code": "CLD-SUPPORT-PRO",
                    "description": "Support Add-on",
                    "quantity": 1,
                    "unit_price": 4500.0,
                    "line_total": 4500.0,
                }
            ],
        },
    )
    assert low_po_resp.status_code == 201
    low_po = low_po_resp.json()

    dry_run_resp = await seeded_client.post(
        "/api/v1/handoffs/finance-po/dispatch",
        json={
            "po_id": low_po["id"],
            "dry_run": True,
        },
    )
    assert dry_run_resp.status_code == 200
    dry_data = dry_run_resp.json()
    assert dry_data["status"] == "dry_run"
    assert dry_data["schema_valid"] is True
    assert validate_po_handoff_envelope(dry_data["event"]) == []
    assert dry_data["event"]["payload"]["amount_usd"] == 4500.0
    assert dry_data["headers"][SIGNATURE_HEADER].startswith("v1=")

    # Verify SSRF rejection via API endpoint
    ssrf_resp = await seeded_client.post(
        "/api/v1/handoffs/finance-po/dispatch",
        json={
            "po_id": low_po["id"],
            "target_url": "http://169.254.169.254/latest/meta-data/",
            "dry_run": True,
        },
    )
    assert ssrf_resp.status_code == 400
    assert "SSRF" in ssrf_resp.json()["detail"]

    # 2. Create a high-value PO (exact $10,000 boundary) -> unapproved triggers HTTP 409 HITL gate
    high_po_resp = await seeded_client.post(
        "/api/v1/purchasing/orders",
        json={
            "po_number": "PO-2026-9001",
            "vendor_id": vendor.id,
            "cost_center_code": budget.cost_center_code,
            "requester_name": "Nadia Patel",
            "line_items": [
                {
                    "sku_code": "ENT-GPU-CLUSTER",
                    "description": "GPU Inference Node Pack",
                    "quantity": 2,
                    "unit_price": 5000.0,
                    "line_total": 10000.0,
                }
            ],
        },
    )
    assert high_po_resp.status_code == 201
    high_po = high_po_resp.json()

    gated_resp = await seeded_client.post(
        "/api/v1/handoffs/finance-po/dispatch",
        json={"po_id": high_po["id"], "dry_run": True},
    )
    assert gated_resp.status_code == 409
    gate_detail = gated_resp.json()["detail"]
    assert gate_detail["error"] == "hitl_approval_required"
    assert gate_detail["reason_code"] == "missing_approval"
    assert gate_detail["threshold_usd"] == 10000.0

    # Separation of duties violation (approver == requester) also blocked with HTTP 409
    sod_resp = await seeded_client.post(
        "/api/v1/handoffs/finance-po/dispatch",
        json={
            "po_id": high_po["id"],
            "dry_run": True,
            "approval": {
                "approver_id": "Nadia Patel",
                "approver_role": "cfo",
                "approved_at": "2026-12-27T20:00:00Z",
                "ticket_id": "HITL-SOD001",
            },
        },
    )
    assert sod_resp.status_code == 409
    assert sod_resp.json()["detail"]["reason_code"] == "sod_violation"

    # Insufficient role also blocked with HTTP 409
    role_resp = await seeded_client.post(
        "/api/v1/handoffs/finance-po/dispatch",
        json={
            "po_id": high_po["id"],
            "dry_run": True,
            "approval": {
                "approver_id": "Samira Chen",
                "approver_role": "analyst",
                "approved_at": "2026-12-27T20:00:00Z",
                "ticket_id": "HITL-ROLE01",
            },
        },
    )
    assert role_resp.status_code == 409
    assert role_resp.json()["detail"]["reason_code"] == "insufficient_role"

    # 3. Submit and approve the high-value PO via governance HITL workflow
    submit_resp = await seeded_client.post(
        f"/api/v1/purchasing/orders/{high_po['id']}/submit",
        json={"requested_by": "Nadia Patel", "justification": "Q1 capacity expansion"},
    )
    assert submit_resp.status_code == 201
    approval_id = submit_resp.json()["approval_id"]

    decide_resp = await seeded_client.post(
        f"/api/v1/governance/approvals/{approval_id}/decide",
        json={
            "decision": "approved",
            "decided_by": "Evelyn Shaw",
            "decision_notes": "Approved for AP booking.",
        },
    )
    assert decide_resp.status_code == 200

    # 4. Live async dispatch using httpx.MockTransport and verify signature + idempotency
    captured_requests: list[httpx.Request] = []
    secret = app_instance.state.settings.workforce_handoff_signing_secret

    def mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        raw = request.content
        verify_handoff_signature(
            raw,
            secret,
            request.headers.get(TIMESTAMP_HEADER),
            request.headers.get(SIGNATURE_HEADER),
        )
        parsed = json.loads(raw.decode("utf-8"))
        assert validate_po_handoff_envelope(parsed) == []
        assert parsed["approval"]["approver_id"] == "Evelyn Shaw"
        assert parsed["approval"]["approver_role"] == "cfo"
        return httpx.Response(
            202,
            json={
                "status": "accepted",
                "action_taken": "ap_booking_scheduled",
                "delivery_id": parsed["delivery_id"],
            },
        )

    app_instance.state.handoff_http_transport = httpx.MockTransport(mock_handler)
    target = "https://93.184.216.34/api/v1/handoffs/procurement-to-finance"

    live_resp = await seeded_client.post(
        "/api/v1/handoffs/finance-po/dispatch",
        json={
            "po_id": high_po["id"],
            "target_url": target,
            "delivery_id": "dlv-po-live-0001",
            "correlation_id": "corr-po-live-0001",
            "dry_run": False,
        },
    )
    assert live_resp.status_code == 200
    live_data = live_resp.json()
    assert live_data["status"] == "dispatched"
    assert live_data["idempotent_replay"] is False
    assert live_data["remote_status_code"] == 202
    assert live_data["remote_response"]["action_taken"] == "ap_booking_scheduled"
    assert len(captured_requests) == 1

    # 5. Replay same delivery_id -> idempotent replay without second outbound POST
    replay_resp = await seeded_client.post(
        "/api/v1/handoffs/finance-po/dispatch",
        json={
            "po_id": high_po["id"],
            "target_url": target,
            "delivery_id": "dlv-po-live-0001",
            "correlation_id": "corr-po-live-0001",
            "dry_run": False,
        },
    )
    assert replay_resp.status_code == 200
    replay_data = replay_resp.json()
    assert replay_data["idempotent_replay"] is True
    assert len(captured_requests) == 1

    # 6. Verify Prometheus /metrics reflects HTTP, handoffs, HITL 409 blocks, and audit health
    metrics_resp = await seeded_client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert "text/plain" in metrics_resp.headers["content-type"]
    body = metrics_resp.text
    assert "procurement_http_requests_total" in body
    assert "procurement_http_request_duration_seconds_bucket" in body
    assert 'procurement_po_handoffs_total{outcome="dispatched",mode="live"} 1' in body
    assert 'procurement_po_handoffs_total{outcome="idempotent_replay",mode="live"} 1' in body
    assert 'procurement_po_handoffs_total{outcome="ssrf_blocked",mode="dry_run"} 1' in body
    assert (
        'procurement_hitl_gate_blocks_total{workflow="procurement-to-finance",'
        'reason="missing_approval"} 1' in body
    )
    assert "procurement_audit_chain_valid 1" in body
    assert "procurement_audit_chain_entries_total " in body


@pytest.mark.asyncio
async def test_metrics_audit_chain_health_detects_tampering_and_bypasses_auth(
    app_instance: FastAPI,
    seeded_client: AsyncClient,
) -> None:
    """Verify /metrics detects audit-chain tampering and stays scrapable under AUTH_REQUIRED."""
    # Trigger a worker run so worker metrics appear
    run_resp = await seeded_client.post("/api/v1/workers/tasks/audit_chain_integrity_check/run")
    assert run_resp.status_code == 200

    ok_metrics = await seeded_client.get("/metrics")
    assert ok_metrics.status_code == 200
    assert "procurement_audit_chain_valid 1" in ok_metrics.text
    expected_worker_metric = (
        'procurement_worker_runs_total{task="audit_chain_integrity_check",status="success"} 1'
    )
    assert expected_worker_metric in ok_metrics.text

    # Tamper directly with an audit record and confirm health gauge flips to 0
    async with app_instance.state.session_factory() as db:
        first_log = (
            await db.execute(select(AuditLog).order_by(AuditLog.sequence_num.asc()).limit(1))
        ).scalar_one()
        first_log.summary = "TAMPERED_SUMMARY_VALUE"
        await db.commit()

    broken_metrics = await seeded_client.get("/metrics")
    assert broken_metrics.status_code == 200
    assert "procurement_audit_chain_valid 0" in broken_metrics.text

    # Confirm /metrics stays accessible when AUTH_REQUIRED=true
    auth_app = create_app(
        Settings(
            app_env="test",
            database_url="sqlite+aiosqlite:///:memory:",
            auto_seed_demo_data=False,
            auth_required=True,
        )
    )
    await init_db(auth_app.state.engine)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=auth_app), base_url="http://test"
        ) as auth_client:
            resp = await auth_client.get("/metrics")
            assert resp.status_code == 200
            assert "procurement_http_requests_total" in resp.text
    finally:
        await auth_app.state.engine.dispose()
