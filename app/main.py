"""Main application entrypoint.

This module instantiates the FastAPI application, configures CORS,
includes all route modules and initializes the database. It also
exposes simple health and readiness endpoints.
"""

import asyncio
import json
import logging
import os
import traceback

from fastapi import FastAPI, Depends, HTTPException, status
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from .core.config import settings
from .core.rate_limiter import limiter
from .db.database import Base, engine, get_db
from .services.curation.pii_scrubber import scrub_pii


class JSONFormatter(logging.Formatter):
    """Emit each log record as a single JSON line with automated PII scrubbing."""

    def format(self, record: logging.LogRecord) -> str:
        raw_msg = record.getMessage()
        log_data: dict = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "message": scrub_pii(raw_msg) if raw_msg else "",
            "logger": record.name,
        }
        current_span = trace.get_current_span()
        if current_span and current_span.get_span_context().is_valid:
            ctx = current_span.get_span_context()
            log_data["trace_id"] = f"{ctx.trace_id:032x}"
            log_data["span_id"] = f"{ctx.span_id:016x}"
        if record.exc_info:
            raw_exc = "".join(traceback.format_exception(*record.exc_info))
            log_data["exception"] = scrub_pii(raw_exc)
        return json.dumps(log_data)


def setup_logging() -> None:
    root = logging.getLogger()
    for h in root.handlers[:]:
        root.removeHandler(h)
    handler = logging.StreamHandler()
    handler.setFormatter(JSONFormatter())
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"):
        lg = logging.getLogger(name)
        for h in lg.handlers[:]:
            lg.removeHandler(h)
        lg.addHandler(handler)
        lg.propagate = False


setup_logging()

# --- OpenTelemetry setup ---
from .core.telemetry import init_telemetry, telemetry_disabled


# --- Import routers ---
from .api.routers import (
    auth,
    identity,
    flexprice_webhooks,
    platform_billing,
    platform_health,
    services,

    providers,
    clients,
    locations,
    bookings,
    availability,
    admin_dashboard,
    public_bootstrap,
    public_bookings,
    audit,
    payments,
    notifications,
    waitlist,
    search,
    ui_config,
    forms,
    diagnostics,
    categories,
    resources as resources_router,
    addons,
    products,
    packages,
    # New routers from merge
    admin_schedule,
    additional_fields,
    checkout,
    public_clients,
    public_entities,
    public_timeline,
    series,
    service_relations,
    # FastBook merge
    webhooks,
    calendar_notes,
    general_systems,
    stripe_webhooks,
    devices,
    management_reviews,
    business_profile,
    location_relations,
    system,
    notifications,
    booking_forms,
    relationship_management,
    discovery,
    sms_accounts,
    sms_webhooks,
    sms_conversations,
    sms_settings,
    sms_arrivals,
    bulk_sms,
    appointment_workflows,
    public_arrival,
    web_push,
    website,
    calcom,
    tenant_modules,
    client_portal,
    umbrella_directory,
    resident_agent,
    sms_bootcamp,
    sms_curator,
    travel,
    itinerary,
    conversations,
    assistant_studio,
    tenants,
    translations,
    business_assistant,
    media,
    operator_controls,
    ui_agent,
    support_tickets,
    admin_support_tickets,
    short_links,
    mobile_app,
    operational_settings,
    google_calendar,
    simulation,
    booking_operations,
)
from .services.business_assistant.gpt_live.router import router as gpt_live_router
from .api.routers.voice import router as voice_router
from .services.business_assistant.onboarding.router import router as onboarding_router
from .api.deps import require_platform_owner

# Clean import integration for Codex Control Centre backend
import sys
from pathlib import Path

CODEX_DIR = Path(__file__).resolve().parent.parent / "codex-control-centre"
if str(CODEX_DIR) not in sys.path:
    sys.path.insert(0, str(CODEX_DIR))

import importlib

codex_projects = importlib.import_module("backend.routers.projects")
codex_threads = importlib.import_module("backend.routers.threads")
codex_turns = importlib.import_module("backend.routers.turns")
codex_events = importlib.import_module("backend.routers.events")
codex_settings = importlib.import_module("backend.routers.settings")
codex_models = importlib.import_module("backend.routers.models")
codex_diagnostics = importlib.import_module("backend.routers.diagnostics")
codex_worktrees = importlib.import_module("backend.routers.worktrees")
codex_governance = importlib.import_module("backend.routers.governance")
codex_plugins = importlib.import_module("backend.routers.plugins")
codex_skills = importlib.import_module("backend.routers.skills")
codex_v2_supervisor = importlib.import_module("backend.routers.v2_supervisor")
codex_v2_errors = importlib.import_module("backend.middleware.v2_errors")



