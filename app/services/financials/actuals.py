"""Latest financials (interim / annual) against the valuation's forecast.

Loads the confirmed figures and the baseline valuation version, converts both
to the model's currency and unit, and hands them to services/financials/interim
for the arithmetic. Entering an actual never touches a valuation input, another
period or a version; only roll_forward() and rebase() create a version, and
only when the analyst asks for one.
"""

from __future__ import annotations

import copy
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings as app_settings
from app.models.company import Company
from app.models.document import Document
from app.models.financials import FinancialFigure, FinancialFigureAmendment, FinancialPeriod
from app.models.valuation_version import ValuationVersion
from app.services.financials import catalogue as cat
from app.services.financials import interim as im
from app.services.financials import store

logger = logging.getLogger(__name__)

BASES = ("management_accounts", "reviewed", "audited")
DEFAULTS: dict[str, Any] = {
    "pro_rata_basis": "seasonal_prior_year",
    "manual_seasonality": None,
    "variance_bands": dict(im.DEFAULT_BANDS),
    "baseline_version": None,
    "forecast_source": "model",
    "include_in_report": False,
    "ev_change_limit": 0.05,
}


NO_FYE = ("Set the company's financial year end (annual audit) in Settings first. "
          "Without it, interim figures could be compared with the wrong fiscal year.")


class ActualsError(ValueError):
    """A request the feature refuses, with a message for the analyst."""


# ─── Units ───────────────────────────────────────────────────────────────────

@dataclass
class ModelUnits:
    currency: str | None
    unit: str | None
    multiplier: float
    alt: str | None = None
    fx_alt: float | None = None  # units of `alt` per 1 of `currency`

    @classmethod
    def of(cls, inputs: dict) -> "ModelUnits":
        cu = (inputs or {}).get("currency") or {}
        try:
            fx = float(cu.get("fx_rate_alt") or 0) or None
        except (TypeError, ValueError):
            fx = None
        return cls(cat.normalize_currency(cu.get("primary")), cu.get("unit"), cat.unit_multiplier(cu.get("unit")),
                   cat.normalize_currency(cu.get("alt")), fx)

    def valuation_rate(self, currency: str | None) -> float | None:
        """Model currency per 1 of `currency`, at the rate the valuation uses."""
        if not currency or not self.currency or currency == self.currency:
            return 1.0
        return 1 / self.fx_alt if currency == self.alt and self.fx_alt else None

    def convert(self, value: float | None, multiplier: float | None, currency: str | None,
                period_rate: float | None = None) -> float | None:
        rate = self.valuation_rate(currency) or period_rate
        if value is None or rate is None:
            return None
        return value * (multiplier or 1.0) * rate / (self.multiplier or 1.0)


async def model_units(db: AsyncSession, company_id: uuid.UUID) -> ModelUnits | None:
    from app.services.valuation_model import versions
    v = await versions.active_version(db, company_id)
    return ModelUnits.of(v.inputs) if v is not None else None


# ─── Settings ────────────────────────────────────────────────────────────────

def read_settings(company: Company) -> dict[str, Any]:
    raw = company.actuals_tracking or {}
    out = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS and v is not None}}
    out["variance_bands"] = {**im.DEFAULT_BANDS, **(raw.get("variance_bands") or {})}
    return out


async def _company(db: AsyncSession, company_id: uuid.UUID) -> Company:
    c = (await db.execute(select(Company).where(Company.id == company_id))).scalar_one_or_none()
    if c is None:
        raise ActualsError("Company not found")
    return c


async def update_settings(db: AsyncSession, company_id: uuid.UUID, changes: dict[str, Any]) -> dict[str, Any]:
    from app.services.valuation_model import versions
    company = await _company(db, company_id)
    cur = dict(company.actuals_tracking or {})
    if "pro_rata_basis" in changes:
        if changes["pro_rata_basis"] not in ("seasonal_prior_year", "time", "manual"):
            raise ActualsError("Pro-rata basis must be seasonal_prior_year, time or manual")
        cur["pro_rata_basis"] = changes["pro_rata_basis"]
    if "manual_seasonality" in changes:
        shares = changes["manual_seasonality"] or {}
        for k, v in shares.items():
            if not re.fullmatch(r"Q[1-4]|H[12]|\d{1,2}M", str(k)) or not isinstance(v, (int, float)) or not 0 < v < 1:
                raise ActualsError("A manual share is a fraction between 0 and 1 for a period such as H1, 9M or Q3")
        cur["manual_seasonality"] = shares or None
    if "variance_bands" in changes:
        b = {**im.DEFAULT_BANDS, **(changes["variance_bands"] or {})}
        if not 0 < b["on_track"] < b["watch"]:
            raise ActualsError("The on-track band must be above 0 and below the watch band")
        cur["variance_bands"] = {"on_track": float(b["on_track"]), "watch": float(b["watch"])}
    if "forecast_source" in changes:
        if changes["forecast_source"] not in ("model", "management"):
            raise ActualsError("Forecast source must be model or management")
        cur["forecast_source"] = changes["forecast_source"]
    if "include_in_report" in changes:
        cur["include_in_report"] = bool(changes["include_in_report"])
    if "ev_change_limit" in changes:
        limit = float(changes["ev_change_limit"] or 0)
        if not 0 < limit < 1:
            raise ActualsError("The EV change limit must be between 0% and 100%")
        cur["ev_change_limit"] = limit
    if "baseline_version" in changes:
        v = None
        if changes["baseline_version"] == "current":
            v = await versions.active_version(db, company_id)
        elif changes["baseline_version"]:
            v = await versions.get_version(db, company_id, uuid.UUID(str(changes["baseline_version"])))
        if v is None:
            raise ActualsError("Version not found")
        if (v.inputs or {}).get("roll_forward"):
            raise ActualsError("A roll-forward already contains actuals, so it can't be the baseline")
        cur["baseline_version"] = str(v.id)
    company.actuals_tracking = cur
    await db.commit()
    return read_settings(company)


async def baseline_version(db: AsyncSession, company: Company) -> ValuationVersion | None:
    """The version actuals are compared against: the frozen one, else the
    current version (without any roll-forward in it)."""
    from app.services.valuation_model import versions
    frozen = read_settings(company)["baseline_version"]
    if frozen:
        v = await versions.get_version(db, company.id, uuid.UUID(str(frozen)))
        if v is not None:
            return v
    return await versions.active_version(db, company.id)


def _strip(inputs: dict | None) -> dict:
    return {k: v for k, v in (inputs or {}).items() if k != "roll_forward"}


# ─── Loading periods ─────────────────────────────────────────────────────────

_BALANCE = ("cash", "accounts_receivable", "inventory", "accounts_payable", "short_term_debt", "long_term_debt",
            "bank_borrowings", "total_current_assets", "total_current_liabilities")


