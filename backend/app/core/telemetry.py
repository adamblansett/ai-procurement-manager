"""Prometheus exposition telemetry and request/domain metrics collector."""

from __future__ import annotations

import re
import time
from collections import defaultdict
from threading import Lock
from typing import Any

from opentelemetry import trace

_UUID_OR_ID_RE = re.compile(
    r"/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|/\d+",
    re.IGNORECASE,
)

HTTP_DURATION_BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)


def normalize_path_group(path: str) -> str:
    """Collapse entity IDs in request paths to keep metric label cardinality bounded."""
    return _UUID_OR_ID_RE.sub("/{id}", path)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class ProcurementTelemetry:
    """Thread-safe Prometheus collector for HTTP, handoffs, HITL gates, workers, and audit."""

    def __init__(self) -> None:
        self._lock = Lock()
        # HTTP request telemetry
        self._counts: dict[tuple[str, str, int], int] = defaultdict(int)
        self._latency_ms_sum: dict[tuple[str, str], float] = defaultdict(float)
        self._latency_sec_buckets: dict[tuple[str, str], list[int]] = {}
        self._route_counts: dict[tuple[str, str], int] = defaultdict(int)
        self._total_requests = 0
        self._total_errors = 0

        # Signed PO handoff telemetry
        self._po_handoff_counts: dict[tuple[str, str], int] = defaultdict(int)

        # HTTP 409 HITL gate telemetry
        self._hitl_gate_blocks: dict[tuple[str, str], int] = defaultdict(int)

        # Celery / inline worker telemetry
        self._worker_runs: dict[tuple[str, str], int] = defaultdict(int)
        self._worker_duration_sec_sum: dict[str, float] = defaultdict(float)
        self._worker_last_run_ts: dict[str, float] = {}

        # Audit-chain health gauge (1=valid, 0=broken)
        self._audit_chain_valid = True
        self._audit_chain_entries_total = 0

    def record(
        self,
        *,
        method: str,
        path: str,
        status_code: int,
        duration_ms: float,
        otel_enabled: bool = False,
    ) -> None:
        """Record an HTTP request metric and optionally emit an OpenTelemetry span."""
        path_group = normalize_path_group(path)
        duration_sec = max(0.0, duration_ms / 1000.0)
        with self._lock:
            self._total_requests += 1
            if status_code >= 500:
                self._total_errors += 1
            self._counts[(method, path_group, status_code)] += 1
            self._route_counts[(method, path_group)] += 1
            self._latency_ms_sum[(method, path_group)] += duration_ms

            buckets = self._latency_sec_buckets.setdefault(
                (method, path_group), [0] * len(HTTP_DURATION_BUCKETS)
            )
            for idx, bound in enumerate(HTTP_DURATION_BUCKETS):
                if duration_sec <= bound:
                    buckets[idx] += 1

        if otel_enabled:
            tracer = trace.get_tracer("ai_procurement_manager")
            with tracer.start_as_current_span(f"{method} {path_group}") as span:
                span.set_attribute("http.method", method)
                span.set_attribute("http.route", path_group)
                span.set_attribute("http.status_code", status_code)
                span.set_attribute("http.duration_ms", round(duration_ms, 2))

    def record_po_handoff(self, *, outcome: str, mode: str) -> None:
        """Increment signed PO handoff counter labeled by outcome and execution mode."""
        with self._lock:
            self._po_handoff_counts[(outcome, mode)] += 1

    def record_hitl_gate_block(self, *, workflow: str, reason: str) -> None:
        """Increment HTTP 409 HITL approval gate counter."""
        with self._lock:
            self._hitl_gate_blocks[(workflow, reason)] += 1

    def record_worker_run(
        self,
        *,
        task_key: str,
        status: str,
        duration_seconds: float,
    ) -> None:
        """Record a scheduled or on-demand worker execution."""
        now_ts = time.time()
        with self._lock:
            self._worker_runs[(task_key, status)] += 1
            self._worker_duration_sec_sum[task_key] += max(0.0, duration_seconds)
            self._worker_last_run_ts[task_key] = now_ts

    def set_audit_chain_health(self, *, valid: bool, total_entries: int) -> None:
        """Update SHA-256 audit-chain integrity gauges."""
        with self._lock:
            self._audit_chain_valid = bool(valid)
            self._audit_chain_entries_total = max(0, int(total_entries))

    def render_prometheus(self) -> str:
        """Render all HTTP, handoff, HITL gate, worker, and audit metrics in Prometheus text."""
        lines: list[str] = []
        with self._lock:
            # 1. HTTP requests counter
            lines.append("# HELP procurement_http_requests_total Total HTTP requests processed.")
            lines.append("# TYPE procurement_http_requests_total counter")
            for (method, route, status), count in sorted(self._counts.items()):
                lines.append(
                    f'procurement_http_requests_total{{method="{_escape_label(method)}",'
                    f'route="{_escape_label(route)}",status="{status}"}} {count}'
                )

            # 2. HTTP request duration sum (ms) - backwards-compatible with v1.0.0
            lines.append(
                "# HELP procurement_http_request_duration_ms_sum Total request duration (ms)."
            )
            lines.append("# TYPE procurement_http_request_duration_ms_sum counter")
            for (method, route), total_ms in sorted(self._latency_ms_sum.items()):
                lines.append(
                    f'procurement_http_request_duration_ms_sum{{method="{_escape_label(method)}",'
                    f'route="{_escape_label(route)}"}} {total_ms:.2f}'
                )

            # 3. HTTP request duration histogram (seconds)
            lines.append(
                "# HELP procurement_http_request_duration_seconds HTTP request duration histogram."
            )
            lines.append("# TYPE procurement_http_request_duration_seconds histogram")
            for (method, route), count in sorted(self._route_counts.items()):
                m_lbl = _escape_label(method)
                r_lbl = _escape_label(route)
                buckets = self._latency_sec_buckets.get(
                    (method, route), [0] * len(HTTP_DURATION_BUCKETS)
                )
                for idx, bound in enumerate(HTTP_DURATION_BUCKETS):
                    lines.append(
                        f'procurement_http_request_duration_seconds_bucket{{method="{m_lbl}",'
                        f'route="{r_lbl}",le="{bound}"}} {buckets[idx]}'
                    )
                lines.append(
                    f'procurement_http_request_duration_seconds_bucket{{method="{m_lbl}",'
                    f'route="{r_lbl}",le="+Inf"}} {count}'
                )
                total_sec = self._latency_ms_sum[(method, route)] / 1000.0
                lines.append(
                    f'procurement_http_request_duration_seconds_sum{{method="{m_lbl}",'
                    f'route="{r_lbl}"}} {total_sec:.6f}'
                )
                lines.append(
                    f'procurement_http_request_duration_seconds_count{{method="{m_lbl}",'
                    f'route="{r_lbl}"}} {count}'
                )

            # 4. HTTP 5xx server error counter
            lines.append("# HELP procurement_http_server_errors_total Total 5xx HTTP responses.")
            lines.append("# TYPE procurement_http_server_errors_total counter")
            lines.append(f"procurement_http_server_errors_total {self._total_errors}")

            # 5. Signed PO handoff counter
            lines.append(
                "# HELP procurement_po_handoffs_total Total Phase 3 signed PO handoff attempts."
            )
            lines.append("# TYPE procurement_po_handoffs_total counter")
            for (outcome, mode), count in sorted(self._po_handoff_counts.items()):
                lines.append(
                    f'procurement_po_handoffs_total{{outcome="{_escape_label(outcome)}",'
                    f'mode="{_escape_label(mode)}"}} {count}'
                )

            # 6. HITL HTTP 409 gate blocks counter
            lines.append(
                "# HELP procurement_hitl_gate_blocks_total "
                "Total HTTP 409 HITL approval gate blocks."
            )
            lines.append("# TYPE procurement_hitl_gate_blocks_total counter")
            for (workflow, reason), count in sorted(self._hitl_gate_blocks.items()):
                lines.append(
                    f'procurement_hitl_gate_blocks_total{{workflow="{_escape_label(workflow)}",'
                    f'reason="{_escape_label(reason)}"}} {count}'
                )

            # 7. Scheduled/inline worker execution metrics
            lines.append(
                "# HELP procurement_worker_runs_total Total background worker task executions."
            )
            lines.append("# TYPE procurement_worker_runs_total counter")
            for (task_key, run_status), count in sorted(self._worker_runs.items()):
                lines.append(
                    f'procurement_worker_runs_total{{task="{_escape_label(task_key)}",'
                    f'status="{_escape_label(run_status)}"}} {count}'
                )

            lines.append(
                "# HELP procurement_worker_run_duration_seconds_sum "
                "Cumulative worker execution time (seconds)."
            )
            lines.append("# TYPE procurement_worker_run_duration_seconds_sum counter")
            for task_key, total_sec in sorted(self._worker_duration_sec_sum.items()):
                lines.append(
                    f'procurement_worker_run_duration_seconds_sum{{task="{_escape_label(task_key)}"}}'
                    f" {total_sec:.6f}"
                )

            lines.append(
                "# HELP procurement_worker_last_run_timestamp_seconds "
                "Unix timestamp of the last worker execution."
            )
            lines.append("# TYPE procurement_worker_last_run_timestamp_seconds gauge")
            for task_key, ts in sorted(self._worker_last_run_ts.items()):
                lines.append(
                    f'procurement_worker_last_run_timestamp_seconds{{task="{_escape_label(task_key)}"}}'
                    f" {ts:.3f}"
                )

            # 8. Audit-chain health gauges
            lines.append(
                "# HELP procurement_audit_chain_valid "
                "SHA-256 audit-chain integrity health gauge (1=valid, 0=broken)."
            )
            lines.append("# TYPE procurement_audit_chain_valid gauge")
            lines.append(f"procurement_audit_chain_valid {1 if self._audit_chain_valid else 0}")

            lines.append(
                "# HELP procurement_audit_chain_entries_total "
                "Total entries verified in the SHA-256 audit ledger."
            )
            lines.append("# TYPE procurement_audit_chain_entries_total gauge")
            lines.append(f"procurement_audit_chain_entries_total {self._audit_chain_entries_total}")

        return "\n".join(lines) + "\n"

    def summary(self) -> dict[str, Any]:
        """Return a JSON-serializable telemetry summary."""
        with self._lock:
            avg_latency_by_route = {
                f"{method} {route}": round(self._latency_ms_sum[(method, route)] / max(1, count), 2)
                for (method, route), count in sorted(self._route_counts.items())
            }
            return {
                "total_requests": self._total_requests,
                "total_errors": self._total_errors,
                "routes_tracked": len(self._route_counts),
                "avg_latency_ms_by_route": avg_latency_by_route,
                "po_handoffs_total": sum(self._po_handoff_counts.values()),
                "hitl_gate_blocks_total": sum(self._hitl_gate_blocks.values()),
                "worker_runs_total": sum(self._worker_runs.values()),
                "audit_chain_valid": self._audit_chain_valid,
                "audit_chain_entries_total": self._audit_chain_entries_total,
            }