# Database tables are managed entirely via Alembic migrations.



from contextlib import asynccontextmanager


@asynccontextmanager
async def app_lifespan(app: FastAPI):
    curator_stop_event = None
    curator_worker_task = None
    arrival_alert_stop_event = None
    arrival_alert_worker_task = None
    gcal_outbound_stop_event = None
    gcal_outbound_worker_task = None
    simulation_stop_event = None
    simulation_worker_task = None

    if not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from .services.resident_agent import sentinel_scheduler
            sentinel_scheduler.start()
        except Exception as exc:
            logging.getLogger(__name__).warning("Failed starting sentinel scheduler: %s", exc)

        try:
            from .services.sms.arrival_event_broker import arrival_event_broker
            await arrival_event_broker.start_redis_subscriber()
            logging.getLogger(__name__).info("ArrivalEventBroker Redis Pub/Sub subscriber started")
        except Exception as exc:
            logging.getLogger(__name__).error("Failed starting ArrivalEventBroker Redis subscriber: %s", exc)

        if settings.WEB_ARRIVAL_ALERT_LOOP_ENABLED:
            try:
                from .services.sms.arrival_service import start_arrival_alert_worker_loop
                arrival_alert_stop_event = asyncio.Event()
                arrival_alert_worker_task = asyncio.create_task(
                    start_arrival_alert_worker_loop(
                        interval_seconds=60.0,
                        stop_event=arrival_alert_stop_event,
                    )
                )
                logging.getLogger(__name__).info("Arrival alert chime worker task started")
            except Exception as exc:
                logging.getLogger(__name__).warning("Failed starting arrival alert worker: %s", exc)

        if settings.CURATOR_WORKER_ENABLED:
            try:
                from .services.knowledge.curator_worker import start_curator_worker_loop
                curator_stop_event = asyncio.Event()
                curator_worker_task = asyncio.create_task(
                    start_curator_worker_loop(
                        interval_seconds=settings.CURATOR_WORKER_INTERVAL_SECONDS,
                        stop_event=curator_stop_event,
                    )
                )
                logging.getLogger(__name__).info("Curator background worker task started")
            except Exception as exc:
                logging.getLogger(__name__).warning("Failed starting curator worker: %s", exc)

        if settings.GOOGLE_CALENDAR_OUTBOUND_DURABLE_ENABLED:
            try:
                from .services.calendar.google_outbound_dispatch import start_google_outbound_worker
                gcal_outbound_stop_event = asyncio.Event()
                gcal_outbound_worker_task = asyncio.create_task(start_google_outbound_worker(gcal_outbound_stop_event))
            except Exception:
                logging.getLogger(__name__).error("Google outbound worker could not start")

        if settings.SIMULATION_RUNNER_ENABLED:
            try:
                from .services.simulation.lifecycle_runner import start_simulation_runner_loop
                simulation_stop_event = asyncio.Event()
                simulation_worker_task = asyncio.create_task(
                    start_simulation_runner_loop(
                        poll_seconds=settings.SIMULATION_RUNNER_POLL_SECONDS,
                        stop_event=simulation_stop_event,
                    )
                )
                logging.getLogger(__name__).info("Lifecycle simulation runner task started")
            except Exception as exc:
                logging.getLogger(__name__).warning("Failed starting simulation runner: %s", exc)

    # Codex Control Centre initialization and startup sweep
    try:
        codex_db_mod = importlib.import_module("backend.database")
        codex_boundary = importlib.import_module("backend.services.boundary_service")
        codex_worker = importlib.import_module("backend.services.worker_manager")
        codex_models_mod = importlib.import_module("backend.models.codex")

        CodexSessionLocal = codex_db_mod.SessionLocal
        codex_engine = codex_db_mod.engine
        seed_default_boundaries_if_empty = codex_boundary.seed_default_boundaries_if_empty
        worker_manager = codex_worker.worker_manager
        Turn = codex_models_mod.Turn
        from datetime import datetime, timezone
        readiness_service = importlib.import_module("backend.services.migration_readiness_service")
        if readiness_service.inspect_infrastructure().state == "ready":
            with CodexSessionLocal() as codex_db:
                seed_default_boundaries_if_empty(codex_db)
                active_turns = codex_db.query(Turn).filter(Turn.status == "active").all()
                if active_turns:
                    logging.getLogger(__name__).info("Codex startup sweep: found %d orphaned active turn(s); marking as interrupted.", len(active_turns))
                    for turn in active_turns:
                        worker = worker_manager.get_active_worker_for_thread(turn.thread_id)
                        if not worker or not worker_manager._is_running(worker):
                            turn.status = "interrupted"
                            turn.completed_at = datetime.now(timezone.utc)
                    codex_db.commit()
            logging.getLogger(__name__).info("Codex Control Centre schema ready")
        else:
            logging.getLogger(__name__).warning(
                "Codex Control Centre schema is not ready; startup domain work skipped"
            )
    except Exception:
        logging.getLogger(__name__).warning("Failed initializing Codex Control Centre")

    yield

    try:
        from .services.sms.arrival_event_broker import arrival_event_broker
        await arrival_event_broker.stop_redis_subscriber()
    except Exception as exc:
        logging.getLogger(__name__).warning("ArrivalEventBroker subscriber shutdown error: %s", exc)

    if arrival_alert_stop_event and arrival_alert_worker_task:
        try:
            arrival_alert_stop_event.set()
            await asyncio.wait_for(arrival_alert_worker_task, timeout=5.0)
        except Exception as exc:
            logging.getLogger(__name__).warning("Arrival alert worker shutdown error: %s", exc)

    if curator_stop_event and curator_worker_task:
        try:
            curator_stop_event.set()
            await asyncio.wait_for(curator_worker_task, timeout=5.0)
        except Exception as exc:
            logging.getLogger(__name__).warning("Curator worker shutdown error: %s", exc)

    if gcal_outbound_stop_event and gcal_outbound_worker_task:
        try:
            gcal_outbound_stop_event.set()
            await asyncio.wait_for(gcal_outbound_worker_task, timeout=10.0)
        except Exception:
            logging.getLogger(__name__).warning("Google outbound worker shutdown did not complete")

    if simulation_stop_event and simulation_worker_task:
        try:
            simulation_stop_event.set()
            await asyncio.wait_for(simulation_worker_task, timeout=5.0)
        except Exception as exc:
            logging.getLogger(__name__).warning("Simulation runner shutdown error: %s", exc)

    try:
        from .services.resident_agent import sentinel_scheduler
        sentinel_scheduler.stop()
    except Exception:
        pass
    # Graceful shutdown for Codex worker processes, SSE streams, and database
    try:
        codex_event_service = importlib.import_module("backend.services.event_service")
        codex_worker = importlib.import_module("backend.services.worker_manager")
        codex_db_mod = importlib.import_module("backend.database")

        codex_broker = codex_event_service.broker
        worker_manager = codex_worker.worker_manager
        codex_engine = codex_db_mod.engine

        await codex_broker.close_all()
        await worker_manager.stop()
        codex_engine.dispose()
        logging.getLogger(__name__).info("Codex Control Centre workers and connections gracefully shut down.")
    except Exception as exc:
        logging.getLogger(__name__).warning("Error shutting down Codex Control Centre: %s", exc)

    from .core.telemetry import shutdown_telemetry
    shutdown_telemetry()