def to_period(p: FinancialPeriod, units: ModelUnits) -> im.Period | None:
    """A stored period in model currency and unit, at the valuation's FX rate."""
    figs = [f for f in p.figures if f.value is not None]
    if not figs or p.fiscal_year is None:
        return None
    win = im.window_for_label(p.label)
    if win is None:
        return None
    raw: dict[str, float | None] = {}
    missing: set[str] = set()
    effect_ratio = None
    for f in figs:
        v = units.convert(f.value, f.unit_multiplier, f.currency, p.fx_to_model)
        if v is None:
            missing.add(f.currency or "?")
            continue
        raw[f.line_item] = v
        base = units.valuation_rate(f.currency)
        if base and p.fx_to_model and f.currency != units.currency:
            effect_ratio = p.fx_to_model / base - 1
    lines, derived, notes = im.standard_lines(raw)
    if missing:
        notes.append(f"{p.label}: no {', '.join(sorted(missing))} to {units.currency} rate, so those figures are left out.")
    if not lines:
        return None
    head = next((f for f in figs if f.line_item == "revenue"), figs[0])

    def conv(v: Any) -> float:
        return units.convert(float(v or 0), head.unit_multiplier, head.currency, p.fx_to_model) or 0.0

    bal = {k: raw[k] for k in _BALANCE if raw.get(k) is not None}
    balance: dict[str, float] = {}
    if {"accounts_receivable", "inventory", "accounts_payable"} & set(bal):
        balance["nwc"] = abs(bal.get("accounts_receivable", 0)) + abs(bal.get("inventory", 0)) - abs(bal.get("accounts_payable", 0))
    if "cash" in bal:
        debt = [abs(bal[k]) for k in ("short_term_debt", "long_term_debt") if k in bal] or [abs(bal.get("bank_borrowings", 0))]
        balance["net_debt"] = sum(debt) - abs(bal["cash"])
    return im.Period(
        label=p.label, fiscal_year=p.fiscal_year, a=win[0], b=win[1], lines=lines, annual=p.period_type == "annual",
        flagged=any(f.review_note for f in figs), derived=derived,
        capex=abs(raw["capex"]) if raw.get("capex") is not None else None,
        one_offs=[{**o, "amount": conv(o.get("amount"))} for o in p.one_off_items or []],
        segments={str(s.get("name")): conv(s.get("revenue")) for s in p.segments or [] if s.get("revenue") is not None},
        fx_effect={k: v * effect_ratio for k, v in lines.items()} if effect_ratio else {},
        notes=notes, balance=balance,
    )


@dataclass
class Context:
    company: Company
    settings: dict[str, Any]
    version: ValuationVersion | None
    units: ModelUnits
    fye: int
    valuation_boundary: int | None
    valuation_date: date | None
    actuals: list[im.Period]
    management: dict[int, im.Period]
    projections: dict | None
    inputs: dict
    summary: dict | None

    def model(self, fy: int) -> im.Forecast | None:
        if self.projections is None or self.valuation_boundary is None:
            return None
        return im.model_forecast(fy, self.fye, self.valuation_boundary, self.inputs, self.projections)

    def stored(self, fy: int) -> im.Forecast | None:
        p = self.management.get(fy)
        return im.Forecast(lines=p.lines, streams=p.segments, capex=p.capex, source="management",
                           label=f"{p.label} (management projections)") if p else None

    def forecast(self, fy: int) -> im.Forecast | None:
        first, second = (self.stored, self.model) if self.settings["forecast_source"] == "management" else (self.model, self.stored)
        return first(fy) or second(fy)


def _parse_date(v: Any) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


async def load(db: AsyncSession, company_id: uuid.UUID, version: ValuationVersion | None = None) -> Context:
    # model_io puts backend/valuation (the DCF engine) on the import path.
    from app.services.valuation_model import model_io  # noqa: F401
    from compute import compute_summary  # type: ignore

    await store.ensure_synced(db, company_id)
    await store.fill_period_metadata(db, company_id)
    company = await _company(db, company_id)
    fye = im.fye_month(company.fye_annual)
    if fye is None:
        raise ActualsError(NO_FYE)
    version = version or await baseline_version(db, company)
    inputs = _strip(version.inputs) if version else {}
    summary = None
    if inputs:
        try:
            summary = compute_summary(inputs)
        except Exception as e:
            logger.warning("baseline model could not be computed for %s: %s", company_id, e)
    rows = (await db.execute(select(FinancialPeriod).where(FinancialPeriod.company_id == company_id))).scalars().all()
    if inputs:
        units = ModelUnits.of(inputs)
    else:
        # No valuation yet: show the figures in the latest period's own units.
        latest = max((p for p in rows if p.figures), key=lambda p: (p.end_date or date.min), default=None)
        f = latest.figures[0] if latest else None
        units = ModelUnits(f.currency if f else None, f.unit if f else None, (f.unit_multiplier or 1.0) if f else 1.0)
    vd = _parse_date((inputs.get("engagement") or {}).get("valuation_date")) or company.valuation_date
    actuals, management = [], {}
    for p in rows:
        conv = to_period(p, units)
        if conv is None:
            continue
        if p.role == "forecast":
            if conv.annual:
                management[conv.fiscal_year] = conv
        else:
            actuals.append(conv)
    # FY2026 and FY2026A can't both be actuals, but guard: the one entered as
    # the actual wins.
    seen: dict[tuple, im.Period] = {}
    for p in sorted(actuals, key=lambda x: x.label.endswith("A")):
        seen[(p.fiscal_year, p.a, p.b)] = p
    return Context(company, read_settings(company), version, units, fye,
                   im.boundary(vd) if vd else None, vd, list(seen.values()), management,
                   summary["projections"] if summary else None, inputs, summary)


# ─── Actual vs forecast ──────────────────────────────────────────────────────

async def tracking(db: AsyncSession, company_id: uuid.UUID, fiscal_year: int | None = None,
                   version: ValuationVersion | None = None) -> dict[str, Any]:
    """Everything the Actual vs Forecast tab shows. Computed on the fly; reads only."""
    ctx = await load(db, company_id, version)
    result = _track(ctx, fiscal_year)
    from app.services.valuation_model import versions
    active = await versions.active_version(db, company_id)
    v = ctx.version
    rolled = active is not None and bool((active.inputs or {}).get("roll_forward"))
    out: dict[str, Any] = {
        # The mode is a fact about the current version, not a stored switch.
        "settings": {**ctx.settings, "mode": "roll_forward" if rolled else "tracking_only"},
        "currency": ctx.units.currency, "unit": ctx.units.unit,
        "fye": im.month_last(im.fy_start(2026, ctx.fye)).strftime("%-d %B"),
        "baseline": {
            "id": str(v.id), "version_no": v.version_no, "ev": v.ev, "equity_value": v.equity_value,
            "valuation_date": ctx.valuation_date.isoformat() if ctx.valuation_date else None,
            "is_current": active is not None and active.id == v.id,
            "same_model_as_current": active is not None and _strip(active.inputs) == _strip(v.inputs),
            "frozen": bool(ctx.settings["baseline_version"]),
        } if v else None,
        "current": {
            "id": str(active.id), "version_no": active.version_no, "ev": active.ev, "equity_value": active.equity_value,
            "trigger": active.trigger,
            "roll_forward": (active.inputs or {}).get("roll_forward"),
        } if active else None,
        # The entry form lists these before anything is typed.
        "stream_names": _stream_names(ctx),
        "mapping": _mapping(ctx),
        "checks": _checks(ctx),
        "result": result,
    }
    if result:
        out["commentary"] = commentary(result, ctx.units)
        saved = (ctx.company.actuals_tracking or {}).get("ai_commentary") or {}
        if saved.get("key") == _commentary_key(result):
            out["ai_commentary"] = saved.get("bullets")
    return out


def _track(ctx: Context, fiscal_year: int | None = None) -> dict[str, Any] | None:
    if fiscal_year is None:
        # The year in progress: the latest with an actual that the forecast covers.
        covered = [p.fiscal_year for p in ctx.actuals if ctx.forecast(p.fiscal_year)]
        fiscal_year = max(covered) if covered else None
    streams = [str(s.get("name")) for s in ctx.company.additional_revenue_streams or [] if isinstance(s, dict) and s.get("name")]
    r = im.track(ctx.actuals, ctx.forecast, ctx.settings, fiscal_year, streams)
    if r is not None:
        v = ctx.version
        r["currency"], r["unit"] = ctx.units.currency, ctx.units.unit
        r["baseline_label"] = f"v{v.version_no}" if v else None
        r["has_model_forecast"] = ctx.model(r["fiscal_year"]) is not None
        r["has_management_forecast"] = ctx.stored(r["fiscal_year"]) is not None
        r["explanations"] = _explanations(ctx, r)
    return r


