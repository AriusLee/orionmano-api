"""Confirmed historical figures (Eric 2026-10, items 1–2)."""

from __future__ import annotations

from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.database import get_db
from app.models.user import User
from app.services.financials import actuals, store
from app.services.financials.catalogue import normalize_period

router = APIRouter(prefix="/companies/{company_id}/financials", tags=["financials"])


@router.get("")
async def get_financials(
    company_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Every period and figure, with source document + page, open
    discrepancies and the amendment log."""
    return await store.table(db, company_id)


class PeriodCreate(BaseModel):
    label: str
    end_date: date | None = None


@router.post("/periods")
async def create_period(
    company_id: UUID,
    body: PeriodCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    try:
        p = await store.create_period(db, company_id, body.label, body.end_date)
    except store.FinancialsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"id": str(p.id), "label": p.label}


class LockBody(BaseModel):
    locked: bool
    reason: str | None = None


@router.post("/periods/{period_id}/lock")
async def lock_period(
    company_id: UUID,
    period_id: UUID,
    body: LockBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Lock a confirmed period (or unlock it, with a reason)."""
    try:
        p = await store.set_lock(db, company_id, period_id, body.locked, user.id, body.reason)
    except store.FinancialsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"id": str(p.id), "label": p.label, "locked": p.locked}


class FigureEdit(BaseModel):
    period_id: UUID
    line_item: str
    value: float | None = None
    reason: str | None = None
    currency: str | None = None
    unit: str | None = None
    source_page: str | None = None


@router.put("/figures")
async def edit_figure(
    company_id: UUID,
    body: FigureEdit,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Set or clear one figure by hand. Locked periods need a reason."""
    try:
        await store.edit_figure(
            db, company_id,
            period_id=body.period_id,
            line_item=body.line_item,
            value=body.value,
            reason=body.reason,
            user_id=user.id,
            currency=body.currency,
            unit=body.unit,
            source_page=body.source_page,
        )
    except store.FinancialsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


class ResolveBody(BaseModel):
    accept: bool
    reason: str | None = None


@router.post("/discrepancies/{discrepancy_id}/resolve")
async def resolve_discrepancy(
    company_id: UUID,
    discrepancy_id: UUID,
    body: ResolveBody,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Accept the document's value (logged as an amendment) or dismiss it."""
    try:
        d = await store.resolve_discrepancy(db, company_id, discrepancy_id, body.accept, user.id, body.reason)
    except store.FinancialsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"id": str(d.id), "status": d.status}


@router.post("/resync")
async def resync(
    company_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Re-read all extracted documents into unlocked periods. Locked periods
    and hand-entered figures are never changed; differences become discrepancies."""
    return await store.sync_company(db, company_id)


@router.get("/period-options")
async def period_options(
    company_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Periods offered by the upload form's "This document is for" picker."""
    data = await store.table(db, company_id)
    return [{"label": p["label"], "locked": p["locked"]} for p in data["periods"]]


@router.get("/normalize-period")
async def normalize(label: str, user: User = Depends(get_current_user)):
    norm, ptype, year = normalize_period(label)
    return {"label": norm, "period_type": ptype, "fiscal_year": year}


# ─── Latest financials vs forecast (Eric 2026-12) ────────────────────────────

class EntryFigure(BaseModel):
    line_item: str
    value: float | None = None
    source_document_id: UUID | None = None
    source_page: str | None = None


class OneOff(BaseModel):
    line: str
    amount: float
    note: str | None = None


class SegmentRevenue(BaseModel):
    name: str
    revenue: float | None = None


class LatestFinancials(BaseModel):
    # Optional so the check endpoint can answer while the form is being
    # filled; saving refuses without them.
    period_type: Literal["interim", "annual"] | None = None
    period_end: date | None = None
    period_start: date | None = None
    months_covered: int | None = None
    basis: str | None = None
    currency: str | None = None
    unit: str | None = None
    fx_to_model: float | None = None
    figures: list[EntryFigure] = []
    segments: list[SegmentRevenue] = []
    one_off_items: list[OneOff] = []
    lock: bool = True
    confirm_warnings: bool = False


@router.post("/latest/check")
async def check_latest(company_id: UUID, body: LatestFinancials, db: AsyncSession = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """Period code, months, pro-rata factor, errors and warnings. Saves nothing."""
    return await _guard(actuals.check_entry(db, company_id, body.model_dump()))


@router.post("/latest")
async def save_latest(company_id: UUID, body: LatestFinancials, db: AsyncSession = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Save a confirmed interim or annual actual. Never changes another
    period, a valuation input or a version."""
    p = await _guard(actuals.save_entry(db, company_id, body.model_dump(), user.id))
    return {"id": str(p.id), "label": p.label, "locked": p.locked, "fiscal_year": p.fiscal_year}


@router.get("/latest/prefill")
async def prefill_latest(company_id: UUID, document_id: UUID, label: str, db: AsyncSession = Depends(get_db),
                         user: User = Depends(get_current_user)):
    return await _guard(actuals.prefill(db, company_id, document_id, label))


@router.get("/actual-vs-forecast")
async def actual_vs_forecast(company_id: UUID, fiscal_year: int | None = None, db: AsyncSession = Depends(get_db),
                             user: User = Depends(get_current_user)):
    return await _guard(actuals.tracking(db, company_id, fiscal_year))


class TrackingSettings(BaseModel):
    pro_rata_basis: str | None = None
    manual_seasonality: dict[str, float] | None = None
    variance_bands: dict[str, float] | None = None
    forecast_source: str | None = None
    include_in_report: bool | None = None
    ev_change_limit: float | None = None
    # A version id, or "current"
    baseline_version: str | None = None


@router.patch("/tracking-settings")
async def tracking_settings(company_id: UUID, body: TrackingSettings, db: AsyncSession = Depends(get_db),
                            user: User = Depends(get_current_user)):
    return await _guard(actuals.update_settings(db, company_id, body.model_dump(exclude_unset=True)))


class CommentaryBody(BaseModel):
    fiscal_year: int | None = None


@router.post("/actual-vs-forecast/commentary")
async def write_commentary(company_id: UUID, body: CommentaryBody, db: AsyncSession = Depends(get_db),
                           user: User = Depends(get_current_user)):
    return await _guard(actuals.ai_commentary(db, company_id, body.fiscal_year))


class ExplanationBody(BaseModel):
    fiscal_year: int
    period_label: str
    key: str
    market_data: str | None = Field(None, max_length=4000)
    source: str | None = Field(None, max_length=1000)
    cause: str | None = None


@router.put("/actual-vs-forecast/explanation")
async def save_explanation(company_id: UUID, body: ExplanationBody, db: AsyncSession = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """Market data and its source for a result behind forecast. All fields empty removes it."""
    return await _guard(actuals.save_explanation(db, company_id, body.model_dump(), user.id))


@router.post("/actual-vs-forecast/workpaper")
async def actuals_workpaper(company_id: UUID, body: CommentaryBody, db: AsyncSession = Depends(get_db),
                            user: User = Depends(get_current_user)):
    return await _guard(actuals.workpaper_with_actuals(db, company_id, body.fiscal_year))


async def _guard(call):
    try:
        return await call
    except (actuals.ActualsError, store.FinancialsError) as e:
        raise HTTPException(status_code=400, detail=str(e))
