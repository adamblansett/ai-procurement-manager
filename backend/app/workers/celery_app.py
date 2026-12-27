"""Celery application configuration and Beat periodic schedule definitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from celery import Celery
from celery.schedules import crontab

from app.core.config import Settings, get_settings


@dataclass(frozen=True)
class WorkerScheduleSpec:
    """Metadata describing a periodic procurement governance worker task."""

    task_key: str
    celery_task_name: str
    cron_expression: str
    cadence_label: str
    description: str
    crontab_kwargs: dict[str, Any]


SCHEDULE_CATALOG: tuple[WorkerScheduleSpec, ...] = (
    WorkerScheduleSpec(
        task_key="renewal_window_alerts",
        celery_task_name="procurement.renewal_window_alerts",
        cron_expression="0 8 * * *",
        cadence_label="Daily at 08:00 UTC",
        description=(
            "Evaluates 30/60/90-day vendor contract renewal notice windows and dispatches "
            "deduplicated renewal alerts."
        ),
        crontab_kwargs={"minute": 0, "hour": 8},
    ),
    WorkerScheduleSpec(
        task_key="budget_variance_po_sla_sweep",
        celery_task_name="procurement.budget_variance_po_sla_sweep",
        cron_expression="0 */4 * * *",
        cadence_label="Every 4 hours",
        description=(
            "Sweeps cost-center budgets for high utilization or over-budget variance and flags "
            "pending purchase-order HITL approvals exceeding SLA."
        ),
        crontab_kwargs={"minute": 0, "hour": "*/4"},
    ),
    WorkerScheduleSpec(
        task_key="sku_benchmark_staleness_check",
        celery_task_name="procurement.sku_benchmark_staleness_check",
        cron_expression="0 7 * * 1",
        cadence_label="Weekly Monday at 07:00 UTC",
        description=(
            "Scans SKU pricing benchmarks to detect stale rate cards requiring fresh market "
            "re-benchmarking."
        ),
        crontab_kwargs={"minute": 0, "hour": 7, "day_of_week": "mon"},
    ),
    WorkerScheduleSpec(
        task_key="audit_chain_integrity_check",
        celery_task_name="procurement.audit_chain_integrity_check",
        cron_expression="15 * * * *",
        cadence_label="Hourly at :15 UTC",
        description=(
            "Recomputes SHA-256 hash-chain continuity across the entire audit_logs ledger and "
            "updates Prometheus audit health gauges."
        ),
        crontab_kwargs={"minute": 15},
    ),
)

SCHEDULE_BY_KEY: dict[str, WorkerScheduleSpec] = {spec.task_key: spec for spec in SCHEDULE_CATALOG}


def build_beat_schedule() -> dict[str, dict[str, Any]]:
    """Build Celery Beat schedule dictionary from the canonical schedule catalog."""
    return {
        spec.task_key: {
            "task": spec.celery_task_name,
            "schedule": crontab(**spec.crontab_kwargs),
            "options": {"expires": 3600},
        }
        for spec in SCHEDULE_CATALOG
    }


def create_celery_app(settings_override: Settings | None = None) -> Celery:
    """Create and configure the Celery application for worker and Beat execution."""
    cfg = settings_override or get_settings()
    app = Celery(
        "ai_procurement_manager",
        broker=cfg.celery_broker_url,
        backend=cfg.celery_result_backend,
        include=["app.workers.tasks"],
    )
    eager = cfg.celery_task_always_eager or cfg.task_execution_mode == "inline"
    app.conf.update(
        task_always_eager=eager,
        task_eager_propagates=True,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        broker_connection_retry_on_startup=True,
        beat_schedule=build_beat_schedule(),
    )
    return app


celery_app = create_celery_app()