# ─── Why a result is behind ──────────────────────────────────────────────────

CAUSES = {"external": "External", "company": "Company-specific", "both": "Both"}


def _explanation_period(r: dict[str, Any]) -> str:
    return f"FY{r['fiscal_year']}:{r['period_label']}"


def _explainable(r: dict[str, Any]) -> dict[str, str]:
    """{key: label} of every result a comment can be attached to."""
    return {**{x["key"]: x["label"] for x in r["rows"]},
            **{f"stream:{im.norm_stream(s['name'])}": s["name"] for s in r["streams"]}}


def _explanations(ctx: Context, r: dict[str, Any]) -> list[dict[str, Any]]:
    """Market data the analyst recorded for this period, in table order."""
    saved = ((ctx.company.actuals_tracking or {}).get("explanations") or {}).get(_explanation_period(r)) or {}
    return [{"key": k, "label": label, "cause_label": CAUSES.get(saved[k].get("cause") or ""), **saved[k]}
            for k, label in _explainable(r).items() if k in saved]


async def save_explanation(db: AsyncSession, company_id: uuid.UUID, body: dict[str, Any], user_id: uuid.UUID | None) -> dict[str, Any]:
    """Store, change or (with every field empty) remove the market data that
    explains one result. No figure, valuation input or version changes."""
    r = _track(await load(db, company_id), body["fiscal_year"])
    if r is None or r["fiscal_year"] != body["fiscal_year"] or r["period_label"] != body["period_label"]:
        raise ActualsError("The latest period has changed. Reload the page and try again.")
    if body["key"] not in _explainable(r):
        raise ActualsError("That line is not in the comparison")
    text, source = (body.get("market_data") or "").strip(), (body.get("source") or "").strip()
    cause = body.get("cause") or None
    if cause is not None and cause not in CAUSES:
        raise ActualsError("Cause must be external, company or both")
    if (text or source or cause) and not (text and source):
        raise ActualsError("Enter both the market data and its source")
    # Locked so two people saving comments at once don't overwrite each other.
    company = (await db.execute(select(Company).where(Company.id == company_id).with_for_update()
                                .execution_options(populate_existing=True))).scalar_one()
    raw = dict(company.actuals_tracking or {})
    by_period = dict(raw.get("explanations") or {})
    lines = dict(by_period.get(_explanation_period(r)) or {})
    if text:
        lines[body["key"]] = {"market_data": text, "source": source, "cause": cause, "updated_by": str(user_id) if user_id else None,
                              "updated_at": datetime.now(timezone.utc).isoformat()}
    else:
        lines.pop(body["key"], None)
    by_period[_explanation_period(r)] = lines
    company.actuals_tracking = {**raw, "explanations": {k: v for k, v in by_period.items() if v}}
    await db.commit()
    return {"ok": True}


def _stream_names(ctx: Context) -> list[str]:
    """The company's revenue streams: the model's own, then the configured ones."""
    names: dict[str, str] = {}
    model = [s.get("name") for s in (ctx.projections or {}).get("by_segment") or []]
    configured = [s.get("name") for s in ctx.company.additional_revenue_streams or [] if isinstance(s, dict)]
    for n in [*model, *configured]:
        if n:
            names.setdefault(im.norm_stream(str(n)), str(n))
    return list(names.values())


def _mapping(ctx: Context) -> list[dict[str, Any]]:
    """Which months and fiscal years each model year covers."""
    if ctx.valuation_boundary is None or ctx.projections is None:
        return []
    out = []
    for y in range(1, len(ctx.projections["revenue"])):
        s, e = im.y_window(y, ctx.valuation_boundary)
        parts, i = [], s
        while i < e:
            fy = im.fiscal_year_of(i + 1, ctx.fye)
            end = min(e, im.fy_start(fy, ctx.fye) + 12)
            parts.append({"fiscal_year": fy, "months": end - i, "from": im.month_first(i).isoformat(), "to": im.month_last(end).isoformat()})
            i = end
        out.append({"y": y, "from": im.month_first(s).isoformat(), "to": im.month_last(e).isoformat(), "fiscal_years": parts})
    return out


def _checks(ctx: Context) -> list[dict[str, Any]]:
    """Y0 that is neither the last full year nor the deterministic LTM."""
    y0 = (ctx.inputs.get("projections") or {}).get("revenue_y0")
    if not isinstance(y0, (int, float)) or not y0 or ctx.valuation_boundary is None or ctx.inputs.get("rebase"):
        return []
    best: tuple[int, im.Period, float] | None = None
    last_fy: float | None = None
    for fy in sorted({p.fiscal_year for p in ctx.actuals}):
        fs = im.fy_start(fy, ctx.fye)
        full = im.window(ctx.actuals, fy, 0, 12)
        if full is not None and fs + 12 <= ctx.valuation_boundary and "revenue" in full.lines:
            last_fy = full.lines["revenue"]
        for b in range(1, 13):
            w = im.window(ctx.actuals, fy, 0, b)
            if w is None or fs + b > ctx.valuation_boundary:
                continue
            ltm = im.ltm_lines(w, im.window(ctx.actuals, fy - 1, 0, 12), im.window(ctx.actuals, fy - 1, 0, b)).get("revenue")
            if ltm and (best is None or fs + b > best[0]):
                best = (fs + b, w, ltm)
    if best is None:
        return []
    _, w, ltm = best
    off = (y0 - ltm) / abs(ltm)
    if abs(off) <= 0.02 or (last_fy and abs(y0 - last_fy) <= 0.02 * abs(last_fy)):
        return []
    return [{
        "code": "y0_not_ltm", "severity": "warning",
        "message": (f"Base-year revenue in the model is {y0:,.0f}, but the last twelve months to {w.label} are {ltm:,.0f} "
                    f"({off:+.1%}), and it isn't the last full year either. No formula supports the figure; "
                    "re-base the valuation to use the calculated one."),
        "data": {"y0": y0, "ltm": ltm, "difference_pct": off, "period": w.label},
    }]


# ─── Entering a period ───────────────────────────────────────────────────────

_FLOWS = ("revenue", "cogs", "gross_profit", "opex_total", "ebitda", "ebit", "net_income")