class PublicRouteRateLimitMiddleware(SlowAPIMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        is_public = path.startswith("/api/public") or "/public/" in path
        if not is_public:
            return await call_next(request)
        return await super().dispatch(request, call_next)


servers = [
    {"url": "https://bookopenapi-backend-208926050296.us-central1.run.app", "description": "Production Deployed Server"},
    {"url": "http://localhost:7080", "description": "Local Backend (FastAPI)"},
    {"url": "http://localhost:7070", "description": "Local Frontend Dev Server (Vite)"},
]

app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url="/openapi.json",
    lifespan=app_lifespan,
    servers=servers
)
# Enable CORS for the specific origin
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5180"],
    allow_credentials=True,
    allow_methods=["POST"],
    allow_headers=["*"],
)

# Initialize OpenTelemetry instrumentation
init_telemetry(app)

# Configure SlowAPI limiter
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(PublicRouteRateLimitMiddleware)


@app.middleware("http")
async def add_correlation_id_header(request, call_next):
    current_span = trace.get_current_span()
    trace_id = "00000000000000000000000000000000"
    if current_span and current_span.get_span_context().is_valid:
        trace_id = f"{current_span.get_span_context().trace_id:032x}"
        if current_span.is_recording():
            try:
                from .api.deps import _tenant_subdomain_from_host
                raw_host = request.headers.get("x-forwarded-host") or request.headers.get("host") or (request.url.hostname if hasattr(request.url, "hostname") else None)
                host_sub = _tenant_subdomain_from_host(raw_host)
                supplied_sub = request.headers.get("X-Tenant") or request.headers.get("x-tenant") or request.query_params.get("tenant")
                subdomain = host_sub or supplied_sub
                if subdomain:
                    current_span.set_attribute("tenant_subdomain", str(subdomain).lower())
                tenant_id_hdr = request.headers.get("X-Tenant-ID") or request.headers.get("x-tenant-id")
                if tenant_id_hdr:
                    current_span.set_attribute("tenant_id", str(tenant_id_hdr))
            except Exception:
                pass
    from .core.clock import reset_request_sandbox_clock
    try:
        response = await call_next(request)
    finally:
        reset_request_sandbox_clock()
    if current_span and current_span.is_recording() and hasattr(request, "state"):
        t_id = getattr(request.state, "tenant_id", None)
        t_sub = getattr(request.state, "tenant_subdomain", None)
        if t_id:
            current_span.set_attribute("tenant_id", str(t_id))
        if t_sub:
            current_span.set_attribute("tenant_subdomain", str(t_sub))
    if request.url.path.startswith("/api/admin/codex/v2"):
        if not response.headers.get("X-Request-ID", "").startswith("req_"):
            response.headers["X-Request-ID"] = codex_v2_errors.request_id_for(request)
    else:
        response.headers["X-Request-ID"] = trace_id
    response.headers["X-Trace-ID"] = trace_id
    return response



