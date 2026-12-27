"""Signed Phase 3 inter-agent PO handoff emitter to ai-finance-ops / ai-workforce-platform."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import socket
import threading
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from jsonschema import Draft202012Validator, FormatChecker
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.governance import record_audit_event
from app.core.models import ApprovalRequest, Vendor
from app.core.telemetry import ProcurementTelemetry
from app.purchasing.models import PurchaseOrder

SIGNATURE_HEADER = "X-Workforce-Signature"
TIMESTAMP_HEADER = "X-Workforce-Timestamp"
DELIVERY_ID_HEADER = "X-Delivery-ID"
CORRELATION_ID_HEADER = "X-Correlation-ID"
SIGNATURE_PREFIX = "v1="
DEFAULT_REPLAY_WINDOW_SECONDS = 300
PO_HITL_THRESHOLD_USD = 10_000.0

ALLOWED_HIGH_VALUE_APPROVER_ROLES: frozenset[str] = frozenset(
    {"cfo", "vp_finance", "finance_director", "admin"}
)
VALID_CURRENCIES: frozenset[str] = frozenset({"USD", "EUR", "GBP"})
_CONTRACT_PO_NUMBER_RE = re.compile(r"^PO-[0-9]{4,10}$")

_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)


class HandoffError(Exception):
    """Base error for Phase 3 inter-agent handoff processing."""


class SignatureVerificationError(HandoffError):
    """Raised when an HMAC-SHA256 handoff signature is missing, expired, or invalid."""


class SSRFValidationError(HandoffError):
    """Raised when an outbound handoff target URL violates SSRF safety controls."""


class HandoffSchemaError(HandoffError):
    """Raised when an outgoing PO handoff event fails canonical JSON Schema validation."""


class HandoffHITLGateError(HandoffError):
    """Raised when a high-value PO (>= $10,000) requires HITL approval before handoff (HTTP 409)."""

    def __init__(self, detail: dict[str, Any]) -> None:
        super().__init__(str(detail.get("reason", "HITL approval required")))
        self.detail = detail


class HandoffDeliveryError(HandoffError):
    """Raised when an outbound HTTP delivery to ai-finance-ops fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _repo_contract_path() -> Path:
    return Path(__file__).resolve().parents[3] / "contracts" / "procurement_po_approved.v1.json"


def _packaged_contract_path() -> Path:
    return Path(__file__).resolve().parent / "schemas" / "procurement_po_approved.v1.json"