async def check_entry(db: AsyncSession, company_id: uuid.UUID, body: dict[str, Any]) -> dict[str, Any]:
    """What the form shows before saving: the derived period, blocking errors
    and warnings. Writes nothing."""
    company = await _company(db, company_id)
    fye = im.fye_month(company.fye_annual)
    if fye is None:
        return {"errors": [NO_FYE], "warnings": [], "derived": None, "converted": []}
    out: dict[str, Any] = {"errors": [], "warnings": [], "derived": None, "converted": []}
    end = body.get("period_end")
    if end is None:
        out["errors"].append("Enter the period end date")
        return out
    try:
        d = im.derive_period(body.get("period_type") or "", end, fye, body.get("period_start"), body.get("months_covered"))
    except im.InterimError as e:
        out["errors"].append(str(e))
        return out

    rows = {p.label: p for p in (await db.execute(
        select(FinancialPeriod).where(FinancialPeriod.company_id == company_id))).scalars().all()}
    held = rows.get(d["label"])
    if held is not None and held.role == "forecast":
        d["label"] += "A"
        held = rows.get(d["label"])
        out["warnings"].append(f"{d['label'][:-1]} already holds the forecast. The actual is saved next to it as {d['label']}; the forecast is kept.")
    if held is not None:
        if held.locked:
            out["errors"].append(f"{held.label} is locked. Correct single figures on the grid, with a reason.")
        elif any(f.origin == "manual" for f in held.figures):
            out["errors"].append(f"{held.label} is already entered. Correct single figures on the grid.")
    if end > date.today():
        out["warnings"].append(f"The period ends on {end.strftime('%d %b %Y')}, which is in the future.")

    if body.get("basis") not in (None, *BASES):
        out["errors"].append("Basis must be management accounts, reviewed or audited")
    currency = cat.normalize_currency(body.get("currency"))
    unit = body.get("unit")
    mult = cat.unit_multiplier(unit)
    rate = body.get("fx_to_model")
    if rate is not None and rate <= 0:
        out["errors"].append("The FX rate must be above 0")
    if not currency:
        out["errors"].append("State the currency")
    if unit in (None, ""):
        out["errors"].append("State the unit")
    figures = {f["line_item"]: f.get("value") for f in body.get("figures") or [] if f.get("value") is not None}
    if not figures:
        out["errors"].append("Enter at least one figure")

    version = await baseline_version(db, company)
    units = ModelUnits.of(version.inputs) if version else None
    out["model_units"] = {"currency": units.currency, "unit": units.unit} if units else None
    known = units.valuation_rate(currency) if units else None
    out["valuation_rate"] = known
    if units and currency and known is None and not rate:
        out["errors"].append(f"The valuation has no {currency} to {units.currency} rate. Enter the FX rate.")
    if units:
        out["converted"] = [{"line_item": k, "value": units.convert(v, mult, currency, rate)} for k, v in figures.items() if k in _FLOWS]
    d["factors"] = await _entry_factors(db, company_id, d)

    # Same type, most recent before this one: a change of unit or currency is
    # the usual sign of a typing slip.
    prior_same = max((p for p in rows.values() if p.period_type == d["period_type"] and p.role != "forecast" and p.figures
                      and p.label != d["label"] and p.end_date and p.end_date < d["period_end"]),
                     key=lambda p: p.end_date, default=None)
    if prior_same is not None and currency and unit:
        f = prior_same.figures[0]
        was, now = f"{f.currency or ''} {f.unit or 'units'}".strip(), f"{currency} {unit}"
        if (f.currency and f.currency != currency) or (f.unit_multiplier or 1.0) != mult:
            conv = units.convert(figures.get("revenue"), mult, currency, rate) if units else None
            shown = f" Revenue converts to {units.currency} {conv:,.0f} {units.unit or ''}." if conv is not None else ""
            out["warnings"].append(f"{prior_same.label} was entered in {was}; this is {now}.{shown}")

    same = next((p for p in rows.values() if p.fiscal_year == d["fiscal_year"] - 1 and p.role != "forecast"
                 and im.window_for_label(p.label) == (d["a"], d["b"])), None)
    prev = next((f for f in same.figures if f.line_item == "revenue"), None) if same else None
    if prev is not None and prev.value and figures.get("revenue") is not None:
        u = units or ModelUnits(currency, None, 1.0)
        a = u.convert(figures["revenue"], mult, currency, rate)
        b = u.convert(prev.value, prev.unit_multiplier, prev.currency, same.fx_to_model)
        if a is not None and b and abs(a - b) > 0.5 * abs(b):
            out["warnings"].append(
                f"Revenue is {(a - b) / abs(b):+,.0%} against {same.label} ({b:,.0f} to {a:,.0f} {u.currency or ''} {u.unit or ''}). "
                "Check the unit.".replace("  ", " "))

    checks = store._subtotal_checks({
        k: FinancialFigure(line_item=k, value=v, currency=currency, unit_multiplier=mult) for k, v in figures.items()})
    out["warnings"] += [f"{cat.item_for(k).label}: {why}" for k, why in checks.items()]
    segs = [s for s in body.get("segments") or [] if s.get("revenue") is not None]
    if segs and figures.get("revenue"):
        gap = figures["revenue"] - sum(s["revenue"] for s in segs)
        if abs(gap) > max(1.0, 0.005 * abs(figures["revenue"])):
            out["warnings"].append(f"Revenue by stream adds up to {figures['revenue'] - gap:,.0f}, not {figures['revenue']:,.0f}.")
    figs = [{"line_item": k, "value": v, "label": cat.item_for(k).label, "statement": cat.item_for(k).statement} for k, v in figures.items()]
    out["one_off_suggestions"] = im.suggest_one_offs(figs, figures.get("revenue"))
    out["derived"] = {**d, "period_start": d["period_start"].isoformat(), "period_end": d["period_end"].isoformat()}
    return out


async def _entry_factors(db: AsyncSession, company_id: uuid.UUID, d: dict[str, Any]) -> list[dict[str, Any]]:
    """Pro-rata factor per basis for a period about to be entered."""
    if d["period_type"] == "annual":
        return [{"basis": "annual", "label": im.BASIS_LABELS["annual"], "factor": 1.0, "used": True, "reason": None}]
    ctx = await load(db, company_id)
    w = im.Period("new", d["fiscal_year"], d["a"], d["b"], {})
    fc = ctx.forecast(d["fiscal_year"])
    prior_fy = im.window(ctx.actuals, d["fiscal_year"] - 1, 0, 12)
    prior_w = im.window(ctx.actuals, d["fiscal_year"] - 1, d["a"], d["b"])
    used, others, notes = im.choose_shares(w, prior_fy, prior_w, fc.lines.get("revenue") if fc else None, ctx.settings)
    return [{"basis": s.basis, "label": im.BASIS_LABELS[s.basis], "factor": s.revenue, "used": s is used,
             "reason": " ".join(notes) if s is used and notes else None} for s in (used, *others)]


