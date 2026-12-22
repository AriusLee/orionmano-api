"""Populate the Orionmano valuation workpaper skeleton from a JSON inputs file.

Reads a JSON object conforming to the inputs-sheet-schema contract, opens the
skeleton xlsx, writes every parameter into the matching named range, fills the
CoCo and Precedent tabular blocks, writes source/detail/notes into the audit
trail columns, runs validation, and saves the populated workpaper.

Run:
    python3 backend/valuation/export_workpaper.py \\
        --json inputs.json \\
        --output out/valuation.xlsx

If --skeleton is omitted, builds a fresh skeleton via build_skeleton.py first.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.workbook.defined_name import DefinedName

# build_skeleton lives beside this module and is imported as a top-level name
# (valuation/ is a script directory, not a package). Ensure it is importable
# regardless of how this module was entered.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_skeleton import SEGMENT_ROWS  # type: ignore  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
# Anchor on BACKEND_ROOT, not REPO_ROOT: build_skeleton.py writes the skeleton
# to backend/materials/templates and generate_valuation_workpaper.py reads it
# from there. The old REPO_ROOT default pointed one level higher, so CLI runs
# silently exported against a stale skeleton checked in at the repo root.
BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SKELETON = BACKEND_ROOT / "materials" / "templates" / "orionmano-valuation-template-v1.xlsx"
DEFAULT_OUTPUT = BACKEND_ROOT / "materials" / "templates" / "out" / "valuation.xlsx"


# ---------------------------------------------------------------------------
# JSON path mapping
# ---------------------------------------------------------------------------

# Flat scalar params: named_range_id -> json dotted path
SCALAR_PATHS: dict[str, str] = {
    # Engagement
    "company_name": "engagement.company_name",
    "company_country": "engagement.company_country",
    "company_industry_us": "engagement.company_industry_us",
    "company_industry_global": "engagement.company_industry_global",
    "report_purpose": "engagement.report_purpose",
    "accounting_standard": "engagement.accounting_standard",
    "engagement_team_partner": "engagement.engagement_team.partner",
    "engagement_team_manager": "engagement.engagement_team.manager",
    "engagement_department": "engagement.engagement_team.department",
    "client_name": "engagement.client_name",
    # Currency
    "currency": "currency.primary",
    "unit": "currency.unit",
    "currency_alt": "currency.alt",
    "fx_rate_alt": "currency.fx_rate_alt",
    # Tax
    "tax_jurisdiction": "tax.jurisdiction",
    "tax_type": "tax.type",
    "tax_rate_low": "tax.rate_low",
    "tax_rate_high": "tax.rate_high",
    "tax_threshold": "tax.threshold",
    "tax_effective_rate": "tax.effective_rate_override",
    # Projections — scalars
    "projection_years": "projections.years",
    "revenue_growth_method": "projections.revenue_growth_method",
    "revenue_y0": "projections.revenue_y0",
    "nwc_y0": "projections.nwc_y0",
    "gross_profit_y0": "projections.gross_profit_y0",
    "opex_y0": "projections.opex_y0",
    "ebitda_y0": "projections.ebitda_y0",
    "ebit_y0": "projections.ebit_y0",
    "tax_y0": "projections.tax_y0",
    "net_income_y0": "projections.net_income_y0",
    # Terminal
    "terminal_method": "terminal.method",
    "terminal_growth_rate": "terminal.growth_rate",
    "terminal_exit_multiple_type": "terminal.exit_multiple_type",
    "terminal_exit_multiple_value": "terminal.exit_multiple_value",
    "terminal_nominal_gdp_growth": "terminal.nominal_gdp_growth",
    # WACC shared
    "risk_free_rate": "wacc.shared.risk_free_rate",
    "risk_free_rate_source": "wacc.shared.risk_free_rate_source",
    "equity_risk_premium": "wacc.shared.equity_risk_premium",
    "country_risk_premium": "wacc.shared.country_risk_premium",
    # Bridge
    "surplus_assets": "bridge.surplus_assets",
    "net_debt_override": "bridge.net_debt_override",
    "minority_interests": "bridge.minority_interests",
    "non_operating_assets": "bridge.non_operating_assets",
    "dlom_pct": "bridge.dlom_pct",
    "dloc_pct": "bridge.dloc_pct",
    "equity_interest_pct": "bridge.equity_interest_pct",
    "shares_outstanding": "bridge.shares_outstanding",
    "shares_outstanding_diluted": "bridge.shares_outstanding_diluted",
    "pre_money_pct": "bridge.pre_money_pct",
    # Adjustments
    "capitalize_rd": "adjustments.capitalize_rd",
    "rd_amortization_years": "adjustments.rd_amortization_years",
    "convert_operating_leases": "adjustments.convert_operating_leases",
    "lease_discount_rate": "adjustments.lease_discount_rate",
    # Football field
    "weight_dcf": "football_field.weight_dcf",
    "weight_comps": "football_field.weight_comps",
    "weight_precedent": "football_field.weight_precedent",
    "weight_nav": "football_field.weight_nav",
    "selected_low": "football_field.selected_low",
    "selected_mid": "football_field.selected_mid",
    "selected_high": "football_field.selected_high",
    # Sensitivity
    "sens_wacc_step": "sensitivity.wacc_step",
    "sens_wacc_count": "sensitivity.wacc_count",
    "sens_terminal_g_step": "sensitivity.terminal_g_step",
    "sens_terminal_g_count": "sensitivity.terminal_g_count",
    "sens_revenue_g_step": "sensitivity.revenue_g_step",
    "sens_ebitda_margin_step": "sensitivity.ebitda_margin_step",
}

# Year-vector params: stem -> json dotted path (list)
YEAR_VECTOR_PATHS: dict[str, str] = {
    "revenue_growth": "projections.revenue_growth",
    "revenue_growth_primary": "projections.revenue_growth_primary",
    "gross_margin": "projections.gross_margin",
    "opex_pct_revenue": "projections.opex_pct_revenue",
    "capex_pct_revenue": "projections.capex_pct_revenue",
    "dep_pct_revenue": "projections.dep_pct_revenue",
    "nwc_pct_sales": "projections.nwc_pct_sales",
}

# Scenario-sensitive params: stem -> (per_mgmt path, indep path)
SCENARIO_PATHS: dict[str, tuple[str, str]] = {
    "unlevered_beta": ("wacc.per_management.unlevered_beta", "wacc.independent.unlevered_beta"),
    "target_debt_to_equity": ("wacc.per_management.target_debt_to_equity", "wacc.independent.target_debt_to_equity"),
    "size_premium": ("wacc.per_management.size_premium", "wacc.independent.size_premium"),
    "specific_risk_premium": ("wacc.per_management.specific_risk_premium", "wacc.independent.specific_risk_premium"),
    "pretax_cost_of_debt": ("wacc.per_management.pretax_cost_of_debt", "wacc.independent.pretax_cost_of_debt"),
    "target_debt_weight": ("wacc.per_management.target_debt_weight", "wacc.independent.target_debt_weight"),
    "target_equity_weight": ("wacc.per_management.target_equity_weight", "wacc.independent.target_equity_weight"),
    # Calculated scenarios — left blank by exporter; downstream sheets compute
    # levered_beta, cost_of_equity, aftertax_cost_of_debt, wacc
}

# CoCo column order matches build_skeleton.py COCO_COLUMNS
COCO_FIELDS = [
    "tier", "include", "company", "ticker", "business_description",
    "country", "accounting", "market_cap_usd_mm", "d_to_e", "raw_beta",
    "tax_rate", None,  # last is calculated (unlevered_beta)
]
PRECEDENT_FIELDS = [
    "include", "date", "acquirer", "target", "ev_usd_mm",
    "ev_revenue", "ev_ebitda", "premium", "rationale",
]

# Historical FS row map — column letters: C=FY-5, D=FY-4, E=FY-3, F=FY-2, G=FY-1
HISTORICAL_FS_ROWS: dict[str, int] = {
    # Income statement
    "revenue": 7,
    "cogs": 8,
    "gross_profit": 9,
    "opex_total": 10,
    "sga": 11,
    "rnd": 12,
    "ebitda": 13,
    "da": 14,
    "ebit": 15,
    "interest_expense": 16,
    "other_income_expense": 17,
    "profit_before_tax": 18,
    "tax_expense": 19,
    "net_income": 20,
    # Balance sheet — current assets
    "cash": 24,
    "accounts_receivable": 25,
    "inventory": 26,
    "prepaid_expenses": 27,
    "total_current_assets": 28,
    # Non-current assets
    "ppe": 30,
    "intangibles": 31,
    "other_lt_assets": 32,
    "total_assets": 33,
    # Current liabilities
    "accounts_payable": 36,
    "short_term_debt": 37,
    "other_current_liabilities": 38,
    "total_current_liabilities": 39,
    # Non-current liabilities
    "long_term_debt": 41,
    "other_lt_liabilities": 42,
    "total_liabilities": 43,
    "total_equity": 44,
}

# CoCo metric sheet layout — first_data_row=6, last_data_row=35 (30 rows)
# Cols start at 5 (E). Order matches build_coco_metric_sheet metric_columns.
COCO_METRIC_LAYOUT: dict[str, dict[str, Any]] = {
    "CoCo Multiples": {
        "json_key": "coco_multiples",
        "fields": ["ev_sales_ltm", "ev_sales_ntm", "ev_ebitda_ltm",
                   "ev_ebitda_ntm", "pe_ltm", "pe_ntm"],
    },
    "CoCo Margins": {
        "json_key": "coco_margins",
        "fields": ["gross", "ebit", "net"],
    },
    "CoCo Ratios": {
        "json_key": "coco_ratios",
        "fields": ["roe", "roa", "d_to_e", "current_ratio"],
    },
}
COCO_METRIC_FIRST_ROW = 6
COCO_METRIC_FIRST_COL = 5
COCO_METRIC_MAX_ROWS = 30


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

@dataclass
class ValidationResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def err(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    @property
    def ok(self) -> bool:
        return not self.errors


_Y0_ABSOLUTES = ("gross_profit_y0", "opex_y0", "ebitda_y0", "ebit_y0",
                 "tax_y0", "net_income_y0")
# Y0 lines that are costs and must reach the workpaper signed negative, because
# the Projections cascade adds them (EBITDA = gross profit + opex).
_Y0_NEGATIVE = ("opex_y0", "tax_y0")


def normalize_payload(payload: dict, vr: ValidationResult) -> None:
    """Repair two recurring LLM slips in the Y0 absolutes before they reach the
    workbook. Both were live on the Remsea engagement (2026-08): the Y0 column
    rendered a 54,167% gross margin.

    1. Scale. `revenue_y0` and `nwc_y0` are emitted in the presentation unit
       ('000 / 'mm) but the income-statement absolutes are sometimes emitted in
       raw currency units, leaving them 1,000x out against revenue. Detected by
       comparing gross_profit_y0 to revenue_y0 — a real gross margin cannot be
       10x revenue — and corrected by dividing the whole Y0 block by the unit
       multiplier so the block stays internally consistent.
    2. Sign. Cost lines emitted positive.

    Both repairs are reported as warnings so the analyst sees what moved.
    """
    proj = payload.get("projections")
    if not isinstance(proj, dict):
        return

    rev = proj.get("revenue_y0")
    gp = proj.get("gross_profit_y0")

    # revenue_y0 is the cascade base: every projected line, the DCF, the comps
    # and the whole bridge multiply through it. At zero the workbook exports
    # cleanly and every value on it is 0 — which is exactly what shipped on the
    # Remsea 2026-08-21 regenerate, with no error raised. Refuse instead.
    # Common cause: no start_year=0 segment, so _sync_top_level_to_segments
    # recomputes revenue_y0 as the sum of an empty set.
    if not isinstance(rev, (int, float)) or rev == 0:
        vr.err(
            f"projections.revenue_y0 is {rev!r} — the Y0 revenue base is missing or "
            f"zero, so every projected line, the DCF and the bridge all collapse to "
            f"0. Usual cause: projections.segments has no start_year=0 (core) "
            f"segment, so the top-level sync derives a zero base."
        )
        return

    # Segment Y0 revenue must reconcile to the top-level base. This is a stated
    # invariant of the producer schema, and it is the only reliable detector for
    # a revenue_y0 that is internally consistent but expressed in the wrong
    # unit: when the whole Y0 block is scaled together, the gross-margin check
    # below cannot see the problem (858000/1584000 is still a valid 54% margin).
    # Remsea 2026-08-21: revenue_y0 pinned in raw dollars (1,584,000) while the
    # segments stayed in '000 (1,584), producing a mixed-scale model with a
    # $56bn EV and $452/share.
    segs = proj.get("segments") or []
    if isinstance(segs, list) and segs:
        base_segs = [
            s for s in segs
            if isinstance(s, dict) and int(s.get("start_year") or 0) == 0
        ]
        seg_base = sum(float(s.get("revenue_y0") or 0) for s in base_segs)
        if base_segs and seg_base > 0 and abs(seg_base - rev) > 0.01 * abs(rev):
            ratio = rev / seg_base
            hint = ""
            for factor, name in ((1_000, "'000"), (1_000_000, "'mm")):
                if abs(ratio - factor) < 0.01 * factor:
                    hint = (f" The ratio is ~{factor:,}x, so revenue_y0 looks like it is in "
                            f"actual currency while the segments are in {name} — check for a "
                            f"pinned revenue_y0 entered in the wrong unit.")
                    break
                if abs(ratio - 1 / factor) < 0.01 / factor:
                    hint = (f" The ratio is ~1/{factor:,}, so the segments look like they are "
                            f"in actual currency while revenue_y0 is in {name}.")
                    break
            vr.err(
                f"projections.revenue_y0 ({rev:,.2f}) does not reconcile to the sum of "
                f"start_year=0 segment revenue ({seg_base:,.2f}).{hint} The Projections "
                f"revenue split and the COGS allocation cannot both tie in this state."
            )
            return

    unit = str(get_path(payload, "currency.unit") or "").strip().lower()
    mult = {"'000": 1_000.0, "000": 1_000.0, "thousands": 1_000.0,
            "'mm": 1_000_000.0, "mm": 1_000_000.0, "millions": 1_000_000.0,
            "'bn": 1_000_000_000.0, "bn": 1_000_000_000.0}.get(unit)

    if mult and rev and gp and abs(gp) > abs(rev) * 10:
        # Only rescale when doing so lands gross profit inside a sane band
        # relative to revenue; otherwise this is a data problem, not a unit one.
        if abs(gp) / mult <= abs(rev):
            for key in _Y0_ABSOLUTES:
                v = proj.get(key)
                if isinstance(v, (int, float)):
                    proj[key] = v / mult
            vr.warn(
                f"Y0 absolutes were {mult:,.0f}x out of scale against "
                f"revenue_y0={rev} (unit {unit}); rescaled "
                f"{', '.join(_Y0_ABSOLUTES)} to the presentation unit."
            )
        else:
            vr.err(
                f"gross_profit_y0={gp} is implausible against revenue_y0={rev} "
                f"and is not a clean unit-scale error; the Projections Y0 "
                f"column will not reconcile."
            )

    for key in _Y0_NEGATIVE:
        v = proj.get(key)
        if isinstance(v, (int, float)) and v > 0:
            proj[key] = -v
            vr.warn(f"projections.{key} was positive ({v}); flipped to negative "
                    f"to match the Projections sign convention.")


def validate_segment_reconciliation(payload: dict, vr: ValidationResult) -> None:
    """The top-level revenue cascade and the segment aggregate must agree.

    Projections derives `Revenue - Others` from the top-level cascade
    (Total − Primary) but itemises it from the segments, so the difference lands
    in `Unallocated model adjustment`. That plug is the design's honest signal:
    ~0 when the two engines agree, large when they do not.

    It only became load-bearing once analyst pins started surviving
    _sync_top_level_to_segments. Pinning `revenue_growth` while also specifying
    segments over-determines the model — Remsea 2026-08-21 pinned 10% Y1 total
    growth while launching three streams worth 1,584 on a 1,584 base, and the
    plug ran to −94% of revenue. Previously sync silently overwrote the pin;
    now the pin wins, so the contradiction has to be refused here rather than
    shipped as a workbook whose revenue split cannot tie.
    """
    proj = payload.get("projections") or {}
    segs = proj.get("segments") or []
    if not isinstance(segs, list) or not segs:
        return
    rev0 = proj.get("revenue_y0")
    if not isinstance(rev0, (int, float)) or rev0 == 0:
        return  # already reported by normalize_payload
    n_years = int(proj.get("years") or 5)
    growth = [float(g or 0) for g in (proj.get("revenue_growth") or [])][:n_years]
    if len(growth) < n_years:
        return

    try:
        from compute import _segment_series  # type: ignore
    except Exception:
        return

    top = [float(rev0)]
    for g in growth:
        top.append(top[-1] * (1 + g))
    seg_total = [0.0] * (n_years + 1)
    for s in segs:
        if not isinstance(s, dict):
            continue
        r, _gp = _segment_series(s, n_years)
        for y in range(n_years + 1):
            seg_total[y] += r[y]

    worst = max(
        range(1, n_years + 1),
        key=lambda y: abs(top[y] - seg_total[y]) / abs(top[y]) if top[y] else 0.0,
    )
    denom = abs(top[worst]) or 1.0
    gap_pct = (top[worst] - seg_total[worst]) / denom
    if abs(gap_pct) > 0.02:
        vr.err(
            f"Revenue does not reconcile: the top-level cascade gives "
            f"{top[worst]:,.1f} in Y{worst} but the segments sum to "
            f"{seg_total[worst]:,.1f} — a gap of {gap_pct * 100:+.1f}%, which lands "
            f"in 'Unallocated model adjustment' on Projections. The two are "
            f"over-determined: revenue_growth is pinned or set independently of the "
            f"segment build. Either unpin revenue_growth so it derives from the "
            f"segments, or correct the segments to match the pinned growth."
        )


def validate_payload(payload: dict, vr: ValidationResult) -> None:
    # Required engagement fields
    for path in ("engagement.company_name",
                 "currency.primary", "currency.unit"):
        if get_path(payload, path) in (None, ""):
            vr.err(f"required field missing: {path}")

    # Football field weights must sum to 1.0 if any are set
    weights = [get_path(payload, f"football_field.weight_{k}", 0)
               for k in ("dcf", "comps", "precedent", "nav")]
    if any(w not in (None, 0) for w in weights):
        total = sum(w or 0 for w in weights)
        if abs(total - 1.0) > 0.001:
            vr.err(f"football_field weights must sum to 1.0, got {total:.4f}")

    # Percentage bounds
    for path, lo, hi, name in [
        ("bridge.dlom_pct", 0, 0.5, "DLOM"),
        ("bridge.dloc_pct", 0, 0.5, "DLOC"),
        ("terminal.growth_rate", 0, 0.05, "terminal growth"),
        ("wacc.shared.risk_free_rate", 0, 0.15, "risk-free rate"),
        ("wacc.shared.equity_risk_premium", 0.04, 0.10, "ERP"),
    ]:
        v = get_path(payload, path)
        if v is None:
            continue
        if v < lo or v > hi:
            vr.warn(f"{name} ({path}={v}) outside typical range [{lo}, {hi}]")

    # Tax rates plausibility
    for path in ("tax.rate_low", "tax.rate_high", "tax.effective_rate_override"):
        v = get_path(payload, path)
        if v is None:
            continue
        if v < 0 or v > 0.5:
            vr.err(f"{path}={v} not a plausible tax rate (0..0.5)")

    # CoCo / Precedent capacity
    cocos = payload.get("cocos") or []
    if len(cocos) > 30:
        vr.warn(f"cocos has {len(cocos)} rows; only first 30 will be written")
    precedents = payload.get("precedents") or []
    if len(precedents) > 15:
        vr.warn(f"precedents has {len(precedents)} rows; only first 15 will be written")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def get_path(obj: dict, dotted: str, default: Any = None) -> Any:
    """Walk a dotted JSON path. Returns default if any step missing."""
    cur: Any = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur


def parse_named_range(dn: DefinedName) -> tuple[str, str] | None:
    """Resolve a workbook-level DefinedName to (sheet_name, cell_address). Returns None for ranges."""
    # attr_text e.g. "'Inputs'!$D$7"
    text = dn.attr_text or ""
    if ":" in text:
        return None  # range, not a single cell
    if "!" not in text:
        return None
    sheet_part, cell_part = text.rsplit("!", 1)
    sheet = sheet_part.strip("'")
    cell = cell_part.replace("$", "")
    return sheet, cell


def cell_addr_components(addr: str) -> tuple[str, int]:
    """Split 'D7' into ('D', 7)."""
    col = "".join(ch for ch in addr if ch.isalpha())
    row = int("".join(ch for ch in addr if ch.isdigit()))
    return col, row


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------

def write_value_with_audit(ws, addr: str, value: Any, source_meta: dict | None) -> None:
    """Write value at addr, plus source/detail/notes in F/G/H of same row."""
    col_letter, row = cell_addr_components(addr)
    if value is not None:
        ws[addr] = value
    if source_meta:
        # F = Source, G = Source detail, H = Notes
        if "source" in source_meta:
            ws.cell(row=row, column=6, value=source_meta["source"])
        if "detail" in source_meta:
            ws.cell(row=row, column=7, value=source_meta["detail"])
        if "notes" in source_meta:
            ws.cell(row=row, column=8, value=source_meta["notes"])


def populate_scalars(wb, payload: dict, vr: ValidationResult) -> int:
    sources = payload.get("sources", {})
    inputs_ws = wb["Inputs"]
    written = 0

    # Plain scalars
    for pid, json_path in SCALAR_PATHS.items():
        if pid not in wb.defined_names:
            vr.warn(f"named range '{pid}' not present in workbook — skipped")
            continue
        resolved = parse_named_range(wb.defined_names[pid])
        if resolved is None:
            continue
        sheet, addr = resolved
        ws = wb[sheet]
        value = get_path(payload, json_path)
        meta = sources.get(pid)
        write_value_with_audit(ws, addr, value, meta)
        written += 1

    # Year vectors
    for stem, json_path in YEAR_VECTOR_PATHS.items():
        arr = get_path(payload, json_path) or []
        for i, v in enumerate(arr, start=1):
            pid = f"{stem}_y{i}"
            if pid not in wb.defined_names:
                continue
            resolved = parse_named_range(wb.defined_names[pid])
            if resolved is None:
                continue
            sheet, addr = resolved
            ws = wb[sheet]
            meta = sources.get(pid)
            write_value_with_audit(ws, addr, v, meta)
            written += 1

    # Scenario columns
    for stem, (pm_path, indep_path) in SCENARIO_PATHS.items():
        for suffix, jpath in (("per_mgmt", pm_path), ("indep", indep_path)):
            pid = f"{stem}_{suffix}"
            if pid not in wb.defined_names:
                continue
            resolved = parse_named_range(wb.defined_names[pid])
            if resolved is None:
                continue
            sheet, addr = resolved
            ws = wb[sheet]
            value = get_path(payload, jpath)
            meta = sources.get(pid)
            write_value_with_audit(ws, addr, value, meta)
            written += 1

    return written


def populate_historical_fs(wb, payload: dict, vr: ValidationResult) -> int:
    """Write 5-year historical FS arrays into the Historical FS sheet.

    Each entry under payload['historical_fs'] is a 5-element array ordered
    FY-5..FY-1 (oldest to most recent). Writes into columns C..G (3..7).
    """
    hf = payload.get("historical_fs") or {}
    if not hf:
        return 0
    if "Historical FS" not in wb.sheetnames:
        vr.warn("Historical FS sheet missing — skipped historical_fs population")
        return 0
    ws = wb["Historical FS"]
    written = 0
    for field_name, arr in hf.items():
        if field_name not in HISTORICAL_FS_ROWS:
            vr.warn(f"historical_fs.{field_name} not recognized — skipped")
            continue
        if not isinstance(arr, list):
            vr.warn(f"historical_fs.{field_name} must be a list of 5 numbers")
            continue
        row = HISTORICAL_FS_ROWS[field_name]
        for i, v in enumerate(arr[:5]):
            if v is None:
                continue
            ws.cell(row=row, column=3 + i, value=v)
            written += 1
    return written


def populate_coco_metrics(wb, payload: dict, vr: ValidationResult) -> int:
    """Fill the CoCo Multiples / Margins / Ratios sheets from the producer's
    coco_multiples / coco_margins / coco_ratios arrays. Each array is aligned
    row-by-row with payload['cocos'] — index N here matches comparable N.
    """
    written = 0
    for sheet_name, layout in COCO_METRIC_LAYOUT.items():
        arr = payload.get(layout["json_key"]) or []
        if not arr:
            continue
        if sheet_name not in wb.sheetnames:
            vr.warn(f"{sheet_name} sheet missing — skipped {layout['json_key']}")
            continue
        ws = wb[sheet_name]
        for i, entry in enumerate(arr[:COCO_METRIC_MAX_ROWS]):
            if not isinstance(entry, dict):
                continue
            row = COCO_METRIC_FIRST_ROW + i
            for j, field_name in enumerate(layout["fields"]):
                v = entry.get(field_name)
                if v is None:
                    continue
                ws.cell(row=row, column=COCO_METRIC_FIRST_COL + j, value=v)
                written += 1
    return written


def validate_sources_completeness(payload: dict, vr: ValidationResult) -> None:
    """Warn when a scalar parameter has a value but no sources entry.

    Audit-trail discipline (Damodaran Aramco pattern): every parameter that
    drives valuation should cite a source.
    """
    sources = payload.get("sources") or {}
    high_priority = {
        "company_name", "valuation_date", "currency", "tax_rate_high",
        "revenue_y0", "nwc_y0", "risk_free_rate", "equity_risk_premium",
        "country_risk_premium", "unlevered_beta_per_mgmt", "dlom_pct",
        "dloc_pct", "shares_outstanding", "terminal_growth_rate",
    }
    missing: list[str] = []
    for pid in SCALAR_PATHS:
        if pid not in high_priority:
            continue
        json_path = SCALAR_PATHS[pid]
        v = get_path(payload, json_path)
        if v in (None, ""):
            continue
        meta = sources.get(pid)
        if not meta or not meta.get("source"):
            missing.append(pid)
    # Scenarioed high-priority too
    for stem in ("unlevered_beta", "specific_risk_premium"):
        for suffix in ("per_mgmt", "indep"):
            pid = f"{stem}_{suffix}"
            if pid in sources and sources[pid].get("source"):
                continue
            tup = SCENARIO_PATHS.get(stem)
            if not tup:
                continue
            jpath = tup[0] if suffix == "per_mgmt" else tup[1]
            if get_path(payload, jpath) in (None, ""):
                continue
            missing.append(pid)
    if missing:
        sample = ", ".join(missing[:8])
        more = f" (and {len(missing) - 8} more)" if len(missing) > 8 else ""
        vr.warn(
            f"sources missing for {len(missing)} high-priority parameters: "
            f"{sample}{more}"
        )


def populate_tables(wb, payload: dict, vr: ValidationResult) -> int:
    written = 0
    inputs_ws = wb["Inputs"]

    # CoCo table
    if "cocos_table" in wb.defined_names:
        dn = wb.defined_names["cocos_table"]
        text = dn.attr_text  # 'Inputs'!$A$N:$K$M
        sheet_part, range_part = text.rsplit("!", 1)
        start_addr, _ = range_part.split(":")
        start_addr = start_addr.replace("$", "")
        _, start_row = cell_addr_components(start_addr)
        cocos = (payload.get("cocos") or [])[:30]
        for i, coco in enumerate(cocos):
            r = start_row + i
            for col_idx, field_name in enumerate(COCO_FIELDS, start=1):
                if field_name is None:
                    continue
                v = coco.get(field_name)
                inputs_ws.cell(row=r, column=col_idx, value=v)
            written += 1

    # Segments table (Eric 2026-05-08 item 2) — optional segmented revenue model.
    # Layout: col 1=name, 2=start_year, 3=initial revenue (revenue_y0 if start_year=0,
    # else initial_revenue), 4-8=revenue_growth Y1-Y5, 9-13=gross_margin Y1-Y5,
    # 14-18=per-stream opex % Y1-Y5 (carve-out trigger), 19=source,
    # 20=growth_basis, 21=contractual_support.
    if "segments_table" in wb.defined_names:
        dn = wb.defined_names["segments_table"]
        text = dn.attr_text
        _, range_part = text.rsplit("!", 1)
        start_addr, _ = range_part.split(":")
        start_addr = start_addr.replace("$", "")
        _, start_row = cell_addr_components(start_addr)
        all_segs = (payload.get("projections") or {}).get("segments") or []
        if len(all_segs) > SEGMENT_ROWS:
            vr.err(
                f"projections.segments has {len(all_segs)} streams but the workpaper "
                f"has only {SEGMENT_ROWS} slots; the extra streams would be dropped "
                f"silently and the Projections itemisation would not tie. Raise "
                f"SEGMENT_ROWS in build_skeleton.py and regenerate the skeleton."
            )
        segs = all_segs[:SEGMENT_ROWS]
        for i, seg in enumerate(segs):
            r = start_row + i
            inputs_ws.cell(row=r, column=1, value=seg.get("name"))
            inputs_ws.cell(row=r, column=2, value=seg.get("start_year"))
            initial = (
                seg.get("revenue_y0")
                if (seg.get("start_year") or 0) == 0
                else seg.get("initial_revenue")
            )
            inputs_ws.cell(row=r, column=3, value=initial)
            growth = seg.get("revenue_growth") or []
            for k, g in enumerate(growth[:5]):
                inputs_ws.cell(row=r, column=4 + k, value=g)
            gm = seg.get("gross_margin") or []
            # If gross_margin not given but cogs_pct is, derive (1 - cogs_pct)
            if not gm and seg.get("cogs_pct"):
                gm = [None if c is None else 1.0 - c for c in seg["cogs_pct"]]
            for k, g in enumerate(gm[:5]):
                inputs_ws.cell(row=r, column=9 + k, value=g)
            opex = seg.get("opex_pct_revenue") or []
            for k, o in enumerate(opex[:5]):
                inputs_ws.cell(row=r, column=14 + k, value=o)
            inputs_ws.cell(row=r, column=19, value=seg.get("source"))
            inputs_ws.cell(row=r, column=20, value=seg.get("growth_basis"))
            inputs_ws.cell(row=r, column=21, value=seg.get("contractual_support"))
            written += 1

    # Precedent table
    if "precedents_table" in wb.defined_names:
        dn = wb.defined_names["precedents_table"]
        text = dn.attr_text
        sheet_part, range_part = text.rsplit("!", 1)
        start_addr, _ = range_part.split(":")
        start_addr = start_addr.replace("$", "")
        _, start_row = cell_addr_components(start_addr)
        precedents = (payload.get("precedents") or [])[:15]
        for i, p in enumerate(precedents):
            r = start_row + i
            for col_idx, field_name in enumerate(PRECEDENT_FIELDS, start=1):
                v = p.get(field_name)
                inputs_ws.cell(row=r, column=col_idx, value=v)
            written += 1

    return written


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _find_soffice() -> str | None:
    """Locate the LibreOffice headless binary. Returns None if not installed."""
    import shutil as _sh
    # macOS cask install path
    mac_path = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
    if Path(mac_path).exists():
        return mac_path
    # Linux / PATH
    for name in ("soffice", "libreoffice"):
        p = _sh.which(name)
        if p:
            return p
    return None


def _recalc_with_libreoffice(xlsx_path: Path, vr: ValidationResult | None = None) -> bool:
    """Open xlsx_path in LibreOffice headless, force formula recalc, and write
    the cached values back into the same file. Returns True on success, False
    if LibreOffice isn't installed or the recalc errored. Non-fatal — the
    caller decides whether to warn or fail."""
    import subprocess as _sp
    import tempfile as _tmp
    soffice = _find_soffice()
    if soffice is None:
        return False
    with _tmp.TemporaryDirectory(prefix="lo-recalc-") as td:
        try:
            # `--convert-to xlsx --outdir td` opens, recalcs, saves to td/<name>.xlsx
            proc = _sp.run(
                [soffice, "--headless", "--calc",
                 "--convert-to", "xlsx", "--outdir", td, str(xlsx_path)],
                capture_output=True, text=True, timeout=120,
            )
            if proc.returncode != 0:
                if vr is not None:
                    vr.warn(f"LibreOffice recalc rc={proc.returncode}: {proc.stderr[:200]}")
                return False
            converted = Path(td) / xlsx_path.name
            if not converted.exists():
                return False
            # Replace the original with the recalced copy (preserves cached values).
            shutil.copy(converted, xlsx_path)
            return True
        except (_sp.TimeoutExpired, OSError) as e:
            if vr is not None:
                vr.warn(f"LibreOffice recalc failed: {type(e).__name__}: {e}")
            return False


def export_values_only(src_path: Path, dst_path: Path) -> tuple[bool, str]:
    """Produce a values-only copy of a populated workpaper for external
    circulation: every formula cell replaced by its computed value, formatting
    and layout preserved, and all model internals stripped (hidden _meta inputs
    sheet, _dropdowns helper sheet, defined names).

    Requires computed cell values: runs a LibreOffice headless recalc first;
    if LibreOffice is unavailable, falls back to whatever cached values the
    file already carries (e.g. a workbook the analyst opened in Excel, saved,
    and re-uploaded). Returns (ok, message)."""
    import tempfile as _tmp

    with _tmp.TemporaryDirectory(prefix="values-only-") as td:
        work = Path(td) / src_path.name
        shutil.copy(src_path, work)
        recalced = _recalc_with_libreoffice(work)

        wb_vals = load_workbook(work, data_only=True)
        wb = load_workbook(work)

        # Sentinel: the DCF EV cell always carries a formula in a populated
        # workpaper. If it has no cached value, we have nothing to paste.
        sentinel = None
        if "DCF" in wb_vals.sheetnames:
            sentinel = wb_vals["DCF"]["I27"].value
        if sentinel is None:
            return False, (
                "No computed cell values available for the values-only export. "
                + ("LibreOffice recalc failed on this workbook."
                   if recalced else
                   "LibreOffice is not installed on this server, and the workbook "
                   "has no cached values. Open the workpaper in Excel, save it, "
                   "re-upload it via 'Re-upload', then generate the values-only "
                   "copy again.")
            )

        replaced = 0
        for ws in wb.worksheets:
            vs = wb_vals[ws.title]
            for row in ws.iter_rows():
                for cell in row:
                    v = cell.value
                    if isinstance(v, str) and v.startswith("="):
                        cell.value = vs.cell(row=cell.row, column=cell.column).value
                        replaced += 1

        # Strip model internals — the external file must not expose the inputs
        # JSON (goal-seek levers, rationales), helper enum sheets, or named
        # ranges that reveal parameter identifiers.
        for hidden in ("_meta", "_dropdowns"):
            if hidden in wb.sheetnames:
                del wb[hidden]
        for name in list(wb.defined_names.keys()):
            del wb.defined_names[name]

        wb.save(dst_path)
        return True, (
            f"Values-only workbook written ({replaced} formula cells converted"
            + ("; recalculated via LibreOffice)" if recalced else "; used cached values)")
        )


def add_actuals(src: Path, dst: Path, actuals: dict) -> bool:
    """A copy of a finished workpaper with the "Actual vs Forecast" sheet
    added. Every other sheet keeps its content. Returns whether the copy
    carries computed values (needs LibreOffice)."""
    from actuals_sheet import add_sheet  # type: ignore
    wb = load_workbook(src)
    add_sheet(wb, actuals, "roll_forward" if actuals.get("mode") == "roll_forward" else "tracking_only")
    wb.save(dst)
    return _recalc_with_libreoffice(dst)


def export(json_path: Path, skeleton_path: Path, output_path: Path, actuals: dict | None = None) -> ValidationResult:
    if not skeleton_path.exists():
        # Auto-build skeleton if missing
        from build_skeleton import build  # type: ignore
        build()
    if not json_path.exists():
        raise FileNotFoundError(f"JSON inputs not found: {json_path}")

    with json_path.open() as f:
        payload = json.load(f)

    vr = ValidationResult()
    normalize_payload(payload, vr)
    validate_payload(payload, vr)
    validate_segment_reconciliation(payload, vr)
    validate_sources_completeness(payload, vr)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(skeleton_path, output_path)

    wb = load_workbook(output_path)
    n_scalar = populate_scalars(wb, payload, vr)
    n_table = populate_tables(wb, payload, vr)
    n_hist = populate_historical_fs(wb, payload, vr)
    n_coco = populate_coco_metrics(wb, payload, vr)
    # Eric 2026-05-08 item 8 — stash the full inputs JSON in a hidden sheet so
    # the re-upload parser can use it as a high-fidelity baseline and only
    # overlay the visible-cell edits the user made. Without this, fields not
    # rendered in the visible Inputs sheet (rationales, segments, new schema
    # additions) would be lost across a download → edit → upload cycle.
    if "_meta" in wb.sheetnames:
        del wb["_meta"]
    meta_ws = wb.create_sheet("_meta")
    meta_ws.sheet_state = "hidden"
    meta_ws["A1"] = "inputs_json_baseline"
    meta_ws["A2"] = json.dumps(payload, default=str)
    if payload.get("roll_forward") or actuals:
        from actuals_sheet import add_sheet, apply_roll_forward  # type: ignore
        rolled = apply_roll_forward(wb, payload)
        if actuals:
            add_sheet(wb, actuals, "roll_forward" if rolled or payload.get("roll_forward") else "tracking_only")
    wb.save(output_path)

    # Force Excel-formula recalc so the saved xlsx carries cached values for
    # every formula. Without this, the dashboard (which used to recompute the
    # DCF in Python) drifts ~1-2% from what the analyst sees when they open
    # the xlsx — the Python and Excel cascades round differently at the WACC
    # build step. Now the dashboard reads xlsx-cached values directly so they
    # always agree.
    recalc_ok = _recalc_with_libreoffice(output_path, vr)
    if not recalc_ok:
        vr.warn(
            "Skipped Excel formula recalc (LibreOffice unavailable); "
            "dashboard may show ~1-2% drift from the xlsx until the analyst "
            "opens the file in Excel and saves it back."
        )

    print(f"Scalars written:    {n_scalar}")
    print(f"Table rows written: {n_table}")
    print(f"Historical FS cells: {n_hist}")
    print(f"CoCo metric cells:   {n_coco}")
    print(f"Errors:   {len(vr.errors)}")
    print(f"Warnings: {len(vr.warnings)}")
    for e in vr.errors:
        print(f"  ERROR:   {e}")
    for w in vr.warnings:
        print(f"  WARNING: {w}")
    print(f"Output: {output_path}")
    return vr


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", type=Path, required=True, help="Path to JSON inputs file")
    parser.add_argument("--skeleton", type=Path, default=DEFAULT_SKELETON,
                        help=f"Path to skeleton xlsx (default: {DEFAULT_SKELETON})")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT,
                        help=f"Path to write populated xlsx (default: {DEFAULT_OUTPUT})")
    args = parser.parse_args(argv)
    vr = export(args.json, args.skeleton, args.output)
    return 0 if vr.ok else 2


if __name__ == "__main__":
    sys.exit(main())