def add_cors_headers(request, response: JSONResponse) -> JSONResponse:
    origin = request.headers.get("origin")
    if origin:
        allowed_origins = [o.strip() for o in settings.FRONTEND_ORIGINS.split(",") if o.strip()]
        if origin in allowed_origins or "*" in allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Methods"] = "*"
            response.headers["Access-Control-Allow-Headers"] = "*"
    return response


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc: StarletteHTTPException):
    if request.url.path.startswith("/api/admin/codex/v2"):
        code = codex_v2_errors.code_for_http_exception(exc)
        details = getattr(exc, "safe_details", {})
        response_status = exc.status_code
        if not isinstance(exc, codex_v2_errors.SupervisorHTTPError) and exc.status_code in (400, 404):
            response_status = 401
            code = "authentication_required"
        return codex_v2_errors.error_response(request, response_status, code, details)
    code = "HTTP_ERROR"
    if exc.status_code == 401:
        code = "UNAUTHORIZED"
    elif exc.status_code == 403:
        code = "FORBIDDEN"
    elif exc.status_code == 404:
        code = "NOT_FOUND"
    elif exc.status_code == 400:
        code = "BAD_REQUEST"
    elif exc.status_code == 409:
        code = "CONFLICT"
    elif exc.status_code == 429:
        code = "TOO_MANY_REQUESTS"

    message = exc.detail
    details = {}
    if isinstance(exc.detail, dict):
        candidate_code = exc.detail.get("error_code")
        candidate_message = exc.detail.get("message")
        candidate_details = exc.detail.get("details")
        if isinstance(candidate_code, str) and candidate_code:
            code = candidate_code
        message = candidate_message if isinstance(candidate_message, str) else "Request failed."
        details = candidate_details if isinstance(candidate_details, dict) else {}
    
    current_span = trace.get_current_span()
    trace_id = ""
    if current_span and current_span.get_span_context().is_valid:
        trace_id = f"{current_span.get_span_context().trace_id:032x}"
        
    response = JSONResponse(
        status_code=exc.status_code,
        content={
            "ok": False,
            "detail": message,
            "error": {
                "code": code,
                "message": message,
                "details": details,
                "request_id": trace_id
            }
        }
    )
    return add_cors_headers(request, response)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc: RequestValidationError):
    if request.url.path.startswith("/api/admin/codex/v2"):
        return codex_v2_errors.error_response(request, 422, "validation_failed")
    current_span = trace.get_current_span()
    trace_id = ""
    if current_span and current_span.get_span_context().is_valid:
        trace_id = f"{current_span.get_span_context().trace_id:032x}"
        
    response = JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "ok": False,
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Validation failed for the request.",
                "details": jsonable_encoder(exc.errors()),
                "request_id": trace_id
            }
        }
    )
    return add_cors_headers(request, response)