async def save_entry(db: AsyncSession, company_id: uuid.UUID, body: dict[str, Any], user_id: uuid.UUID | None) -> FinancialPeriod:
    """Store a confirmed actual period. Adds or completes that one period and
    nothing else: no other figure, lock, valuation input or version changes."""
    from app.services.valuation_model import versions
    if body.get("months_covered") is None:
        raise ActualsError("Months covered is required")
    if body.get("basis") not in BASES:
        raise ActualsError("Choose the basis: management accounts, reviewed or audited")
    check = await check_entry(db, company_id, body)
    if check["errors"]:
        raise ActualsError(" ".join(check["errors"]))
    if check["warnings"] and not body.get("confirm_warnings"):
        raise ActualsError("Confirm the warnings before saving: " + " ".join(check["warnings"]))
    d = check["derived"]
    currency, unit = cat.normalize_currency(body["currency"]), body["unit"]
    mult = cat.unit_multiplier(unit)
    for o in body.get("one_off_items") or []:
        if not o.get("line") or not isinstance(o.get("amount"), (int, float)):
            raise ActualsError("Each one-off item needs a line and an amount")

    company = await _company(db, company_id)
    baseline = await baseline_version(db, company)
    ctx_date = _parse_date(((baseline.inputs if baseline else {}) or {}).get("engagement", {}).get("valuation_date")) or company.valuation_date
    period = (await db.execute(select(FinancialPeriod).where(
        FinancialPeriod.company_id == company_id, FinancialPeriod.label == d["label"]))).scalar_one_or_none()
    if period is None:
        period = FinancialPeriod(company_id=company_id, label=d["label"], figures=[])
        db.add(period)
    end = date.fromisoformat(d["period_end"])
    period.period_type = d["period_type"]
    period.fiscal_year = d["fiscal_year"]
    period.start_date, period.end_date = date.fromisoformat(d["period_start"]), end
    period.months_covered, period.cumulative = d["months_covered"], d["cumulative"]
    period.basis, period.role = body["basis"], "actual"
    period.fx_to_model = body.get("fx_to_model")
    period.one_off_items = [{"line": o["line"], "amount": o["amount"], "note": o.get("note") or ""} for o in body.get("one_off_items") or []]
    period.segments = [{"name": s["name"], "revenue": s["revenue"]} for s in body.get("segments") or [] if s.get("revenue") is not None]
    # A year that closed after the valuation date tracks the forecast; it only
    # becomes model history through a re-base.
    period.feeds_model = not (d["period_type"] == "annual" and baseline is not None
                              and (ctx_date is None or end > im.month_last(im.boundary(ctx_date))))
    await db.flush()

    doc_ids = {f.get("source_document_id") for f in body.get("figures") or [] if f.get("source_document_id")}
    if doc_ids:
        own = set((await db.execute(select(Document.id).where(Document.company_id == company_id, Document.id.in_(doc_ids)))).scalars().all())
        if own != doc_ids:
            raise ActualsError("A source document does not belong to this company")
    by_key = {f.line_item: f for f in period.figures}
    for item in body.get("figures") or []:
        if item.get("value") is None:
            continue
        key = item["line_item"]
        fig, old = by_key.get(key), None
        if fig is None:
            fig = FinancialFigure(company_id=company_id, period_id=period.id, line_item=key)
            db.add(fig)
            period.figures.append(fig)
            by_key[key] = fig
        else:
            old = fig.value
        fig.value, fig.currency, fig.unit, fig.unit_multiplier = item["value"], currency, unit, mult
        fig.source_document_id = item.get("source_document_id") or fig.source_document_id
        fig.source_page = item.get("source_page") or fig.source_page
        fig.origin, fig.updated_by, fig.review_note = "manual", user_id, None
        db.add(FinancialFigureAmendment(
            company_id=company_id, period_label=period.label, line_item=key, old_value=old, new_value=item["value"],
            reason=f"Latest financials ({d['period_type']}, {body['basis'].replace('_', ' ')})", action="edit",
            was_locked=False, user_id=user_id))
    for key, why in store._subtotal_checks(by_key).items():
        by_key[key].review_note = why
    if body.get("lock", True):
        period.locked, period.locked_by, period.locked_at = True, user_id, datetime.now(timezone.utc)
        db.add(FinancialFigureAmendment(company_id=company_id, period_label=period.label, line_item="*",
                                        action="lock", was_locked=False, user_id=user_id))
    if baseline is not None and not read_settings(company)["baseline_version"]:
        active = await versions.active_version(db, company_id)
        frozen = active if active is not None and not (active.inputs or {}).get("roll_forward") else baseline
        company.actuals_tracking = {**(company.actuals_tracking or {}), "baseline_version": str(frozen.id)}
    await db.commit()
    await db.refresh(period)
    return period


async def prefill(db: AsyncSession, company_id: uuid.UUID, document_id: uuid.UUID, label: str) -> dict[str, Any]:
    """Figures the extraction read from a document for one period, for the
    analyst to confirm in the form."""
    doc = (await db.execute(select(Document).where(Document.id == document_id, Document.company_id == company_id))).scalar_one_or_none()
    if doc is None:
        raise ActualsError("Document not found")
    want = {label, label[:-1] if label.endswith("A") else f"{label}A"}
    found = [f for f in store.extracted_figures(doc.extracted_data) if f.period_label in want]
    flags = store._llm_review_flags(doc.extracted_data)
    fd = (doc.extracted_data or {}).get("financial_data") or {}
    return {
        "status": doc.extraction_status, "error": doc.extraction_error, "filename": doc.filename,
        "currency": found[0].currency if found else None, "unit": found[0].unit if found else None,
        "basis": {"management accounts": "management_accounts"}.get(
            b := store.statement_basis(doc.category, fd.get("statement_basis") if isinstance(fd, dict) else None) or "", b) or None,
        "figures": [{"line_item": f.item.key, "label": f.item.label.strip(), "statement": f.item.statement, "value": f.value,
                     "source_page": f.source_page, "review_note": flags.get((f.item.key, f.period_label))} for f in found],
        "other_periods": sorted({f.period_label for f in store.extracted_figures(doc.extracted_data)} - want),
    }


# ─── Commentary ──────────────────────────────────────────────────────────────

def _n(v: float | None) -> str:
    return "n/a" if v is None else f"{v:,.0f}"


def commentary(r: dict[str, Any], units: ModelUnits) -> list[str]:
    """Plain statements built from the computed numbers."""
    row = {x["key"]: x for x in r["rows"]}
    cu = " ".join(x for x in (units.currency, units.unit) if x)
    out = []
    rev = row["revenue"]
    what = "the full year" if r["is_annual"] else f"{r['months_covered']} months"
    if rev["variance_pct"] is not None:
        side = "above" if rev["variance"] > 0 else "below" if rev["variance"] < 0 else "in line with"
        text = (f"{r['period_label']} revenue of {cu} {_n(rev['actual'])} is {abs(rev['variance_pct']):.1%} {side} the "
                f"forecast for {what} ({_n(rev['prorated'])}), on a {r['basis_label']} basis.")
        if rev["variance"] == 0:
            text = f"{r['period_label']} revenue of {cu} {_n(rev['actual'])} matches the forecast for {what}, on a {r['basis_label']} basis."
        out.append(text)
        for alt in r["alternatives"]:
            a = next(x for x in alt["rows"] if x["key"] == "revenue")
            if a["variance_pct"] is not None:
                out.append(f"On a {alt['basis_label']} basis the same revenue is {a['variance_pct']:+.1%} against {_n(a['prorated'])}.")
    elif rev["actual"] is not None:
        out.append(f"{r['period_label']} revenue is {cu} {_n(rev['actual'])}. There is no forecast for FY{r['fiscal_year']} to compare it with.")
    e = row["ebitda"]
    if e["variance"] is not None:
        out.append(f"EBITDA is {_n(e['actual'])} against {_n(e['prorated'])}, {_n(abs(e['variance']))} "
                   f"{'better' if e['variance'] > 0 else 'worse' if e['variance'] < 0 else 'different'}.")
    elif e["actual"] is not None and e.get("forecast_not_prorated"):
        out.append(f"EBITDA is {_n(e['actual'])} as reported. The full-year forecast is a loss of {_n(abs(e['forecast']))}, "
                   "which is not pro-rated.")
    rr = r["run_rate"]["revenue"]
    if rr and rr["required_per_month"] is not None and not r["is_annual"]:
        out.append(f"Reaching the FY{r['fiscal_year']} revenue forecast needs {_n(rr['required_per_month'])} a month for the "
                   f"remaining {rr['months_left']} months, against {_n(rr['achieved_per_month'])} a month so far.")
    if rr and rr["annualised_pct_of_forecast"] is not None and not r["is_annual"]:
        out.append(f"Annualised, revenue would be {_n(rr['annualised'])}, {rr['annualised_pct_of_forecast']:.0%} of the forecast.")
    if row["revenue"]["ltm"] is not None and not r["is_annual"]:
        out.append(f"Revenue over the last twelve months is {_n(row['revenue']['ltm'])}.")
    return out[:6]


def _commentary_key(r: dict[str, Any]) -> str:
    row = {x["key"]: x for x in r["rows"]}
    return "|".join([str(r["fiscal_year"]), r["period_label"], r["basis"], str(r["baseline_label"]), str(r["forecast_source"])] +
                    [f"{row[k]['actual']}/{row[k]['prorated']}" for k in im.LINE_ORDER])


