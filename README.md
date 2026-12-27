# AI Procurement & Vendor Manager

> Open-source, self-hosted AI procurement and vendor management platform for supplier contract comparison, pricing benchmarks, PO validation, renewal tracking, and signed Phase 3 inter-agent finance handoffs.

**Version:** `v1.1.0` · **Roadmap Stage:** Phase 2/3 Production Hardening & Signed Inter-Agent Handoffs · **Status:** Production-Hardened Full-Stack Platform

## Core Capabilities

- **Security, RBAC & Rate Limiting (`backend/app/core/`):** HS256 JWT authentication, PBKDF2-HMAC-SHA256 password hashing, role-scoped approval enforcement (`admin`, `vp_finance`, `finance_director`, `legal_counsel`, `procurement_manager`, `analyst`), strict **separation of duties** (blocking self-approval), per-IP sliding-window rate limiting (`429 Retry-After`), and fail-fast `AUTH_REQUIRED=true` validation in production.
- **Contract Comparison & Semantic Search (`backend/app/contracts/`):** Direct `.pdf` / `.docx` / `.txt` / `.md` contract upload and ingestion, 8-family commercial playbook diffing, side-by-side contract comparison, 384-dim semantic clause embeddings for cross-vendor precedent search (`POST /api/v1/contracts/search`), and legal/procurement HITL escalation.
- **Pricing Benchmarks (`backend/app/benchmarks/`):** Normalized SKU & SaaS seat historical rate store, bulk CSV import (`POST /api/v1/benchmarks/import-csv`), P25/median/P75 percentiles, quote variance & uplift analysis, and annual savings estimation.
- **PO Validation (`backend/app/purchasing/`):** Automated quote-to-PO line-item reconciliation, arithmetic validation, cost-center budget headroom checks + CSV upsert (`POST /api/v1/purchasing/budgets/import-csv`), benchmark outlier flags, and tiered approval routing.
- **Renewal Tracking & Alerts (`backend/app/renewals/`):** Notice-deadline urgency tracking, cross-module AI renegotiation brief synthesis, Markdown brief export, deduplicated threshold alert sweeps (`0/7/30/60/90` days with webhook dispatch), and HITL-gated outbound notice approval.
- **Celery Beat Scheduled Workers (`backend/app/workers/`):** Periodic background sweeps for 30/60/90-day vendor contract renewal alerts, budget-variance & pending PO approval SLA tracking, SKU benchmark staleness detection, and hourly SHA-256 audit-chain integrity verification — with inline/eager mode for offline tests and on-demand endpoints (`GET /api/v1/workers/schedules`, `POST /api/v1/workers/tasks/{task_key}/run`).
- **Signed Phase 3 PO Handoff to `ai-finance-ops` (`backend/app/handoffs/`, `contracts/procurement_po_approved.v1.json`):** Canonical Draft 2020-12 JSON Schema event emission, timestamp-bound HMAC-SHA256 (`{timestamp}.{raw_body}`) signing (`X-Workforce-Timestamp`, `X-Workforce-Signature`), SSRF-safe async `httpx` delivery, idempotent `delivery_id`/`correlation_id` replay protection, HTTP `409 Conflict` HITL gating for high-value POs (`>= $10,000`), and offline dry-run preview (`POST /api/v1/handoffs/finance-po/dispatch`).
- **Governance & Prometheus Telemetry (`backend/app/core/telemetry.py`):** Local-first LLM router (`mock` / `ollama` / `gemini`) with deterministic cloud PII scrubbing (`LLM_REDACT_PII_FOR_CLOUD=true`), tamper-evident SHA-256 hash-chained `audit_logs` with CSV/signed-JSON export, Prometheus `GET /metrics` (HTTP latency histograms, PO handoff counts, HITL 409 gate blocks, worker run metrics, and live audit-chain health gauge), and optional OpenTelemetry tracing (`OTEL_ENABLED=true`).

## Database Migrations (Alembic)

Async SQLAlchemy migrations live in `backend/alembic/` (`0001_initial_schema`). Run upgrades from `backend/`:

```bash
alembic upgrade head
```

## Demo Seeding & RBAC Personas

On startup in non-production environments (`AUTO_SEED_DEMO_DATA=true` and `APP_ENV!=production`), the API idempotently seeds 6 RBAC demo users (password `ProcurementDemo2026!`), 5 vendors, 8 playbook rules, 3 analyzed contracts with clause embeddings, 12 pricing benchmarks, 4 cost-center budgets, 3 quotes, 3 POs, 4 renewal records, initial alert dispatches, and 2 pending HITL approvals. `POST /api/v1/seed` is disabled (`403`) in production.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the domain module and endpoint blueprint.

## Quickstart

### Backend (Local Dev & Tests)

```bash
cd backend
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
uvicorn app.main:app --reload --port 8000
```

Verify lint, types, and tests:

```bash
ruff check app tests
mypy app
pytest -v
```

### Frontend (Local Dev, Unit & Playwright E2E Tests)

```bash
cd frontend
npm ci
npm run dev
```

Verify typecheck, unit tests, production bundle, and Playwright E2E suite:

```bash
npx tsc --noEmit
npm run test
npm run build
npm run test:e2e
```

### Docker Compose

Starts PostgreSQL (`pgvector`), Redis, FastAPI API, Celery worker, Celery Beat scheduler, and the Nginx frontend:

```bash
docker compose up --build
```

- Frontend UI: `http://localhost:3000`
- Backend API & OpenAPI Docs: `http://localhost:8000/docs`
- Prometheus Metrics: `http://localhost:8000/metrics`

---

## License

Licensed under the [MIT License](LICENSE).

---

## Production Deployment & Custom Engineering

Need this platform deployed privately in your VPC, integrated with internal systems, or reviewed for production readiness?

- **Architecture Case Study:** [https://adamblansett.com/portfolio/ai-procurement-manager/](https://adamblansett.com/portfolio/ai-procurement-manager/)
- **Related Solution / Service:** [Private Self-Hosted AI Solutions](https://adamblansett.com/solutions/)
- **Next Steps:** [Book a free 30-minute call](https://adamblansett.com/book/) or start with a fixed-scope [48-Hour Codebase Audit ($2,500)](https://adamblansett.com/services/#codebase-audit). Size your private GPU stack with the [LLM GPU & VRAM Calculator](https://adamblansett.com/tools/llm-gpu-calculator/).