@app.exception_handler(Exception)
async def global_exception_handler(request, exc: Exception):
    if request.url.path.startswith("/api/admin/codex/v2"):
        logging.getLogger(__name__).error("Unhandled supervisor v2 exception")
        return codex_v2_errors.error_response(request, 500, "internal_error")
    logging.exception(f"Unhandled exception occurred: {str(exc)}")
    current_span = trace.get_current_span()
    trace_id = ""
    if current_span and current_span.get_span_context().is_valid:
        trace_id = f"{current_span.get_span_context().trace_id:032x}"
        
    response = JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "ok": False,
            "error": {
                "code": "INTERNAL_SERVER_ERROR",
                "message": "An unexpected error occurred. Please contact support.",
                "details": {},
                "request_id": trace_id
            }
        }
    )
    return add_cors_headers(request, response)


# Configure CORS
origins = [o.strip() for o in settings.FRONTEND_ORIGINS.split(",") if o.strip()]
if origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Include routers with prefixes
app.include_router(auth.router, prefix="/api")
app.include_router(identity.router)
app.include_router(flexprice_webhooks.router)
app.include_router(platform_billing.router)
app.include_router(platform_health.router)

app.include_router(services.router, prefix="/api/admin")
app.include_router(providers.router, prefix="/api/admin")
app.include_router(clients.router, prefix="/api/admin")
app.include_router(locations.router, prefix="/api/admin")
app.include_router(bookings.router, prefix="/api/admin")
app.include_router(bookings.router, prefix="/api")
app.include_router(availability.router, prefix="/api/public")
app.include_router(admin_dashboard.router, prefix="/api/admin")
app.include_router(public_bootstrap.router, prefix="/api")
app.include_router(public_bookings.router)
app.include_router(audit.router, prefix="/api/admin")
app.include_router(payments.router, prefix="/api/admin")
app.include_router(notifications.router, prefix="/api/admin")

# Feature routers
app.include_router(waitlist.router)
app.include_router(search.router)
app.include_router(ui_config.router)
app.include_router(forms.router)
app.include_router(diagnostics.router)
app.include_router(diagnostics.admin_diag_router)
app.include_router(diagnostics.public_router)
app.include_router(diagnostics.readiness_v1_router)
app.include_router(categories.router)
app.include_router(resources_router.router)
app.include_router(addons.router)
app.include_router(products.router)
app.include_router(packages.router)

# Merged routers (no JSON-RPC)
app.include_router(admin_schedule.router)
app.include_router(additional_fields.router)
app.include_router(checkout.router)
app.include_router(public_clients.router)
app.include_router(public_entities.router)
app.include_router(public_timeline.router)
app.include_router(series.router)
app.include_router(service_relations.router, prefix="/api/admin")

# FastBook merge
app.include_router(webhooks.router)
app.include_router(calendar_notes.router)
app.include_router(general_systems.router)
app.include_router(general_systems.public_router)
app.include_router(stripe_webhooks.router)
app.include_router(devices.router)
app.include_router(management_reviews.router)
app.include_router(business_profile.router)
app.include_router(tenants.router)
app.include_router(location_relations.router)
app.include_router(system.router)
app.include_router(notifications.router)
app.include_router(booking_forms.admin_router)
app.include_router(booking_forms.public_router)
app.include_router(relationship_management.router)
app.include_router(discovery.router)
app.include_router(umbrella_directory.router)
app.include_router(translations.router)