def _numbers(v: Any, out: set[float]) -> set[float]:
    if isinstance(v, bool):
        return out
    if isinstance(v, (int, float)):
        out.update((abs(float(v)), abs(float(v)) * 100, abs(float(v)) / 1e3, abs(float(v)) / 1e6))
    elif isinstance(v, dict):
        for x in v.values():
            _numbers(x, out)
    elif isinstance(v, (list, tuple)):
        for x in v:
            _numbers(x, out)
    elif isinstance(v, str):
        out.update(float(x) for x in re.findall(r"\d+(?:\.\d+)?", v.replace(",", "")))
    return out


def only_known_numbers(text: str, facts: Any) -> bool:
    """Every number in `text` is one of the computed ones, as rounded there."""
    allowed = _numbers(facts, set())
    for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        s = m.replace(",", "")
        decimals = len(s.split(".")[1]) if "." in s else 0
        tol = 0.5 * 10 ** -decimals + 1e-6
        if not any(abs(float(s) - a) <= tol for a in allowed):
            return False
    return True


async def ai_commentary(db: AsyncSession, company_id: uuid.UUID, fiscal_year: int | None) -> dict[str, Any]:
    """3-6 bullets written by the model from the computed numbers. A bullet
    containing any other number is dropped."""
    from app.services.valuation_model.model_io import ask_claude_json, dumps
    ctx = await load(db, company_id)
    r = _track(ctx, fiscal_year)
    if r is None:
        raise ActualsError("Add an actual period first")

    def slim(rows: list[dict]) -> list[dict]:
        keep = ("label", "forecast", "prorated", "actual", "variance", "variance_pct", "annualised", "ltm", "status")
        return [{k: x[k] for k in keep if x.get(k) is not None} for x in rows]

    facts = {
        "period": r["period_label"], "fiscal_year": r["fiscal_year"], "months_covered": r["months_covered"],
        "currency_unit": [ctx.units.currency, ctx.units.unit], "basis": r["basis_label"], "factor": r["factor"],
        "lines": slim(r["rows"]), "margins": r["ratios"], "run_rate": r["run_rate"],
        "other_basis": [{"basis": a["basis_label"], "factor": a["factor"], "revenue": slim(a["rows"][:1])} for a in r["alternatives"]],
        "streams": [{k: v for k, v in s.items() if v is not None} for s in r["streams"]],
        "one_offs": r["one_offs"], "notes": r["notes"], "statements": commentary(r, ctx.units),
    }
    parsed, _ = await ask_claude_json(
        "You comment on actual results against a forecast for a valuation analyst. Use only the numbers given, exactly as "
        "given or rounded; never calculate a new one, never estimate, never explain a cause that is not in the data. Name the "
        'pro-rata basis in the first bullet. Answer with JSON: {"bullets": ["…"]}, 3 to 6 bullets, one sentence each.',
        dumps(facts), max_tokens=1500)
    bullets = [str(b).strip() for b in (parsed or {}).get("bullets") or [] if str(b).strip()]
    good = [b for b in bullets if only_known_numbers(b, facts)][:6]
    if len(good) < 3:
        raise ActualsError("The commentary used numbers that aren't in the comparison, so it was discarded. Try again.")
    if not any(w in " ".join(good).lower() for w in ("seasonal", "time", "manual", "full year")):
        good = [f"Compared on a {r['basis_label']} basis.", *good][:6]
    ctx.company.actuals_tracking = {**(ctx.company.actuals_tracking or {}), "ai_commentary": {"key": _commentary_key(r), "bullets": good}}
    await db.commit()
    return {"bullets": good, "dropped": len(bullets) - len(good)}


# ─── Roll-forward and re-base ────────────────────────────────────────────────

async def _current_model(db: AsyncSession, ctx: Context) -> ValuationVersion:
    """The baseline, provided it is still the model in use."""
    from app.services.valuation_model import versions
    if ctx.version is None or ctx.summary is None:
        raise ActualsError("Generate a valuation first")
    active = await versions.active_version(db, ctx.company.id)
    if active is None:
        raise ActualsError("No current valuation. Wait for the run in progress to finish.")
    if _strip(active.inputs) != _strip(ctx.version.inputs):
        raise ActualsError(
            f"The current valuation is v{active.version_no}, but actuals are compared with v{ctx.version.version_no}. "
            "Set the baseline to the current version first, so its changes aren't lost.")
    return active


def _bridge(before: dict, after: dict, limit: float) -> dict[str, Any]:
    a, b = before["dcf"]["per_management"]["ev"], after["dcf"]["per_management"]["ev"]
    change = (b - a) / abs(a) if a else None
    return {
        "ev_before": a, "ev_after": b, "delta_ev": b - a, "delta_ev_pct": change,
        "equity_before": before["bridge"]["per_management"]["after_dloc"],
        "equity_after": after["bridge"]["per_management"]["after_dloc"],
        "limit": limit, "exceeds_limit": change is None or abs(change) > limit,
    }


async def roll_forward_preview(db: AsyncSession, company_id: uuid.UUID) -> dict[str, Any]:
    """The bridge a roll-forward would produce. Writes nothing."""
    return (await _plan_roll_forward(db, company_id))[0]


async def _plan_roll_forward(db: AsyncSession, company_id: uuid.UUID) -> tuple[dict[str, Any], dict[str, Any], Context]:
    from compute import compute_summary  # type: ignore
    ctx = await load_with_model(db, company_id)
    await _current_model(db, ctx)
    r = _track(ctx)
    if r is None:
        raise ActualsError("Add an actual period first")
    fc = ctx.model(r["fiscal_year"])
    if fc is None or ctx.valuation_boundary is None:
        raise ActualsError(f"The model doesn't forecast FY{r['fiscal_year']}, so there is nothing to replace")
    try:
        deltas, notes = im.roll_forward_deltas(ctx.actuals, r["fiscal_year"], ctx.fye, ctx.valuation_boundary, fc,
                                               ctx.settings, len(ctx.projections["revenue"]) - 1)
    except im.InterimError as e:
        raise ActualsError(str(e))
    if not deltas:
        raise ActualsError(f"{r['period_label']} ends on or before the valuation date, so no forecast cash flow in the valuation would change.")
    inputs = copy.deepcopy(ctx.inputs)
    inputs["roll_forward"] = {
        "label": r["period_label"], "fiscal_year": r["fiscal_year"], "basis": r["basis"], "factor": r["factor"],
        "baseline_version_id": str(ctx.version.id), "baseline_version_no": ctx.version.version_no, "deltas": deltas,
    }
    after = compute_summary(inputs)
    bridge = _bridge(ctx.summary, after, ctx.settings["ev_change_limit"])
    waccs = ctx.summary["wacc"]["per_management"]["wacc"]
    steps = [{**y, "discount_factor": 1 / (1 + waccs) ** y["y"], "delta_ev": y["delta_fcff"] / (1 + waccs) ** y["y"]}
             for y in after["roll_forward"]["years"]]
    preview = {**bridge, "period_label": r["period_label"], "fiscal_year": r["fiscal_year"], "basis_label": r["basis_label"],
               "baseline_version_no": ctx.version.version_no, "years": steps, "notes": notes,
               "currency": ctx.units.currency, "unit": ctx.units.unit}
    inputs["roll_forward"]["bridge"] = {k: preview[k] for k in ("ev_before", "ev_after", "delta_ev", "delta_ev_pct", "limit", "exceeds_limit")}
    return preview, inputs, ctx