@lru_cache(maxsize=1)
def load_po_handoff_schema() -> dict[str, Any]:
    """Load canonical `procurement_po_approved.v1.json` schema from repo root or package copy."""
    for candidate in (_repo_contract_path(), _packaged_contract_path()):
        if candidate.is_file():
            schema: dict[str, Any] = json.loads(candidate.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
            return schema
    raise FileNotFoundError("Canonical procurement_po_approved.v1.json contract schema not found.")


@lru_cache(maxsize=1)
def _po_schema_validator() -> Draft202012Validator:
    return Draft202012Validator(load_po_handoff_schema(), format_checker=FormatChecker())


def validate_po_handoff_envelope(envelope: dict[str, Any]) -> list[str]:
    """Validate an event envelope against `procurement_po_approved.v1.json`."""
    validator = _po_schema_validator()
    errors = sorted(validator.iter_errors(envelope), key=lambda err: list(err.path))
    return [
        f"{'.'.join(str(part) for part in err.path) or '<root>'}: {err.message}" for err in errors
    ]


def _compute_hmac_digest(raw_body: bytes, secret: str, timestamp: int) -> str:
    if not secret:
        raise ValueError("Handoff signing secret must not be empty.")
    signing_input = f"{timestamp}.".encode() + raw_body
    return hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()


def sign_handoff_payload(
    raw_body: bytes,
    secret: str,
    timestamp: int | None = None,
) -> tuple[str, str]:
    """Sign raw UTF-8 JSON bytes using canonical `{timestamp}.{raw_body}` HMAC-SHA256."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    digest = _compute_hmac_digest(raw_body, secret, ts)
    return str(ts), f"{SIGNATURE_PREFIX}{digest}"


def build_signed_headers(
    raw_body: bytes,
    secret: str,
    *,
    delivery_id: str,
    correlation_id: str,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Build canonical signed HTTP headers for `ai-workforce-platform` / `ai-finance-ops`."""
    ts_header, sig_header = sign_handoff_payload(raw_body, secret, timestamp=timestamp)
    return {
        TIMESTAMP_HEADER: ts_header,
        SIGNATURE_HEADER: sig_header,
        DELIVERY_ID_HEADER: delivery_id,
        CORRELATION_ID_HEADER: correlation_id,
        "Content-Type": "application/json",
    }


def verify_handoff_signature(
    raw_body: bytes,
    secret: str,
    timestamp_header: str | None,
    signature_header: str | None,
    *,
    now: int | None = None,
    max_age_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
) -> int:
    """Verify timestamp-bound HMAC-SHA256 signature with constant-time digest comparison."""
    if not timestamp_header or not signature_header:
        raise SignatureVerificationError(
            f"Missing required headers: {TIMESTAMP_HEADER} and {SIGNATURE_HEADER}."
        )
    try:
        ts = int(timestamp_header.strip())
    except ValueError as exc:
        raise SignatureVerificationError(
            f"Invalid UNIX timestamp in {TIMESTAMP_HEADER}: {timestamp_header!r}"
        ) from exc

    current_ts = int(time.time()) if now is None else int(now)
    drift = abs(current_ts - ts)
    if drift > max_age_seconds:
        raise SignatureVerificationError(
            f"Timestamp {ts} falls outside the {max_age_seconds}s replay window (drift={drift}s)."
        )

    sig_value = signature_header.strip()
    if not sig_value.startswith(SIGNATURE_PREFIX):
        raise SignatureVerificationError(
            f"Signature header must start with {SIGNATURE_PREFIX!r}."
        )

    provided_digest = sig_value[len(SIGNATURE_PREFIX) :]
    expected_digest = _compute_hmac_digest(raw_body, secret, ts)
    if not hmac.compare_digest(provided_digest, expected_digest):
        raise SignatureVerificationError("HMAC-SHA256 signature mismatch.")
    return ts


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_disallowed_ip(ip_obj.ipv4_mapped)
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_handoff_target_url(
    url: str,
    *,
    allow_private_networks: bool = False,
) -> str:
    """Validate an outbound handoff URL against SSRF, scheme abuse, and private/metadata IPs."""
    candidate = url.strip()
    if not candidate:
        raise SSRFValidationError("Target handoff URL must not be empty.")

    parsed = urlparse(candidate)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise SSRFValidationError(
            f"Unsupported URL scheme '{scheme or '<empty>'}'; only http and https are allowed."
        )
    if parsed.username or parsed.password:
        raise SSRFValidationError("Target URL must not contain embedded user credentials.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SSRFValidationError("Target URL must specify a valid hostname.")

    if not allow_private_networks:
        if (
            hostname in _BLOCKED_HOSTNAMES
            or hostname.endswith(".localhost")
            or hostname.endswith(".local")
        ):
            raise SSRFValidationError(
                f"Target hostname '{hostname}' is blocked by SSRF policy."
            )

        # Check raw IP literals (IPv4 or IPv6)
        try:
            ip_obj = ipaddress.ip_address(hostname)
        except ValueError:
            ip_obj = None

        if ip_obj is not None:
            if _is_disallowed_ip(ip_obj):
                raise SSRFValidationError(
                    f"Target IP address '{ip_obj}' is non-global and blocked by SSRF policy."
                )
        else:
            # Resolve hostname if DNS is reachable and block any non-global address.
            try:
                port = parsed.port or (443 if scheme == "https" else 80)
                addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            except OSError:
                addr_infos = []

            for info in addr_infos:
                resolved_ip_raw = str(info[4][0]).split("%", 1)[0]
                try:
                    resolved_ip = ipaddress.ip_address(resolved_ip_raw)
                except ValueError:
                    continue
                if _is_disallowed_ip(resolved_ip):
                    raise SSRFValidationError(
                        f"Target hostname '{hostname}' resolved to disallowed IP '{resolved_ip}'."
                    )

    return candidate


def normalize_contract_po_number(po_number: str) -> str:
    """Normalize a PO identifier to satisfy the canonical `^PO-[0-9]{4,10}$` contract pattern."""
    cleaned = po_number.strip().upper()
    if _CONTRACT_PO_NUMBER_RE.fullmatch(cleaned):
        return cleaned
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) < 4:
        fallback_digits = str(int(hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8], 16))
        digits = (digits + fallback_digits)[:8]
    return f"PO-{digits[:10]}"


