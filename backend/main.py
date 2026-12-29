import logging
import os
import traceback

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from contextlib import asynccontextmanager

from bson.errors import InvalidId
from config import check_production_safety, is_deployed, settings
from dependencies.body_limit import BodyLimitMiddleware
from dependencies.security_headers import add_security_headers
from database import connect_db, disconnect_db
from routers import (
    resume, profile, job_description, generate, export,
    professions, auth, jobs, account, catalog, resume_library, job_alerts, linkedin,
    config as config_router, cv_templates,
)
from routers.admin import router as admin_router   # all superadmin endpoints, grouped
from routers.cover_letter import router as cover_letter_router
from routers.interview_prep import router as interview_prep_router
from routers.resume_share import router as resume_share_router
from routers.applications import router as applications_router
from routers.salary import router as salary_router
from routers.graph_runs import router as graph_runs_router
from services.alert_scheduler import start_scheduler, stop_scheduler
from services import tier_config_service
from services.llm import guardrail

logger = logging.getLogger("cvtailora")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _configure_langsmith() -> None:
    """Set LangSmith env vars so LangGraph auto-traces all pipeline runs.

    LangChain/LangGraph picks up LANGCHAIN_TRACING_V2 and LANGSMITH_API_KEY
    automatically — no instrumentation code needed. This just ensures the vars
    are present before any LangGraph call is made. No-op when key is absent.
    """
    import os
    if not settings.langsmith_api_key:
        return
    os.environ["LANGCHAIN_TRACING_V2"] = "true"
    os.environ["LANGSMITH_API_KEY"] = settings.langsmith_api_key
    os.environ["LANGSMITH_PROJECT"] = settings.langsmith_project
    logger.info("[langsmith] Tracing enabled — project=%s", settings.langsmith_project)


_configure_langsmith()


@asynccontextmanager
async def lifespan(app: FastAPI):
    check_production_safety()
    await connect_db()

    from database import get_db
    from services.profession_service import seed_professions
    await seed_professions(get_db())
    await tier_config_service.load_config(get_db())
    from services.cv_template_service import seed_cv_templates
    await seed_cv_templates(get_db())
    from services.usage_service import ensure_indexes as ensure_usage_indexes
    await ensure_usage_indexes(get_db())
    from services.agent_memory import ensure_seed as ensure_agent_memory
    await ensure_agent_memory(get_db())
    if guardrail.enabled():
        guardrail.watch_anthropic()
    start_scheduler()
    # Durable jobs: resume any generation/CV-check run orphaned by the previous
    # process (boot sweep + a periodic re-sweep for runs nobody is polling).
    from services.job_recovery import start_recovery
    start_recovery()
    yield
    stop_scheduler()
    await disconnect_db()


# The API reference is a map for attackers; publish it in development only.
app = FastAPI(title="CVTailora API", version="1.1.0", lifespan=lifespan,
              openapi_url=None if is_deployed() else "/openapi.json")

app.add_middleware(BodyLimitMiddleware)
app.middleware("http")(add_security_headers)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins.split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Global exception handlers ─────────────────────────────────────────────────

@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    """Return human-readable validation errors instead of raw Pydantic detail."""
    errors = []
    for err in exc.errors():
        field = " → ".join(str(loc) for loc in err["loc"] if loc != "body")
        errors.append(f"{field}: {err['msg']}" if field else err["msg"])
    return JSONResponse(
        status_code=422,
        content={"detail": "; ".join(errors) or "Invalid request body"},
    )


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    """Ensure all HTTP errors return consistent JSON."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": str(exc.detail)},
    )


@app.exception_handler(InvalidId)
async def invalid_id_handler(request: Request, exc: InvalidId):
    """A malformed id in a URL is a missing resource, not a server fault."""
    return JSONResponse(status_code=404, content={"detail": "Not found."})


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    """Catch-all for unexpected server errors — log, email alert, return generic 500."""
    tb = traceback.format_exc()
    logger.error(
        "Unhandled exception on %s %s\n%s",
        request.method,
        request.url.path,
        tb,
    )
    # Fire-and-forget alert email — never blocks the error response
    import asyncio
    from services.email_service import send_error_alert
    # The route pattern, not the URL: ids in the path would defeat the alert cooldown.
    route = getattr(request.scope.get("route"), "path", request.url.path)
    asyncio.create_task(send_error_alert(request.method, route, exc, tb))

    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected server error occurred. Please try again or contact support."},
    )


# ── Routers ────────────────────────────────────────────────────────────────────

app.include_router(auth.router, prefix="/api")
app.include_router(resume.router, prefix="/api")
app.include_router(profile.router, prefix="/api")
app.include_router(job_description.router, prefix="/api")
app.include_router(generate.router, prefix="/api")
app.include_router(export.router, prefix="/api")
app.include_router(professions.router, prefix="/api")
app.include_router(jobs.router, prefix="/api")
app.include_router(account.router, prefix="/api")
app.include_router(catalog.router, prefix="/api")
app.include_router(resume_library.router, prefix="/api")
app.include_router(job_alerts.router, prefix="/api")
app.include_router(linkedin.router, prefix="/api")
app.include_router(config_router.router, prefix="/api")
app.include_router(cv_templates.router, prefix="/api")
app.include_router(cover_letter_router, prefix="/api")
app.include_router(interview_prep_router, prefix="/api")
app.include_router(salary_router, prefix="/api")
app.include_router(resume_share_router, prefix="/api")
app.include_router(applications_router, prefix="/api")
app.include_router(graph_runs_router, prefix="/api")
# All superadmin endpoints (users, prompts, professions, system config,
# CV templates, scheduler audit, tier config) — grouped in routers/admin/.
app.include_router(admin_router, prefix="/api")


@app.get("/health")
async def health():
    # RAILWAY_GIT_COMMIT_SHA is injected by Railway — exposing it makes
    # "which build is live" externally verifiable (empty when run locally).
    return {
        "status": "ok",
        "app": "CVTailora",
        "commit": os.getenv("RAILWAY_GIT_COMMIT_SHA", "")[:12],
    }