async def load_with_model(db: AsyncSession, company_id: uuid.UUID) -> Context:
    ctx = await load(db, company_id)
    if ctx.summary is None:
        raise ActualsError("Generate a valuation first")
    return ctx


async def roll_forward(db: AsyncSession, company_id: uuid.UUID, user_id: uuid.UUID, reason: str | None, confirm: bool) -> dict[str, Any]:
    """Recalculate the valuation with the months covered by actuals replaced.
    Deterministic: the producer and its target calibration never run, so every
    parameter is the baseline's own."""
    preview, inputs, ctx = await _plan_roll_forward(db, company_id)
    if not confirm:
        raise ActualsError("Confirm the roll-forward")
    if preview["exceeds_limit"] and not (reason or "").strip():
        raise ActualsError(f"EV moves by more than {preview['limit']:.0%}. Give a reason before making this the current valuation.")
    inputs["roll_forward"]["reason"] = (reason or "").strip() or None
    note = f"Roll-forward with {preview['period_label']} actuals"
    if (reason or "").strip():
        note += f". {reason.strip()}"
    out = await _run(db, company_id, user_id, inputs, "roll_forward", note, ctx.version.id, {**_track(ctx), "mode": "roll_forward"})
    ctx.company.actuals_tracking = {**(ctx.company.actuals_tracking or {}), "baseline_version": str(ctx.version.id)}
    await db.commit()
    return {**out, "bridge": preview}


async def _run(db: AsyncSession, company_id: uuid.UUID, user_id: uuid.UUID, inputs: dict, trigger: str, note: str,
               parent_id: uuid.UUID, actuals: dict | None) -> dict[str, Any]:
    from app.services.agent.context import AgentContext
    from app.services.agent.registry import registry
    from app.services.agent.skill import SkillStatus
    from app.services.agent.skills.valuation_inputs_schema import validate as validate_inputs
    model, error = validate_inputs(inputs)
    if model is None:
        raise ActualsError(f"The recalculated inputs are not valid: {error}")
    skill = registry.get("generate_valuation_workpaper")
    result = await skill.execute(AgentContext(db=db, company_id=company_id, user_id=user_id), inputs=inputs, version_trigger=trigger,
                                 version_note=note, version_parent_id=parent_id, actuals=actuals)
    data = result.data or {}
    if result.status == SkillStatus.FAILED or not data.get("version_id"):
        raise RuntimeError(result.message or "The workpaper could not be produced")
    return {k: data.get(k) for k in ("version_id", "version_no", "report_id", "xlsx_url", "warnings", "errors")}


_Y0 = {"revenue_y0": ("revenue", 1), "gross_profit_y0": ("gross_profit", 1), "opex_y0": ("opex", -1), "ebitda_y0": ("ebitda", 1),
       "ebit_y0": ("ebit", 1), "tax_y0": ("tax", -1), "net_income_y0": ("net_income", 1)}


async def _plan_rebase(db: AsyncSession, company_id: uuid.UUID, valuation_date: date | None) -> tuple[dict[str, Any], dict[str, Any], Context, dict]:
    from app.services.agent.skills.produce_valuation_inputs import PINNABLE_PARAMS, _sync_top_level_to_segments
    from app.services.valuation_model.model_io import PARAM_LABELS, format_param, param_value
    from compute import compute_summary  # type: ignore
    ctx = await load_with_model(db, company_id)
    await _current_model(db, ctx)
    r = _track(ctx, max((p.fiscal_year for p in ctx.actuals), default=None))
    if r is None:
        raise ActualsError("Add an actual period first")
    if "revenue" not in r["ltm"]:
        raise ActualsError(f"Re-basing needs the last twelve months: add FY{r['fiscal_year'] - 1} and its comparative for the same months")
    if "ebitda" not in r["ltm"]:
        raise ActualsError("Re-basing needs EBITDA for the last twelve months, not only revenue")
    end = im.fy_start(r["fiscal_year"], ctx.fye) + r["end_month"]
    new_date = valuation_date or im.month_last(end)
    inputs, notes = copy.deepcopy(ctx.inputs), []
    proj = inputs["projections"]
    annual = next((p for p in (await db.execute(select(FinancialPeriod).where(
        FinancialPeriod.company_id == company_id, FinancialPeriod.period_type == "annual",
        FinancialPeriod.fiscal_year == r["fiscal_year"], FinancialPeriod.role == "actual"))).scalars().all()
        if p.figures), None) if r["is_annual"] else None
    if annual is not None:
        _promote_year(inputs, annual, ctx, notes)
    old_y0 = float(proj.get("revenue_y0") or 0)
    for key, (line, sign) in _Y0.items():
        v = r["ltm"].get(line)
        proj[key] = sign * v if v is not None else None
        if v is None:
            notes.append(f"{PARAM_LABELS[key]} has no last-twelve-months figure and is left blank.")
    core = [s for s in proj.get("segments") or [] if int(s.get("start_year") or 0) == 0]
    if core:
        ltm_by = {im.norm_stream(s["name"]): s["ltm"] for s in r["streams"] if s["ltm"] is not None}
        own = [ltm_by.get(im.norm_stream(str(s.get("name") or ""))) for s in core]
        if all(v is not None for v in own) and sum(own) > 0:
            scale = proj["revenue_y0"] / sum(own)
            for s, v in zip(core, own):
                s["revenue_y0"] = v * scale
        else:
            total = sum(float(s.get("revenue_y0") or 0) for s in core) or old_y0
            for s in core:
                s["revenue_y0"] = float(s.get("revenue_y0") or 0) * proj["revenue_y0"] / total
            if len(core) > 1:
                notes.append("Base-year revenue by stream keeps its current split; there are no last-twelve-months figures by stream.")
        _sync_top_level_to_segments(inputs)
    if any(int(s.get("start_year") or 0) > 0 for s in proj.get("segments") or []):
        notes.append("Streams that start later keep their start year, counted from the new valuation date.")
    if r["balance"].get("net_debt") is not None and annual is None:
        notes.append(f"Net debt is unchanged. The {r['period_label']} balance sheet shows {r['balance']['net_debt']:,.0f}; pin it if it should be used.")
    notes.append("Base-year working capital, growth rates, margins, WACC and comparables are carried over unchanged.")
    inputs.setdefault("engagement", {})["valuation_date"] = new_date.isoformat()
    rows = {x["key"]: x for x in r["rows"]}["revenue"]
    formula = (f"{r['period_label']} actual {rows['actual']:,.0f}" if r["is_annual"] else
               f"FY{r['fiscal_year'] - 1} {rows['prior_fy']:,.0f} + {r['period_label']} {rows['actual']:,.0f} − prior-year comparative {rows['prior_interim']:,.0f}")
    src = {"source": "Calculated", "detail": f"Last twelve months: {formula} = {proj['revenue_y0']:,.0f}", "notes": "Re-based to latest actuals"}
    inputs.setdefault("sources", {})["revenue_y0"] = src
    inputs["sources"]["valuation_date"] = {"source": "Manual", "detail": f"Re-based to {new_date.isoformat()}", "notes": ""}
    inputs["rebase"] = {"period": r["period_label"], "formula": formula, "from_version_no": ctx.version.version_no}
    cu, un = ctx.units.currency, ctx.units.unit
    diff = [{"key": "valuation_date", "label": "Valuation date", "from": str((ctx.inputs.get("engagement") or {}).get("valuation_date") or "—"),
             "to": new_date.isoformat(), "changed": True}]
    diff[0]["changed"] = diff[0]["from"] != diff[0]["to"]
    for key in PINNABLE_PARAMS:
        a, b = param_value(ctx.inputs, key), param_value(inputs, key)
        if a is None and b is None:
            continue
        same = a is not None and b is not None and abs(a - b) <= 1e-9 * max(1.0, abs(a))
        diff.append({"key": key, "label": PARAM_LABELS.get(key, key), "from": format_param(key, a, cu, un),
                     "to": format_param(key, b, cu, un), "changed": not same})
    preview = {**_bridge(ctx.summary, compute_summary(inputs), ctx.settings["ev_change_limit"]), "diff": diff, "notes": notes, "formula": formula,
               "period_label": r["period_label"], "valuation_date": new_date.isoformat(), "currency": cu, "unit": un,
               "baseline_version_no": ctx.version.version_no, "promotes_year": annual.label if annual else None}
    return preview, inputs, ctx, r


