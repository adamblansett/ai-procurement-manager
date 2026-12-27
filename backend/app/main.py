from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

from app.api.v1.health import refresh_audit_chain_metric
from app.api.v1.router import api_v1_router
from app.core.config import Settings, get_settings, validate_production_security
from app.core.database import create_engine_and_sessionmaker, init_db
from app.core.llm import LLMRouter
from app.core.middleware import (
    AuthEnforcementMiddleware,
    ObservabilityMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from app.core.seed import seed_demo_data
from app.core.telemetry import ProcurementTelemetry
from app.handoffs.finance_po import FinancePOHandoffLedger


def create_app(settings_override: Settings | None = None) -> FastAPI:
    """Construct and configure the FastAPI application."""
    cfg = settings_override or get_settings()
    validate_production_security(cfg)

    engine, session_factory = create_engine_and_sessionmaker(cfg.database_url)
    llm_router = LLMRouter(cfg)
    metrics = ProcurementTelemetry()
    handoff_ledger = FinancePOHandoffLedger()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await init_db(engine)
        if cfg.auto_seed_demo_data and cfg.app_env.strip().lower() != "production":
            await seed_demo_data(session_factory, llm_router, cfg)
        try:
            yield
        finally:
            await engine.dispose()

    application = FastAPI(
        title=cfg.app_name,
        version="1.1.0",
        description=(
            "Open-source, self-hosted AI procurement and vendor management platform for "
            "supplier contract comparison, pricing benchmarks, PO validation, renewal "
            "tracking, and signed Phase 3 inter-agent finance handoffs."
        ),
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.engine = engine
    application.state.session_factory = session_factory
    application.state.llm_router = llm_router
    application.state.metrics = metrics
    application.state.handoff_ledger = handoff_ledger

    application.add_middleware(AuthEnforcementMiddleware, settings=cfg)
    application.add_middleware(RateLimitMiddleware, settings=cfg)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.add_middleware(SecurityHeadersMiddleware, settings=cfg)
    application.add_middleware(ObservabilityMiddleware, settings=cfg, metrics=metrics)
    application.include_router(api_v1_router, prefix=cfg.api_v1_prefix)

    @application.get("/metrics", response_class=PlainTextResponse, tags=["telemetry"])
    async def root_prometheus_metrics(request: Request) -> PlainTextResponse:
        """Expose Prometheus metrics for HTTP, PO handoffs, HITL 409 gates, workers, and audit."""
        telemetry: ProcurementTelemetry | None = getattr(request.app.state, "metrics", None)
        if telemetry is not None:
            await refresh_audit_chain_metric(request, telemetry)
        body = telemetry.render_prometheus() if telemetry is not None else ""
        return PlainTextResponse(body, media_type="text/plain; version=0.0.4; charset=utf-8")

    return application


app = create_app()
