"""Scheduled and on-demand procurement governance worker tasks."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.benchmarks.models import PricingBenchmark
from app.core.config import Settings, get_settings
from app.core.database import create_engine_and_sessionmaker, init_db
from app.core.governance import record_audit_event, verify_audit_chain
from app.core.models import ApprovalRequest, Vendor
from app.core.telemetry import ProcurementTelemetry
from app.purchasing.models import BudgetAccount, PurchaseOrder
from app.renewals.alerts import run_renewal_alert_sweep
from app.renewals.models import RenewalItem
from app.renewals.service import compute_urgency
from app.workers.celery_app import SCHEDULE_BY_KEY, celery_app

TaskRunner = Callable[
    [AsyncSession, Settings, ProcurementTelemetry | None],
    Awaitable[dict[str, Any]],
]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def execute_renewal_window_alerts(
    db: AsyncSession,
    settings: Settings,
    telemetry: ProcurementTelemetry | None = None,
) -> dict[str, Any]:
    """Evaluate 30/60/90-day renewal notice windows and dispatch deduplicated alerts."""
    start = time.perf_counter()
    try:
        items = (
            (await db.execute(select(RenewalItem).order_by(RenewalItem.notice_deadline.asc())))
            .scalars()
            .all()
        )
        vendors = (await db.execute(select(Vendor))).scalars().all()
        vendor_names = {v.id: v.name for v in vendors}

        windows: dict[str, list[dict[str, Any]]] = {
            "overdue": [],
            "within_30_days": [],
            "within_60_days": [],
            "within_90_days": [],
        }
        active_count = 0

        for item in items:
            if item.decision_status in {"renewed", "non_renewing", "notice_approved"}:
                continue
            active_count += 1
            days_left, urgency = compute_urgency(
                item.notice_deadline, item.auto_renew, item.decision_status
            )
            entry = {
                "renewal_id": item.id,
                "vendor_name": vendor_names.get(item.vendor_id, "Vendor"),
                "contract_title": item.contract_title,
                "notice_deadline": item.notice_deadline.isoformat(),
                "days_remaining": days_left,
                "urgency": urgency,
                "current_annual_value": item.current_annual_value,
            }
            if days_left <= 0:
                windows["overdue"].append(entry)
            elif days_left <= 30:
                windows["within_30_days"].append(entry)
            elif days_left <= 60:
                windows["within_60_days"].append(entry)
            elif days_left <= 90:
                windows["within_90_days"].append(entry)

        sweep = await run_renewal_alert_sweep(db, settings, actor="celery-beat")
        result: dict[str, Any] = {
            "task": "renewal_window_alerts",
            "checked_at": _utc_now().isoformat(),
            "active_renewals": active_count,
            "checked_count": sweep["checked_count"],
            "dispatched_count": sweep["dispatched_count"],
            "window_counts": {k: len(v) for k, v in windows.items()},
            "windows": windows,
        }
        if telemetry is not None:
            telemetry.record_worker_run(
                task_key="renewal_window_alerts",
                status="success",
                duration_seconds=time.perf_counter() - start,
            )
        return result
    except Exception:
        if telemetry is not None:
            telemetry.record_worker_run(
                task_key="renewal_window_alerts",
                status="error",
                duration_seconds=time.perf_counter() - start,
            )
        raise


async def execute_budget_variance_po_sla_sweep(
    db: AsyncSession,
    settings: Settings,
    telemetry: ProcurementTelemetry | None = None,
) -> dict[str, Any]:
    """Sweep budget accounts for variance/high utilization and pending PO approvals for SLA."""
    start = time.perf_counter()
    try:
        budgets = (
            (await db.execute(select(BudgetAccount).order_by(BudgetAccount.cost_center_code.asc())))
            .scalars()
            .all()
        )
        budget_alerts: list[dict[str, Any]] = []
        for acct in budgets:
            utilization_pct = (
                round((acct.committed_amount / acct.annual_budget) * 100.0, 2)
                if acct.annual_budget > 0
                else 100.0
            )
            variance_usd = round(acct.annual_budget - acct.committed_amount, 2)
            if utilization_pct >= 85.0 or variance_usd < 0:
                severity = "critical" if variance_usd < 0 or utilization_pct >= 95.0 else "warning"
                budget_alerts.append(
                    {
                        "cost_center_code": acct.cost_center_code,
                        "department": acct.department,
                        "annual_budget": acct.annual_budget,
                        "committed_amount": acct.committed_amount,
                        "remaining_budget": max(0.0, variance_usd),
                        "variance_usd": variance_usd,
                        "utilization_pct": utilization_pct,
                        "severity": severity,
                    }
                )

        pending_approvals = (
            (
                await db.execute(
                    select(ApprovalRequest)
                    .where(
                        ApprovalRequest.status == "pending",
                        ApprovalRequest.entity_type == "purchase_order",
                    )
                    .order_by(ApprovalRequest.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        po_map: dict[str, PurchaseOrder] = {}
        if pending_approvals:
            po_ids = [a.entity_id for a in pending_approvals]
            pos = (
                (await db.execute(select(PurchaseOrder).where(PurchaseOrder.id.in_(po_ids))))
                .scalars()
                .all()
            )
            po_map = {p.id: p for p in pos}

        now = _utc_now()
        sla_hours = max(1, settings.po_approval_sla_hours)
        sla_breaches: list[dict[str, Any]] = []
        pending_items: list[dict[str, Any]] = []

        for req in pending_approvals:
            age_hours = round((now - _ensure_utc(req.created_at)).total_seconds() / 3600.0, 2)
            po = po_map.get(req.entity_id)
            item_info = {
                "approval_id": req.id,
                "po_id": req.entity_id,
                "po_number": po.po_number if po else req.payload_json.get("po_number", ""),
                "required_role": req.required_role,
                "amount_impact": req.amount_impact,
                "age_hours": age_hours,
                "sla_hours": sla_hours,
                "sla_breached": age_hours >= sla_hours,
            }
            pending_items.append(item_info)
            if age_hours >= sla_hours:
                sla_breaches.append(item_info)

        await record_audit_event(
            db,
            actor="celery-beat",
            action="worker.budget_po_sla_sweep",
            entity_type="worker",
            entity_id="budget_variance_po_sla_sweep",
            summary=(
                f"Budget & PO SLA sweep completed: {len(budget_alerts)} budget alerts, "
                f"{len(pending_items)} pending PO approvals ({len(sla_breaches)} SLA breached)."
            ),
            metadata={
                "budgets_checked": len(budgets),
                "budget_alerts_count": len(budget_alerts),
                "pending_po_approvals_count": len(pending_items),
                "sla_breaches_count": len(sla_breaches),
            },
        )

        result: dict[str, Any] = {
            "task": "budget_variance_po_sla_sweep",
            "checked_at": now.isoformat(),
            "budgets_checked": len(budgets),
            "budget_alerts_count": len(budget_alerts),
            "budget_alerts": budget_alerts,
            "pending_po_approvals_count": len(pending_items),
            "sla_breaches_count": len(sla_breaches),
            "sla_threshold_hours": sla_hours,
            "sla_breaches": sla_breaches,
        }
        if telemetry is not None:
            telemetry.record_worker_run(
                task_key="budget_variance_po_sla_sweep",
                status="success",
                duration_seconds=time.perf_counter() - start,
            )
        return result
    except Exception:
        if telemetry is not None:
            telemetry.record_worker_run(
                task_key="budget_variance_po_sla_sweep",
                status="error",
                duration_seconds=time.perf_counter() - start,
            )
        raise


async def execute_sku_benchmark_staleness_check(
    db: AsyncSession,
    settings: Settings,
    telemetry: ProcurementTelemetry | None = None,
) -> dict[str, Any]:
    """Identify pricing benchmarks exceeding staleness threshold or prior effective year."""
    start = time.perf_counter()
    try:
        rows = (
            (await db.execute(select(PricingBenchmark).order_by(PricingBenchmark.sku_code.asc())))
            .scalars()
            .all()
        )
        now = _utc_now()
        stale_days = max(1, settings.benchmark_stale_days)
        cutoff = now - timedelta(days=stale_days)
        current_year = now.year

        stale_records: list[dict[str, Any]] = []
        stale_sku_set: set[str] = set()
        for row in rows:
            created = _ensure_utc(row.created_at)
            age_days = max(0, int((now - created).total_seconds() // 86400))
            is_stale = created < cutoff or row.effective_year < current_year
            if is_stale:
                stale_sku_set.add(row.sku_code)
                stale_records.append(
                    {
                        "benchmark_id": row.id,
                        "sku_code": row.sku_code,
                        "sku_name": row.sku_name,
                        "effective_year": row.effective_year,
                        "age_days": age_days,
                        "quoted_unit_price": row.quoted_unit_price,
                    }
                )

        await record_audit_event(
            db,
            actor="celery-beat",
            action="worker.sku_benchmark_staleness_check",
            entity_type="worker",
            entity_id="sku_benchmark_staleness_check",
            summary=(
                f"SKU benchmark staleness check inspected {len(rows)} records; "
                f"found {len(stale_records)} stale entries across {len(stale_sku_set)} SKUs."
            ),
            metadata={
                "total_benchmarks": len(rows),
                "stale_count": len(stale_records),
                "stale_skus": sorted(stale_sku_set),
                "stale_threshold_days": stale_days,
            },
        )

        result: dict[str, Any] = {
            "task": "sku_benchmark_staleness_check",
            "checked_at": now.isoformat(),
            "total_benchmarks": len(rows),
            "stale_threshold_days": stale_days,
            "stale_count": len(stale_records),
            "stale_skus": sorted(stale_sku_set),
            "stale_records": stale_records,
        }
        if telemetry is not None:
            telemetry.record_worker_run(
                task_key="sku_benchmark_staleness_check",
                status="success",
                duration_seconds=time.perf_counter() - start,
            )
        return result
    except Exception:
        if telemetry is not None:
            telemetry.record_worker_run(
                task_key="sku_benchmark_staleness_check",
                status="error",
                duration_seconds=time.perf_counter() - start,
            )
        raise


async def execute_audit_chain_integrity_check(
    db: AsyncSession,
    settings: Settings,
    telemetry: ProcurementTelemetry | None = None,
) -> dict[str, Any]:
    """Verify SHA-256 audit-chain continuity and refresh Prometheus audit health gauges."""
    _ = settings
    start = time.perf_counter()
    try:
        verification = await verify_audit_chain(db)
        if telemetry is not None:
            telemetry.set_audit_chain_health(
                valid=bool(verification["valid"]),
                total_entries=int(verification["total_entries"]),
            )
            telemetry.record_worker_run(
                task_key="audit_chain_integrity_check",
                status="success",
                duration_seconds=time.perf_counter() - start,
            )
        return {
            "task": "audit_chain_integrity_check",
            "checked_at": _utc_now().isoformat(),
            **verification,
        }
    except Exception:
        if telemetry is not None:
            telemetry.record_worker_run(
                task_key="audit_chain_integrity_check",
                status="error",
                duration_seconds=time.perf_counter() - start,
            )
        raise


TASK_RUNNERS: dict[str, TaskRunner] = {
    "renewal_window_alerts": execute_renewal_window_alerts,
    "budget_variance_po_sla_sweep": execute_budget_variance_po_sla_sweep,
    "sku_benchmark_staleness_check": execute_sku_benchmark_staleness_check,
    "audit_chain_integrity_check": execute_audit_chain_integrity_check,
}


async def run_worker_task_inline(
    task_key: str,
    db: AsyncSession,
    settings: Settings,
    telemetry: ProcurementTelemetry | None = None,
) -> dict[str, Any]:
    """Execute a registered periodic worker task inline against an active AsyncSession."""
    runner = TASK_RUNNERS.get(task_key)
    if runner is None:
        raise KeyError(f"Unknown worker task key: {task_key}")
    return await runner(db, settings, telemetry)


def _run_standalone_task(task_key: str, database_url: str | None = None) -> dict[str, Any]:
    """Run an async worker task inside a Celery worker process with its own DB session."""
    base_settings = get_settings()
    cfg = (
        base_settings.model_copy(update={"database_url": database_url})
        if database_url
        else base_settings
    )

    async def _runner() -> dict[str, Any]:
        engine, session_factory = create_engine_and_sessionmaker(cfg.database_url)
        try:
            await init_db(engine)
            async with session_factory() as db:
                output = await run_worker_task_inline(task_key, db, cfg)
                await db.commit()
                return output
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


@celery_app.task(name=SCHEDULE_BY_KEY["renewal_window_alerts"].celery_task_name)
def renewal_window_alerts_task(database_url: str | None = None) -> dict[str, Any]:
    """Celery task wrapper for 30/60/90-day renewal alert sweep."""
    return _run_standalone_task("renewal_window_alerts", database_url=database_url)


@celery_app.task(name=SCHEDULE_BY_KEY["budget_variance_po_sla_sweep"].celery_task_name)
def budget_variance_po_sla_sweep_task(database_url: str | None = None) -> dict[str, Any]:
    """Celery task wrapper for budget variance and PO approval SLA sweep."""
    return _run_standalone_task("budget_variance_po_sla_sweep", database_url=database_url)


@celery_app.task(name=SCHEDULE_BY_KEY["sku_benchmark_staleness_check"].celery_task_name)
def sku_benchmark_staleness_check_task(database_url: str | None = None) -> dict[str, Any]:
    """Celery task wrapper for SKU pricing benchmark staleness check."""
    return _run_standalone_task("sku_benchmark_staleness_check", database_url=database_url)


@celery_app.task(name=SCHEDULE_BY_KEY["audit_chain_integrity_check"].celery_task_name)
def audit_chain_integrity_check_task(database_url: str | None = None) -> dict[str, Any]:
    """Celery task wrapper for SHA-256 audit-chain integrity verification."""
    return _run_standalone_task("audit_chain_integrity_check", database_url=database_url)


CELERY_TASKS_BY_KEY: dict[str, Any] = {
    "renewal_window_alerts": renewal_window_alerts_task,
    "budget_variance_po_sla_sweep": budget_variance_po_sla_sweep_task,
    "sku_benchmark_staleness_check": sku_benchmark_staleness_check_task,
    "audit_chain_integrity_check": audit_chain_integrity_check_task,
}