# SMS Module routers
app.include_router(sms_accounts.router, prefix="/api/admin")
app.include_router(sms_conversations.router, prefix="/api/admin")
app.include_router(sms_settings.router, prefix="/api/admin")
app.include_router(sms_arrivals.router, prefix="/api/admin")
app.include_router(bulk_sms.router, prefix="/api/admin/bulk-sms")
app.include_router(appointment_workflows.router, prefix="/api/admin")
app.include_router(public_arrival.router)
app.include_router(web_push.router, prefix="/api/admin/push")
app.include_router(sms_webhooks.router, prefix="/api")
app.include_router(website.router)
app.include_router(calcom.router)
app.include_router(google_calendar.router)
app.include_router(tenant_modules.router)
app.include_router(client_portal.router)
app.include_router(resident_agent.router)
app.include_router(sms_bootcamp.router, prefix="/api/admin/sms/bootcamp", tags=["SMS Bootcamp"])
app.include_router(sms_curator.router, prefix="/api/admin/sms/curator", tags=["SMS Curator"])
app.include_router(travel.router, prefix="/api/public")
app.include_router(travel.router, prefix="/api")
app.include_router(itinerary.router, prefix="/api/admin")
app.include_router(itinerary.router, prefix="/api")
app.include_router(conversations.router, prefix="/api/admin")
app.include_router(assistant_studio.router, prefix="/api/admin/assistant-studio", tags=["Assistant Studio"])
app.include_router(business_assistant.router, prefix="/api/admin")
app.include_router(gpt_live_router, prefix="/api/admin")
app.include_router(voice_router, prefix="/api/admin")
app.include_router(onboarding_router)
app.include_router(operator_controls.router)
app.include_router(media.router)
app.include_router(ui_agent.router, prefix="/api/admin")
app.include_router(support_tickets.router)
app.include_router(admin_support_tickets.router)
app.include_router(short_links.router)
app.include_router(mobile_app.router)
app.include_router(operational_settings.router)
app.include_router(simulation.router)
app.include_router(booking_operations.router)

# Codex Control Centre Admin Routers
app.include_router(
    codex_v2_supervisor.router,
    prefix="/api/admin/codex/v2",
    tags=["Codex Supervisor v2"],
)
app.include_router(
    codex_projects.router,
    prefix="/api/admin/codex/projects",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Projects"],
)
app.include_router(
    codex_threads.router,
    prefix="/api/admin/codex/threads",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Threads"],
)
app.include_router(
    codex_turns.router,
    prefix="/api/admin/codex/turns",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Turns"],
)
app.include_router(
    codex_events.router,
    prefix="/api/admin/codex/events",
    tags=["Codex Events"],
)
app.include_router(
    codex_settings.router,
    prefix="/api/admin/codex/settings",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Settings"],
)
app.include_router(
    codex_models.router,
    prefix="/api/admin/codex/models",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Models"],
)
app.include_router(
    codex_diagnostics.router,
    prefix="/api/admin/codex",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Diagnostics"],
)
app.include_router(
    codex_worktrees.router,
    prefix="/api/admin",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Worktrees"],
)
app.include_router(
    codex_governance.router,
    prefix="/api/admin",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Governance"],
)
app.include_router(
    codex_plugins.router,
    prefix="/api/admin",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Plugins"],
)
app.include_router(
    codex_skills.router,
    prefix="/api/admin",
    dependencies=[Depends(require_platform_owner)],
    tags=["Codex Skills"],
)



@app.get("/health", tags=["system"])
@app.get("/healthcheck", tags=["system"], include_in_schema=False)
def health() -> dict:
    """Simple health check endpoint."""
    return {"ok": True}


@app.get("/ready", tags=["system"])
def readiness(db=Depends(get_db)) -> dict:
    """Readiness check endpoint that verifies database connectivity."""
    from sqlalchemy.sql import text
    try:
        db.execute(text("SELECT 1"))
    except Exception as e:
        logging.error(f"Readiness check failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database connectivity failed."
        )
    return {"ok": True}


@app.get("/health/granular", tags=["system"])
@app.get("/readiness", tags=["system"])
def granular_readiness(db=Depends(get_db)) -> dict:
    """Return granular readiness check across all major subsystems (Spec 24)."""
    from app.api.routers.diagnostics import check_granular_system_readiness
    return check_granular_system_readiness(db)



@app.get("/version", tags=["system"])
def version() -> dict:
    """Return application version information."""
    return {"ok": True, "data": {"version": "1.0.0", "environment": settings.APP_ENV}}
