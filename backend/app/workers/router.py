"""FastAPI router exposing worker schedule inspection and on-demand task triggers."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_app_settings, get_db
from app.core.telemetry import ProcurementTelemetry
from app.workers.celery_app import SCHEDULE_BY_KEY, SCHEDULE_CATALOG
from app.workers.tasks import CELERY_TASKS_BY_KEY, run_worker_task_inline

router = APIRouter(prefix="/workers", tags=["workers"])


class WorkerScheduleRead(BaseModel):
    task_key: str
    celery_task_name: str
    cron_expression: str
    cadence_label: str
    description: str
    enabled: bool = True


class WorkerSchedulesResponse(BaseModel):
    execution_mode: str
    celery_always_eager: bool
    schedules: list[WorkerScheduleRead]


class WorkerRunResponse(BaseModel):
    task_key: str
    celery_task_name: str
    execution_mode: str
    status: str
    duration_ms: float
    executed_at: str
    task_id: str | None = None
    result: dict[str, Any]


@router.get("/schedules", response_model=WorkerSchedulesResponse)
async def list_worker_schedules(
    settings: Settings = Depends(get_app_settings),
) -> WorkerSchedulesResponse:
    """List registered Celery Beat periodic worker schedules and execution mode."""
    return WorkerSchedulesResponse(
        execution_mode=settings.task_execution_mode,
        celery_always_eager=settings.celery_task_always_eager,
        schedules=[
            WorkerScheduleRead(
                task_key=spec.task_key,
                celery_task_name=spec.celery_task_name,
                cron_expression=spec.cron_expression,
                cadence_label=spec.cadence_label,
                description=spec.description,
                enabled=True,
            )
            for spec in SCHEDULE_CATALOG
        ],
    )


@router.post("/tasks/{task_key}/run", response_model=WorkerRunResponse)
async def run_worker_task(
    task_key: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> WorkerRunResponse:
    """Trigger a scheduled worker task immediately (inline/eager or queued via Celery)."""
    spec = SCHEDULE_BY_KEY.get(task_key)
    if spec is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Unknown worker task '{task_key}'. Available tasks: "
                + ", ".join(sorted(SCHEDULE_BY_KEY.keys()))
            ),
        )

    telemetry: ProcurementTelemetry | None = getattr(request.app.state, "metrics", None)
    start = time.perf_counter()

    if settings.task_execution_mode == "celery" and not settings.celery_task_always_eager:
        celery_task = CELERY_TASKS_BY_KEY[task_key]
        async_result = celery_task.delay()
        duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
        if telemetry is not None:
            telemetry.record_worker_run(
                task_key=task_key,
                status="queued",
                duration_seconds=duration_ms / 1000.0,
            )
        return WorkerRunResponse(
            task_key=spec.task_key,
            celery_task_name=spec.celery_task_name,
            execution_mode="celery",
            status="queued",
            duration_ms=duration_ms,
            executed_at=datetime.now(UTC).isoformat(),
            task_id=str(async_result.id),
            result={"queued": True, "celery_task_id": str(async_result.id)},
        )

    result = await run_worker_task_inline(task_key, db, settings, telemetry=telemetry)
    await db.commit()
    duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
    return WorkerRunResponse(
        task_key=spec.task_key,
        celery_task_name=spec.celery_task_name,
        execution_mode="inline",
        status="completed",
        duration_ms=duration_ms,
        executed_at=datetime.now(UTC).isoformat(),
        task_id=None,
        result=result,
    )