def map_payment_terms(payment_terms_days: int) -> str:
    """Map numeric vendor payment terms days into the canonical contract enum."""
    if payment_terms_days <= 15:
        return "NET15"
    if payment_terms_days <= 30:
        return "NET30"
    if payment_terms_days <= 45:
        return "NET45"
    return "NET60"


def _utc_iso(dt: datetime | None = None) -> str:
    value = dt or datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def derive_idempotent_delivery_id(po_id: str, correlation_id: str) -> str:
    """Compute a deterministic idempotency key for a PO handoff delivery."""
    digest = hashlib.sha256(f"{po_id}:{correlation_id}".encode()).hexdigest()[:16]
    return f"dlv-po-{digest}"


class FinancePOHandoffLedger:
    """Thread-safe idempotency ledger preventing duplicate live PO dispatches."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_delivery_id: dict[str, dict[str, Any]] = {}

    def get(self, delivery_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._by_delivery_id.get(delivery_id)
            return dict(entry) if entry is not None else None

    def put(self, delivery_id: str, record: dict[str, Any]) -> None:
        with self._lock:
            self._by_delivery_id[delivery_id] = dict(record)


def build_po_handoff_envelope(
    *,
    po: PurchaseOrder,
    vendor: Vendor,
    delivery_id: str,
    correlation_id: str,
    approval_record: ApprovalRequest | None = None,
    approval_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a canonical `procurement.po.approved.v1` event envelope from domain models."""
    normalized_po_number = normalize_contract_po_number(po.po_number)
    currency = po.currency.upper() if po.currency.upper() in VALID_CURRENCIES else "USD"
    payment_terms = map_payment_terms(vendor.payment_terms_days)

    contract_lines: list[dict[str, Any]] = []
    for idx, item in enumerate(po.line_items_json or []):
        sku = str(item.get("sku_code") or item.get("sku") or f"SKU-{idx + 1}").strip()
        desc = str(item.get("description") or f"Line item {idx + 1}").strip()
        qty = max(1, int(item.get("quantity", 1)))
        unit_price = float(item.get("unit_price", item.get("unit_price_usd", 0.0)))
        if unit_price <= 0:
            unit_price = round(max(0.01, po.total_amount / qty), 2)
        contract_lines.append(
            {
                "sku": sku,
                "description": desc,
                "quantity": qty,
                "unit_price_usd": round(unit_price, 2),
            }
        )

    if not contract_lines:
        contract_lines.append(
            {
                "sku": "PROC-LINE-1",
                "description": f"Purchase Order {normalized_po_number}",
                "quantity": 1,
                "unit_price_usd": round(max(0.01, po.total_amount), 2),
            }
        )

    approval_block: dict[str, Any] | None = None
    if approval_override is not None:
        approval_block = {
            "approver_id": str(approval_override["approver_id"]).strip(),
            "approver_role": str(approval_override["approver_role"]).strip(),
            "approved_at": str(approval_override["approved_at"]).strip(),
            "ticket_id": str(approval_override["ticket_id"]).strip(),
        }
        if approval_override.get("rationale"):
            approval_block["rationale"] = str(approval_override["rationale"]).strip()
    elif (
        approval_record is not None
        and approval_record.status == "approved"
        and approval_record.decided_by
    ):
        # Map senior finance approval to canonical CFO role expected by ai-workforce-platform
        mapped_role = (
            "cfo"
            if approval_record.required_role.lower() in ALLOWED_HIGH_VALUE_APPROVER_ROLES
            else approval_record.required_role
        )
        notes = approval_record.decision_notes.strip()
        rationale = (
            f"{notes} (internal role: {approval_record.required_role})"
            if notes
            else (
                "Approved in AI Procurement Manager "
                f"(internal role: {approval_record.required_role})"
            )
        )
        approval_block = {
            "approver_id": approval_record.decided_by,
            "approver_role": mapped_role,
            "approved_at": _utc_iso(approval_record.decided_at),
            "ticket_id": f"APR-{approval_record.id[:8].upper()}",
            "rationale": rationale,
        }

    envelope: dict[str, Any] = {
        "schema_version": "1.0",
        "event_type": "procurement.po.approved.v1",
        "delivery_id": delivery_id,
        "correlation_id": correlation_id,
        "source_agent": "ai-procurement-manager",
        "target_agent": "ai-finance-ops",
        "occurred_at": _utc_iso(),
        "approval": approval_block,
        "payload": {
            "po_number": normalized_po_number,
            "vendor_id": vendor.id,
            "vendor_name": vendor.name,
            "cost_center": po.cost_center_code,
            "currency": currency,
            "amount_usd": round(po.total_amount, 2),
            "requester_id": po.requester_name,
            "payment_terms": payment_terms,
            "three_way_match_ready": po.validation_status == "pass" and po.quote_id is not None,
            "line_items": contract_lines,
        },
    }
    return envelope


