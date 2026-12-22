"""Database tests run against a throwaway Postgres database, never the app's.

    createdb orionmano_test
    .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/python -m pytest
"""
import copy
import json
import os
import sys
import tempfile
import uuid
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://localhost:5432/orionmano_test")
if not TEST_DB.rsplit("/", 1)[-1].split("?")[0].endswith("_test"):
    raise RuntimeError("TEST_DATABASE_URL must name a database ending in _test")
# Set before the app reads its settings.
os.environ["DATABASE_URL"] = TEST_DB
os.environ["UPLOAD_DIR"] = tempfile.mkdtemp(prefix="orionmano-test-")
sys.path[:0] = [str(ROOT), str(ROOT / "valuation")]

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

from app.api.deps import get_current_user  # noqa: E402
from app.database import Base, async_session, engine  # noqa: E402
from app.main import app, lifespan  # noqa: E402
from app.models.company import Company  # noqa: E402
from app.models.financials import FinancialFigure, FinancialPeriod  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.valuation_model import versions  # noqa: E402

SAMPLE = json.loads((ROOT / "valuation" / "sample_inputs.json").read_text())
MONTH = {3: "31 March", 10: "31 October", 12: "31 December"}


def model_inputs(valuation_date="2025-12-31", y0=2000.0, y1=2400.0, streams=False) -> dict:
    """FY2025 base 2,000 and FY2026 forecast 2,400, in USD '000."""
    d = copy.deepcopy(SAMPLE)
    d["engagement"]["valuation_date"] = valuation_date
    d["currency"] = {"primary": "USD", "unit": "'000", "alt": "HKD", "fx_rate_alt": 7.8}
    p = d["projections"]
    p.update(revenue_y0=y0, nwc_y0=160.0, revenue_growth=[y1 / y0 - 1, 0.2, 0.15, 0.1, 0.08],
             gross_margin=[0.5] * 5, opex_pct_revenue=[0.2] * 5, capex_pct_revenue=[0.05] * 5,
             dep_pct_revenue=[0.04] * 5, nwc_pct_sales=[0.08] * 5,
             gross_profit_y0=1000.0, opex_y0=-400.0, ebitda_y0=600.0, ebit_y0=520.0, tax_y0=-88.4, net_income_y0=431.6)
    if streams:
        p["segments"] = [
            {"name": "Core", "start_year": 0, "revenue_y0": y0, "revenue_growth": list(p["revenue_growth"]), "gross_margin": [0.5] * 6, "source": "core"},
            {"name": "New App", "start_year": 2, "initial_revenue": 300.0, "revenue_growth": [0.1] * 5, "gross_margin": [0.5] * 6, "source": "additional_stream"},
        ]
    return d


@pytest_asyncio.fixture(scope="session", autouse=True)
async def _schema():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    async with lifespan(app):
        yield


@pytest_asyncio.fixture
async def db():
    async with async_session() as s:
        yield s


@pytest_asyncio.fixture
async def client():
    async with async_session() as s:
        user = User(email=f"{uuid.uuid4()}@example.com", name="Analyst", password_hash="x")
        s.add(user)
        await s.commit()
        await s.refresh(user)
    app.dependency_overrides[get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1", timeout=300) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _no_background_reports(monkeypatch):
    """A workpaper run starts a written report in the background; it calls an LLM."""
    async def skip(*a, **k):
        return None
    monkeypatch.setattr("app.services.report.generator.generate_report_bg", skip)


FIG = {
    "FY2025": {"revenue": 2000, "cogs": 1000, "gross_profit": 1000, "opex_total": 400, "ebitda": 600, "da": 80, "ebit": 520, "profit_before_tax": 520, "tax_expense": 90, "net_income": 430},
    "H1_2025": {"revenue": 800, "cogs": 400, "gross_profit": 400, "opex_total": 200, "ebitda": 200, "da": 40, "ebit": 160, "profit_before_tax": 160, "tax_expense": 28, "net_income": 132},
}


async def add_period(db, company_id, label, figures, *, locked=True, role=None, unit="'000", currency="USD", **kw):
    from app.services.financials.store import get_or_create_period
    p = await get_or_create_period(db, company_id, label)
    p.role = role
    p.locked = locked
    for k, v in kw.items():
        setattr(p, k, v)
    for line, value in figures.items():
        db.add(FinancialFigure(company_id=company_id, period_id=p.id, line_item=line, value=value, currency=currency,
                               unit=unit, unit_multiplier=1000.0 if unit == "'000" else 1.0, origin="manual"))
    await db.commit()
    await db.refresh(p)
    return p


async def make_company(db, *, fye=12, valuation_date="2025-12-31", streams=False, history=True, inputs=None):
    from compute import compute_summary
    c = Company(name=f"Test Co {uuid.uuid4().hex[:6]}", fye_annual=MONTH[fye], country="Singapore")
    db.add(c)
    await db.commit()
    inputs = inputs or model_inputs(valuation_date, streams=streams)
    await versions.record(db, company_id=c.id, trigger="generate",
                          run={"inputs": inputs, "summary": compute_summary(inputs)})
    if history:
        for label, figs in FIG.items():
            await add_period(db, c.id, label if label.startswith("FY") else code(label.split("_")[0], 2025, fye), figs, role="actual")
    return c


def code(tag, fy, fye):
    """An interim code carries the calendar year its last month falls in."""
    last = {"H1": 6, "9M": 9, "Q3": 9}[tag]
    return f"{tag}_{(fy * 12 + fye - 12 + last - 1) // 12}"


def entry(end, revenue, *, period_type="interim", months=6, unit="'000", currency="USD", **kw):
    figs = kw.pop("figures", {"revenue": revenue})
    return {"period_type": period_type, "period_end": str(end), "months_covered": months, "basis": kw.pop("basis", "management_accounts"),
            "currency": currency, "unit": unit, "figures": [{"line_item": k, "value": v} for k, v in figs.items()], **kw}


def row(result, key, basis=None):
    view = result if basis in (None, result["basis"]) else next(a for a in result["alternatives"] if a["basis"] == basis)
    return next(r for r in view["rows"] if r["key"] == key)
