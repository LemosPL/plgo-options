"""FastAPI application factory."""

from __future__ import annotations

import sys
import os
from contextlib import asynccontextmanager

# Force UTF-8 on the process's own log streams before anything can write to
# them. The optimizer routinely prints diagnostics containing mathematical
# symbols ("existing_qty≠0", "σ", "Δ"), and on Windows stdout defaults to
# cp1252 — so a plain print() inside run_lp raised UnicodeEncodeError and took
# down the entire optimizer request with a bare 500. Log formatting must never
# be able to fail a run; errors="replace" guarantees it can't. No-op on Cloud
# Run, which is already UTF-8.
for _stream in (sys.stdout, sys.stderr):
    try:
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass  # a stream that refuses reconfiguration is not worth failing over

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from fastapi.templating import Jinja2Templates
from pathlib import Path

from plgo_options.data.database import init_db, close_db
from plgo_options.web.routes import market, pricing, strategies
from plgo_options.web.routes import positions
from plgo_options.web.routes import portfolio
from plgo_options.web.routes import trades
from plgo_options.web.routes import optimization
from plgo_options.web.routes import optimizer
from plgo_options.web.routes import execution
from plgo_options.web.routes import execution_bot
from plgo_options.web.routes import connector_api
from plgo_options.web.routes import holistic
from plgo_options.web.routes import collateral
from plgo_options.web.routes import reconciliation
from plgo_options.web.routes import deals
from plgo_options.web.routes import signals
from plgo_options.web.routes import perps
from plgo_options.web.routes import risk_report
from plgo_options.web.routes import forwards
from plgo_options.web.routes import sandbox
from plgo_options.web.routes import smile_recorder
from plgo_options.web.routes import quote_recorder
from plgo_options.web.routes import okx_recorder
from plgo_options.web.routes import agents as agents_routes
from plgo_options.agents.decisions import apply_pending as apply_decision_sheets
from plgo_options.agents.store import init_agent_tables
from plgo_options.execution.store import init_exec_tables
from plgo_options.web import auth as auth_mod
from plgo_options.config import SESSION_MAX_AGE_SECONDS, SESSION_SECRET

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await init_agent_tables()
    await init_exec_tables()
    await apply_decision_sheets()
    await auth_mod.init_auth_tables()
    yield
    await close_db()


def create_app() -> FastAPI:
    app = FastAPI(
        title="PLGO Options — ETH Pricing",
        version="0.1.0",
        description="Price ETH options & strategies using live Deribit data",
        lifespan=lifespan,
    )

    # API routes
    app.include_router(market.router, prefix="/api/market", tags=["market"])
    app.include_router(pricing.router, prefix="/api/pricing", tags=["pricing"])
    app.include_router(strategies.router, prefix="/api/strategies", tags=["strategies"])
    app.include_router(positions.router, prefix="/api/positions", tags=["positions"])
    app.include_router(portfolio.router, prefix="/api/portfolio", tags=["portfolio"])
    app.include_router(trades.router, prefix="/api/trades", tags=["trades"])
    app.include_router(optimization.router, prefix="/api/optimization", tags=["optimization"])
    app.include_router(optimizer.router, prefix="/api/optimizer", tags=["optimizer"])
    app.include_router(execution.router, prefix="/api/execution", tags=["execution"])
    app.include_router(execution_bot.router, prefix="/api/execution-bot", tags=["execution-bot"])
    app.include_router(connector_api.router, prefix="/api/connector", tags=["connector"])
    app.include_router(holistic.router, prefix="/api/holistic", tags=["holistic"])
    app.include_router(collateral.router, prefix="/api/collateral", tags=["collateral"])
    app.include_router(reconciliation.router, prefix="/api/reconciliation", tags=["reconciliation"])
    app.include_router(deals.router, prefix="/api/deals", tags=["deals"])
    app.include_router(signals.router, prefix="/api/signals", tags=["signals"])
    app.include_router(perps.router, prefix="/api/perps", tags=["perps"])
    app.include_router(risk_report.router, prefix="/api/risk-report", tags=["risk-report"])
    app.include_router(forwards.router, prefix="/api/forwards", tags=["forwards"])
    app.include_router(sandbox.router, prefix="/api/sandbox", tags=["sandbox"])
    app.include_router(smile_recorder.router, prefix="/api/smile-recorder", tags=["smile-recorder"])
    app.include_router(quote_recorder.router, prefix="/api/quote-recorder", tags=["quote-recorder"])
    app.include_router(okx_recorder.router, prefix="/api/okx-recorder", tags=["okx-recorder"])
    app.include_router(agents_routes.router, prefix="/api/agents", tags=["agents"])

    # Google Sign-In. Routes first, then the gate, then the session store:
    # Starlette runs middleware in reverse order of addition, so adding
    # SessionMiddleware last puts it outermost and request.session is
    # populated before AuthMiddleware looks at it.
    app.include_router(auth_mod.router, tags=["auth"])
    app.add_middleware(auth_mod.AuthMiddleware)
    app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET,
                       https_only=False, same_site="lax",
                       max_age=SESSION_MAX_AGE_SECONDS)

    # Static files (only mount if directory exists)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # Templates
    templates = Jinja2Templates(directory=TEMPLATES_DIR)

    @app.get("/api/version")
    async def version():
        """What is actually running.

        The badge used to read the ?v=N on app.js, which is hand-maintained:
        a change to any other file left it stale, so it reported a build that
        had nothing to do with what was deployed. Cloud Run sets K_REVISION in
        every container, so report that instead and the badge cannot lie.
        Public on purpose - it is the one thing you need before signing in to
        know whether the page you are looking at is cached.
        """
        return {
            "revision": os.environ.get("K_REVISION", "local"),
            "service": os.environ.get("K_SERVICE", "local"),
        }

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return templates.TemplateResponse(request=request, name="index.html")

    return app


app = create_app()