def _promote_year(inputs: dict, annual: FinancialPeriod, ctx: Context, notes: list[str]) -> None:
    """Make a new full year the last column of the five-year history."""
    last = im.fiscal_year_of(ctx.valuation_boundary, ctx.fye)
    if im.fy_start(last, ctx.fye) + 12 > ctx.valuation_boundary:
        last -= 1  # the year in progress at the valuation date is not history yet
    shift = annual.fiscal_year - last
    if shift < 0:
        raise ActualsError(f"FY{annual.fiscal_year} is older than the model's base year")
    hist = inputs.get("historical_fs") or {}
    if shift:
        for k, arr in hist.items():
            if isinstance(arr, list):
                hist[k] = ([*arr, *[None] * shift] + [None] * 5)[min(shift, len(arr)):][:5]
    figs = [(cat.item_for(f.line_item), f.value, f.unit_multiplier or 1.0, f.currency, None)
            for f in annual.figures if f.value is not None and cat.item_for(f.line_item).hist_key]
    plan = store.HistoryPlan(slot_labels=[f"FY{annual.fiscal_year - 4 + i}" for i in range(5)],
                             locked_slots={4: {"label": annual.label, "figures": figs}})
    notes += store.apply_plan(inputs, plan)
    inputs["sources"]["historical_fs"] = {"source": "Financial statements", "detail": f"{annual.label} added as the latest year", "notes": ""}


async def rebase_preview(db: AsyncSession, company_id: uuid.UUID, valuation_date: date | None = None) -> dict[str, Any]:
    return (await _plan_rebase(db, company_id, valuation_date))[0]


async def rebase(db: AsyncSession, company_id: uuid.UUID, user_id: uuid.UUID, confirm: bool, reason: str | None,
                 valuation_date: date | None = None) -> dict[str, Any]:
    """Move the valuation date and base year to the latest actuals, as a new
    version. Base-year figures are the calculated last twelve months."""
    preview, inputs, ctx, r = await _plan_rebase(db, company_id, valuation_date)
    if not confirm:
        raise ActualsError("Confirm the re-base")
    note = f"Re-based to {preview['period_label']} actuals"
    if (reason or "").strip():
        note += f". {reason.strip()}"
    out = await _run(db, company_id, user_id, inputs, "rebase", note, ctx.version.id, None)
    if preview["promotes_year"]:
        p = (await db.execute(select(FinancialPeriod).where(
            FinancialPeriod.company_id == company_id, FinancialPeriod.label == preview["promotes_year"]))).scalar_one()
        p.feeds_model = True
    ctx.company.actuals_tracking = {**(ctx.company.actuals_tracking or {}), "baseline_version": out["version_id"]}
    await db.commit()
    return {**out, "bridge": preview}


# ─── Workpaper and report ────────────────────────────────────────────────────

async def workpaper_with_actuals(db: AsyncSession, company_id: uuid.UUID, fiscal_year: int | None = None) -> dict[str, Any]:
    """A copy of the baseline's workpaper with the Actual vs Forecast sheet.
    The version and its file stay as they are."""
    import asyncio
    ctx = await load_with_model(db, company_id)
    r = _track(ctx, fiscal_year)
    if r is None:
        raise ActualsError("Add an actual period first")
    folder = Path(app_settings.UPLOAD_DIR).resolve() / "valuations"
    src = folder / (ctx.version.xlsx_filename or "")
    if not ctx.version.xlsx_filename or not src.exists():
        raise ActualsError(f"The workpaper file of v{ctx.version.version_no} is no longer on the server. Re-generate or restore a version that has one.")
    from export_workpaper import add_actuals  # type: ignore
    dst = src.with_name(f"{src.stem}-actuals-{r['period_label'].replace(' ', '').replace('+', '-')}.xlsx")
    computed = await asyncio.to_thread(add_actuals, src, dst, {**r, "mode": "tracking_only"})
    return {"xlsx_url": f"/uploads/valuations/{dst.name}", "xlsx_filename": dst.name, "computed": computed}


async def report_section(db: AsyncSession, company_id: uuid.UUID, version: ValuationVersion | None) -> str | None:
    """"Performance since the valuation date", for the written report. Built
    from the computed figures; None when switched off or nothing to show."""
    import json
    company = await _company(db, company_id)
    if not read_settings(company)["include_in_report"]:
        return None
    ctx = await load(db, company_id, version)
    r = _track(ctx)
    if r is None or r["rows"][0]["prorated"] is None:
        return None
    cu = " ".join(x for x in (ctx.units.currency, ctx.units.unit) if x)
    labels = {"on_track": "On track", "ahead": "Ahead", "watch": "Watch", "off_track": "Off track"}
    lines = [*(f"- {b}" for b in commentary(r, ctx.units)), "",
             f"| {cu} | FY{r['fiscal_year']} forecast | Forecast for the period | Actual | Variance | Variance % | Status |",
             "|---|---:|---:|---:|---:|---:|---|"]
    for x in r["rows"]:
        if x["actual"] is None:
            continue
        pct = f"{x['variance_pct']:+.1%}" if x["variance_pct"] is not None else "n/a"
        target = "not pro-rated" if x["forecast_not_prorated"] else _n(x["prorated"])
        lines.append(f"| {x['label']} | {_n(x['forecast'])} | {target} | {_n(x['actual'])} | {_n(x['variance'])} | {pct} | {labels.get(x['status'] or '', '')} |")
    if r["explanations"]:
        lines += ["", "Market context:", ""]
        for x in r["explanations"]:
            cause = f" Cause: {x['cause_label'].lower()}." if x["cause_label"] else ""
            lines.append(f"- {x['label']}: {' '.join(x['market_data'].split()).rstrip('.')}.{cause} Source: {' '.join(x['source'].split())}")
    now = r["trend"][-1]
    names = {"revenue": "Actual", "revenue_seasonal": "Forecast (seasonal)", "revenue_straight": "Forecast (straight line)"}
    data = [{"x": f"{p['months']}M", **{n: round(p[k], 2) for k, n in names.items() if p[k] is not None}} for p in now["points"]]
    series = [n for n in names.values() if any(n in d for d in data)]
    spec = {"type": "line", "title": f"Cumulative revenue, FY{r['fiscal_year']}", "x_label": "Months", "y_label": "Revenue",
            "y_unit": cu, "data": data, "series": series}
    lines += ["", f"```chart\n{json.dumps(spec)}\n```", ""]
    rf = (version.inputs or {}).get("roll_forward") if version else None
    if rf:
        lines.append(f"The conclusion has been adjusted: the forecast cash flows for the months covered by {rf.get('label')} "
                     "are replaced with actual results. All other assumptions are unchanged.")
    else:
        lines.append("The valuation conclusion has not been adjusted for these results; they are shown for information only.")
    return "\n".join(lines)
