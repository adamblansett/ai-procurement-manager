"""FastAPI router for signed Phase 3 PO handoff dispatch and contract inspection."""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_app_settings, get_db
from app.core.telemetry import ProcurementTelemetry
from app.handoffs.finance_po import (
    FinancePOHandoffDispatcher,
    FinancePOHandoffLedger,
    HandoffDeliveryError,
    HandoffHITLGateError,
    HandoffSchemaError,
    SSRFValidationError,
    load_po_handoff_schema,
)

router = APIRouter(prefix="/handoffs", tags=["handoffs"])


class HITLApprovalOverride(BaseModel):
    approver_id: str = Field(min_length=2)
    approver_role: str = Field(min_length=2)
    approved_at: str = Field(min_length=10)
    ticket_id: str = Field(min_length=3)
    rationale: str | None = None


class FinancePOHandoffDispatchRequest(BaseModel):
    po_id: str = Field(min_length=1)
    target_url: str | None = None
    delivery_id: str | None = Field(default=None, min_length=8, max_length=128)
    correlation_id: str | None = Field(default=None, min_length=4, max_length=128)
    dry_run: bool = True
    approval: HITLApprovalOverride | None = None


class FinancePOHandoffDispatchResponse(BaseModel):
    status: str
    dry_run: bool
    schema_valid: bool
    idempotent_replay: bool
    po_id: str
    po_number: str
    delivery_id: str
    correlation_id: str
    target_url: str | None
    payload_sha256: str
    headers: dict[str, str]
    event: dict[str, Any]
    remote_status_code: int | None = None
    remote_response: Any = None


@router.get("/finance-po/contract")
async def get_finance_po_contract() -> dict[str, Any]:
    """Return the canonical Phase 3 `procurement_po_approved.v1.json` JSON Schema contract."""
    return load_po_handoff_schema()


@router.post("/finance-po/dispatch", response_model=FinancePOHandoffDispatchResponse)
async def dispatch_finance_po_handoff(
    payload: FinancePOHandoffDispatchRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> FinancePOHandoffDispatchResponse:
    """Preview (dry-run) or dispatch a signed PO approval event to `ai-finance-ops`."""
    telemetry: ProcurementTelemetry | None = getattr(request.app.state, "metrics", None)
    ledger: FinancePOHandoffLedger | None = getattr(request.app.state, "handoff_ledger", None)
    if ledger is None:
        ledger = FinancePOHandoffLedger()
        request.app.state.handoff_ledger = ledger
    transport: httpx.AsyncBaseTransport | None = getattr(
        request.app.state, "handoff_http_transport", None
    )

    dispatcher = FinancePOHandoffDispatcher(
        settings,
        telemetry=telemetry,
        ledger=ledger,
        transport=transport,
    )

    try:
        result = await dispatcher.dispatch_po_handoff(
            db,
            po_id=payload.po_id,
            target_url=payload.target_url,
            delivery_id=payload.delivery_id,
            correlation_id=payload.correlation_id,
            dry_run=payload.dry_run,
            approval_override=(
                payload.approval.model_dump(exclude_none=True)
                if payload.approval is not None
                else None
            ),
        )
        await db.commit()
        return FinancePOHandoffDispatchResponse(**result)
    except HandoffHITLGateError as exc:
        await db.commit()
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    except SSRFValidationError as exc:
        await db.commit()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HandoffSchemaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HandoffDeliveryError as exc:
        await db.commit()
        raise HTTPException(status_code=502, detail=str(exc)) from exc
