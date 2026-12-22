import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.config import settings
from app.database import engine, Base
from app.api.v1.router import v1_router

# Import all models so they register with Base
import app.models  # noqa

# Import skills to register them with the skill registry
import app.services.agent.skills  # noqa


# Idempotent column additions for tables that pre-date the column. Postgres
# 9.6+ supports ADD COLUMN IF NOT EXISTS. We use this in lieu of alembic
# while the project is still pre-production.
_COLUMN_UPGRADES: list[str] = [
    "ALTER TABLE published_articles ADD COLUMN IF NOT EXISTS deck VARCHAR(400)",
    "ALTER TABLE published_articles ADD COLUMN IF NOT EXISTS key_takeaways JSONB",
    "ALTER TABLE published_articles ADD COLUMN IF NOT EXISTS reading_time_minutes INTEGER",
    "ALTER TABLE published_articles ADD COLUMN IF NOT EXISTS hero_image_url TEXT",
    "ALTER TABLE published_articles ADD COLUMN IF NOT EXISTS hero_image_alt VARCHAR(400)",
    "ALTER TABLE published_articles ADD COLUMN IF NOT EXISTS hero_image_credit VARCHAR(200)",
    "ALTER TABLE published_articles ADD COLUMN IF NOT EXISTS hero_image_credit_url TEXT",
    "ALTER TABLE published_articles ADD COLUMN IF NOT EXISTS industry VARCHAR(50)",
    "CREATE INDEX IF NOT EXISTS ix_published_articles_industry ON published_articles (industry)",
    # fact_hash was originally UNIQUE; dedup is now policy-based with a
    # freshness window, so the constraint blocks stale-ancestor + fresh-
    # successor coexistence. Drop it if present, keep an index for lookup.
    "ALTER TABLE published_articles DROP CONSTRAINT IF EXISTS published_articles_fact_hash_key",
    "CREATE INDEX IF NOT EXISTS ix_published_articles_fact_hash ON published_articles (fact_hash)",
    "ALTER TABLE reports ADD COLUMN IF NOT EXISTS lint_findings JSONB",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS fye_annual VARCHAR(50)",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS fye_interim VARCHAR(50)",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS target_valuation DOUBLE PRECISION",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS valuation_date DATE",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS pinned_overrides JSONB DEFAULT '{}'::jsonb",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS pinned_cocos JSONB DEFAULT '{}'::jsonb",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS business_development_plan TEXT",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS industry_report_addendum TEXT",
    "ALTER TABLE reports ADD COLUMN IF NOT EXISTS citation_health JSONB",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS additional_revenue_streams JSONB DEFAULT '[]'::jsonb",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS target_valuation_basis VARCHAR(20) DEFAULT 'enterprise_value'",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS presentation_currency VARCHAR(8) DEFAULT 'USD'",
    # Eric 2026-10 — valuation versions, period-tagged uploads, report variants.
    "ALTER TABLE reports ADD COLUMN IF NOT EXISTS valuation_version_id UUID",
    "ALTER TABLE reports ADD COLUMN IF NOT EXISTS variant VARCHAR(30) DEFAULT 'standard'",
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS target_period VARCHAR(50)",
    "ALTER TABLE financial_figures ADD COLUMN IF NOT EXISTS review_note TEXT",
    "ALTER TABLE market_evidence ADD COLUMN IF NOT EXISTS suggested_value JSONB",
    "ALTER TABLE market_evidence ADD COLUMN IF NOT EXISTS suggested_display VARCHAR(200)",
    "ALTER TABLE market_evidence ADD COLUMN IF NOT EXISTS suggested_basis TEXT",
    "ALTER TABLE market_evidence ADD COLUMN IF NOT EXISTS suggested_impact JSONB",
    # Eric 2026-12 — latest financials (interim / annual) vs forecast.
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS start_date DATE",
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS months_covered INTEGER",
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS cumulative BOOLEAN",
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS basis VARCHAR(30)",
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS role VARCHAR(20)",
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS fx_to_model DOUBLE PRECISION",
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS one_off_items JSONB",
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS segments JSONB",
    "ALTER TABLE financial_periods ADD COLUMN IF NOT EXISTS feeds_model BOOLEAN NOT NULL DEFAULT true",
    "ALTER TABLE companies ADD COLUMN IF NOT EXISTS actuals_tracking JSONB DEFAULT '{}'::jsonb",
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Create tables
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for stmt in _COLUMN_UPGRADES:
            await conn.execute(text(stmt))
        # Reap orphaned report generations. Report generation runs as an
        # in-process background task; a deploy / reload / crash kills that task
        # mid-run and leaves the report wedged in "generating" forever (the UI
        # then polls a frozen progress bar). At startup no generation task can
        # be running, so any report still pending/generating is orphaned — fail
        # it cleanly so the analyst can regenerate instead of waiting forever.
        await conn.execute(text(
            "UPDATE reports SET status = 'failed', "
            "error_message = 'Generation was interrupted by a server restart — please regenerate.', "
            "progress_message = NULL "
            "WHERE status IN ('pending', 'generating')"
        ))
        # Same for the Eric 2026-10 background jobs: a Q&A change being
        # applied, answers being drafted, market searches in flight.
        await conn.execute(text(
            "UPDATE qa_items SET status = 'change_proposed', "
            "error = 'Applying was interrupted by a server restart — apply again.' "
            "WHERE status = 'applying'"
        ))
        await conn.execute(text(
            "UPDATE qa_batches SET status = 'answered', "
            "progress_message = 'Drafting was interrupted by a server restart — draft the remaining questions again.' "
            "WHERE status = 'answering'"
        ))
        await conn.execute(text(
            "UPDATE market_evidence SET assessment = 'failed', "
            "error = 'Interrupted by a server restart — re-check.' "
            "WHERE assessment = 'pending'"
        ))
    # Periods from before 2026-12 get their type, dates and role from the
    # label and sources. Figures and locks are not touched.
    try:
        from app.database import async_session
        from app.services.financials.store import fill_period_metadata
        async with async_session() as session:
            await fill_period_metadata(session)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("period metadata backfill failed")
    # Create upload dir
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    yield
    await engine.dispose()


app = FastAPI(
    title="Orionmano AI Advisory Platform",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(v1_router)

# Serve uploaded files (company logos, etc.) at /uploads so the frontend
# can display them without an extra auth round-trip.
os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=settings.UPLOAD_DIR), name="uploads")


@app.get("/health")
async def health():
    return {"status": "ok"}
