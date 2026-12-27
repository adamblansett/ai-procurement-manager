"""Backwards-compatible observability exports backed by `app.core.telemetry`."""

from app.core.telemetry import ProcurementTelemetry, normalize_path_group

MetricsRegistry = ProcurementTelemetry

__all__ = ["MetricsRegistry", "ProcurementTelemetry", "normalize_path_group"]