class FinancePOHandoffDispatcher:
    """Validates, HITL-gates, signs, and dispatches PO handoffs to `ai-finance-ops`."""

    def __init__(
        self,
        settings: Settings,
        *,
        telemetry: ProcurementTelemetry | None = None,
        ledger: FinancePOHandoffLedger | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.telemetry = telemetry
        self.ledger = ledger or FinancePOHandoffLedger()
        self.transport = transport

    def _record_handoff_metric(self, *, outcome: str, dry_run: bool) -> None:
        if self.telemetry is not None:
            self.telemetry.record_po_handoff(
                outcome=outcome,
                mode="dry_run" if dry_run else "live",
            )

    def _record_hitl_metric(self, *, reason: str) -> None:
        if self.telemetry is not None:
            self.telemetry.record_hitl_gate_block(
                workflow="procurement-to-finance",
                reason=reason,
            )

    async def dispatch_po_handoff(
        self,
        db: AsyncSession,
        *,
        po_id: str,
        target_url: str | None = None,
        delivery_id: str | None = None,
        correlation_id: str | None = None,
        dry_run: bool = True,
        approval_override: dict[str, Any] | None = None,
        timestamp: int | None = None,
    ) -> dict[str, Any]:
        """Validate, HITL-gate, sign, and optionally transmit an approved PO handoff event."""
        po = await db.get(PurchaseOrder, po_id)
        if po is None:
            raise LookupError(f"Purchase order '{po_id}' not found.")

        vendor = await db.get(Vendor, po.vendor_id)
        if vendor is None:
            raise LookupError(f"Vendor '{po.vendor_id}' for PO '{po.po_number}' not found.")

        if po.validation_status == "fail" or po.status == "blocked":
            raise ValueError(
                f"Purchase order '{po.po_number}' has blocking validation failures and "
                "cannot be dispatched to finance."
            )

        approval_record: ApprovalRequest | None = None
        if po.approval_request_id:
            approval_record = await db.get(ApprovalRequest, po.approval_request_id)
        if approval_record is None:
            res = await db.execute(
                select(ApprovalRequest)
                .where(
                    ApprovalRequest.entity_type == "purchase_order",
                    ApprovalRequest.entity_id == po.id,
                )
                .order_by(ApprovalRequest.created_at.desc())
                .limit(1)
            )
            approval_record = res.scalar_one_or_none()

        normalized_po_number = normalize_contract_po_number(po.po_number)
        resolved_correlation_id = (correlation_id or f"corr-{normalized_po_number}").strip()
        resolved_delivery_id = (
            delivery_id.strip()
            if delivery_id and delivery_id.strip()
            else derive_idempotent_delivery_id(po.id, resolved_correlation_id)
        )

        # Idempotent replay check for live dispatches
        if not dry_run:
            existing = self.ledger.get(resolved_delivery_id)
            if existing is not None:
                self._record_handoff_metric(outcome="idempotent_replay", dry_run=False)
                await record_audit_event(
                    db,
                    actor="finance-po-dispatcher",
                    action="handoff.finance_po.replayed",
                    entity_type="purchase_order",
                    entity_id=po.id,
                    summary=(
                        f"Idempotent replay skipped duplicate dispatch for PO {po.po_number} "
                        f"(delivery_id={resolved_delivery_id})."
                    ),
                    metadata={
                        "delivery_id": resolved_delivery_id,
                        "correlation_id": resolved_correlation_id,
                    },
                )
                return {**existing, "idempotent_replay": True}

        envelope = build_po_handoff_envelope(
            po=po,
            vendor=vendor,
            delivery_id=resolved_delivery_id,
            correlation_id=resolved_correlation_id,
            approval_record=approval_record,
            approval_override=approval_override,
        )

        # 1. Enforce HTTP 409 HITL gating for high-value POs (>= $10,000)
        amount_usd = float(envelope["payload"]["amount_usd"])
        approval_obj: dict[str, Any] | None = envelope.get("approval")
        if amount_usd >= PO_HITL_THRESHOLD_USD:
            gate_reason_code: str | None = None
            gate_reason_msg = ""
            if approval_obj is None:
                gate_reason_code = "missing_approval"
                gate_reason_msg = (
                    f"Purchase order {po.po_number} totaling ${amount_usd:,.2f} meets or exceeds "
                    f"the ${PO_HITL_THRESHOLD_USD:,.2f} autonomous limit and requires HITL "
                    "finance approval before dispatch to ai-finance-ops."
                )
            elif (
                approval_obj["approver_id"].strip().lower()
                == po.requester_name.strip().lower()
            ):
                gate_reason_code = "sod_violation"
                gate_reason_msg = (
                    f"Separation of duties violation: approver '{approval_obj['approver_id']}' "
                    f"cannot match PO requester '{po.requester_name}'."
                )
            elif approval_obj["approver_role"].strip().lower() not in (
                ALLOWED_HIGH_VALUE_APPROVER_ROLES
            ):
                gate_reason_code = "insufficient_role"
                gate_reason_msg = (
                    f"Approver role '{approval_obj['approver_role']}' is insufficient for "
                    f"POs >= ${PO_HITL_THRESHOLD_USD:,.2f}; requires CFO/VP Finance approval."
                )

            if gate_reason_code is not None:
                self._record_hitl_metric(reason=gate_reason_code)
                self._record_handoff_metric(outcome="hitl_gated", dry_run=dry_run)
                await record_audit_event(
                    db,
                    actor="finance-po-dispatcher",
                    action="handoff.finance_po.hitl_blocked",
                    entity_type="purchase_order",
                    entity_id=po.id,
                    summary=gate_reason_msg,
                    metadata={
                        "po_number": po.po_number,
                        "amount_usd": amount_usd,
                        "threshold_usd": PO_HITL_THRESHOLD_USD,
                        "delivery_id": resolved_delivery_id,
                        "correlation_id": resolved_correlation_id,
                        "reason_code": gate_reason_code,
                    },
                )
                raise HandoffHITLGateError(
                    {
                        "error": "hitl_approval_required",
                        "policy_rule": "PO_AMOUNT_GTE_10000_APPROVAL_REQUIRED",
                        "reason_code": gate_reason_code,
                        "po_id": po.id,
                        "po_number": po.po_number,
                        "amount_usd": amount_usd,
                        "threshold_usd": PO_HITL_THRESHOLD_USD,
                        "required_role": "cfo",
                        "delivery_id": resolved_delivery_id,
                        "correlation_id": resolved_correlation_id,
                        "reason": gate_reason_msg,
                    }
                )

        # 2. Validate against canonical procurement_po_approved.v1.json JSON Schema
        schema_errors = validate_po_handoff_envelope(envelope)
        if schema_errors:
            self._record_handoff_metric(outcome="schema_error", dry_run=dry_run)
            raise HandoffSchemaError(
                "PO handoff envelope failed canonical schema validation: "
                + "; ".join(schema_errors)
            )

        # 3. Resolve & validate target URL against SSRF policy
        raw_target = (
            target_url.strip()
            if target_url is not None and target_url.strip()
            else self.settings.finance_ops_handoff_url.strip()
        )
        validated_url: str | None = None
        if raw_target:
            try:
                validated_url = validate_handoff_target_url(
                    raw_target,
                    allow_private_networks=self.settings.handoff_allow_private_networks,
                )
            except SSRFValidationError:
                self._record_handoff_metric(outcome="ssrf_blocked", dry_run=dry_run)
                await record_audit_event(
                    db,
                    actor="finance-po-dispatcher",
                    action="handoff.finance_po.ssrf_blocked",
                    entity_type="purchase_order",
                    entity_id=po.id,
                    summary=f"Blocked unsafe PO handoff target URL for {po.po_number}.",
                    metadata={
                        "target_url": raw_target,
                        "delivery_id": resolved_delivery_id,
                    },
                )
                raise
        elif not dry_run:
            raise SSRFValidationError(
                "Target URL is required for live dispatch (set target_url or "
                "FINANCE_OPS_HANDOFF_URL)."
            )

        # 4. Canonical JSON serialization + timestamp-bound HMAC-SHA256 signing
        raw_body = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        payload_sha256 = hashlib.sha256(raw_body).hexdigest()
        signed_headers = build_signed_headers(
            raw_body,
            self.settings.workforce_handoff_signing_secret,
            delivery_id=resolved_delivery_id,
            correlation_id=resolved_correlation_id,
            timestamp=timestamp,
        )

        if dry_run:
            self._record_handoff_metric(outcome="dry_run", dry_run=True)
            await record_audit_event(
                db,
                actor="finance-po-dispatcher",
                action="handoff.finance_po.dry_run",
                entity_type="purchase_order",
                entity_id=po.id,
                summary=(
                    f"Generated signed dry-run PO handoff preview for {po.po_number} "
                    f"(${amount_usd:,.2f}, delivery_id={resolved_delivery_id})."
                ),
                metadata={
                    "delivery_id": resolved_delivery_id,
                    "correlation_id": resolved_correlation_id,
                    "payload_sha256": payload_sha256,
                    "target_url": validated_url,
                },
            )
            return {
                "status": "dry_run",
                "dry_run": True,
                "schema_valid": True,
                "idempotent_replay": False,
                "po_id": po.id,
                "po_number": po.po_number,
                "delivery_id": resolved_delivery_id,
                "correlation_id": resolved_correlation_id,
                "target_url": validated_url,
                "payload_sha256": payload_sha256,
                "headers": signed_headers,
                "event": envelope,
                "remote_status_code": None,
                "remote_response": None,
            }

        # 5. Live SSRF-safe async HTTP dispatch (redirects disabled)
        assert validated_url is not None
        client_kwargs: dict[str, Any] = {
            "timeout": self.settings.workforce_handoff_timeout_seconds,
            "follow_redirects": False,
        }
        if self.transport is not None:
            client_kwargs["transport"] = self.transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await client.post(
                    validated_url,
                    content=raw_body,
                    headers=signed_headers,
                )
        except httpx.HTTPError as exc:
            self._record_handoff_metric(outcome="failed", dry_run=False)
            await record_audit_event(
                db,
                actor="finance-po-dispatcher",
                action="handoff.finance_po.failed",
                entity_type="purchase_order",
                entity_id=po.id,
                summary=f"Outbound PO handoff failed for {po.po_number}: {exc}",
                metadata={
                    "delivery_id": resolved_delivery_id,
                    "target_url": validated_url,
                    "error": str(exc),
                },
            )
            raise HandoffDeliveryError(f"Failed to dispatch PO handoff: {exc}") from exc

        try:
            remote_payload: Any = response.json()
        except ValueError:
            remote_payload = {"raw_text": response.text[:500]}

        if response.status_code == 409:
            self._record_hitl_metric(reason="downstream_hitl_409")
            self._record_handoff_metric(outcome="hitl_gated", dry_run=False)
            raise HandoffHITLGateError(
                {
                    "error": "downstream_hitl_required",
                    "po_id": po.id,
                    "po_number": po.po_number,
                    "delivery_id": resolved_delivery_id,
                    "correlation_id": resolved_correlation_id,
                    "downstream_status_code": 409,
                    "downstream_response": remote_payload,
                    "reason": "Downstream finance-ops agent paused handoff for HITL approval.",
                }
            )

        if response.status_code >= 400:
            self._record_handoff_metric(outcome="failed", dry_run=False)
            await record_audit_event(
                db,
                actor="finance-po-dispatcher",
                action="handoff.finance_po.failed",
                entity_type="purchase_order",
                entity_id=po.id,
                summary=(
                    f"Downstream finance-ops rejected PO {po.po_number} with HTTP "
                    f"{response.status_code}."
                ),
                metadata={
                    "delivery_id": resolved_delivery_id,
                    "target_url": validated_url,
                    "status_code": response.status_code,
                },
            )
            raise HandoffDeliveryError(
                f"Downstream finance-ops returned HTTP {response.status_code}.",
                status_code=response.status_code,
            )

        result: dict[str, Any] = {
            "status": "dispatched",
            "dry_run": False,
            "schema_valid": True,
            "idempotent_replay": False,
            "po_id": po.id,
            "po_number": po.po_number,
            "delivery_id": resolved_delivery_id,
            "correlation_id": resolved_correlation_id,
            "target_url": validated_url,
            "payload_sha256": payload_sha256,
            "headers": signed_headers,
            "event": envelope,
            "remote_status_code": response.status_code,
            "remote_response": remote_payload,
        }
        self.ledger.put(resolved_delivery_id, result)
        self._record_handoff_metric(outcome="dispatched", dry_run=False)
        await record_audit_event(
            db,
            actor="finance-po-dispatcher",
            action="handoff.finance_po.dispatched",
            entity_type="purchase_order",
            entity_id=po.id,
            summary=(
                f"Dispatched signed PO handoff for {po.po_number} (${amount_usd:,.2f}) "
                f"to {validated_url} (HTTP {response.status_code})."
            ),
            metadata={
                "delivery_id": resolved_delivery_id,
                "correlation_id": resolved_correlation_id,
                "payload_sha256": payload_sha256,
                "remote_status_code": response.status_code,
            },
        )
        return result
