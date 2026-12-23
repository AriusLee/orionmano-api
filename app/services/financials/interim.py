"""Pro-rata, LTM, annualisation and variance of latest actuals vs the forecast.

Pure arithmetic: no database, no LLM, nothing company-specific. Callers pass
periods already converted to the model's currency and unit
(services/financials/actuals.py does the loading and converting).

Conventions
  - Months are absolute indices (year * 12 + month - 1); a window is
    [start, end). FY2026 is the year ENDING in 2026, whatever the year end.
  - Cost lines (COGS, opex, D&A, tax) are positive magnitudes here.
  - Subtotals are composed from their component lines, so each column adds up.
    What a reported subtotal contains beyond those components (other income,
    finance costs) is carried as a residual at that subtotal.
  - A negative item (operating loss, negative EBITDA, net loss) is never
    pro-rated or annualised in an interim period: it is shown as reported.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

BASE_LINES = ("revenue", "cogs", "opex", "da", "tax")
COST_LINES = {"cogs", "opex", "da", "tax"}
# subtotal -> (previous subtotal or line, line deducted from it)
CHAIN: dict[str, tuple[str, str | None]] = {
    "gross_profit": ("revenue", "cogs"),
    "ebitda": ("gross_profit", "opex"),
    "ebit": ("ebitda", "da"),
    "profit_before_tax": ("ebit", None),
    "net_income": ("profit_before_tax", "tax"),
}
LINE_ORDER = ("revenue", "cogs", "gross_profit", "opex", "ebitda", "da", "ebit",
              "profit_before_tax", "tax", "net_income")
LINE_LABELS = {
    "revenue": "Revenue", "cogs": "Cost of sales", "gross_profit": "Gross profit",
    "opex": "Operating expenses", "ebitda": "EBITDA", "da": "Depreciation & amortisation",
    "ebit": "EBIT", "profit_before_tax": "Profit before tax", "tax": "Tax", "net_income": "Net profit",
}
RATIOS = (
    ("gross_margin", "Gross margin", "gross_profit", True),
    ("ebitda_margin", "EBITDA margin", "ebitda", True),
    ("opex_ratio", "Opex % of revenue", "opex", False),
)
BASIS_LABELS = {
    "seasonal_prior_year": "seasonal (prior-year share)",
    "time": "time (months / 12)",
    "manual": "manual seasonality",
    "annual": "full year",
}
DEFAULT_BANDS = {"on_track": 0.05, "watch": 0.15}
_OPEX_PARTS = ("opex_selling", "opex_staff", "opex_rent", "opex_professional", "opex_rnd", "opex_other")
_EPS = 1e-9


class InterimError(ValueError):
    """A period or request the calculation cannot accept."""


# ─── Fiscal calendar ─────────────────────────────────────────────────────────

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS |= {name.lower(): i for i, name in enumerate(calendar.month_abbr) if name}


def fye_month(text: str | None) -> int | None:
    """Month (1-12) the fiscal year ends in: "31 December", "Mar 31",
    "31/03", "2025-10-31". None when not stated: a guess would put interim
    figures in the wrong fiscal year without anyone noticing."""
    s = (text or "").strip().lower()
    for word in re.findall(r"[a-z]+", s):
        for name, m in _MONTHS.items():
            if word == name or (len(word) >= 3 and name.startswith(word)):
                return m
    iso = re.search(r"\d{4}-(\d{1,2})(?:-\d{1,2})?", s)
    if iso and 1 <= int(iso.group(1)) <= 12:
        return int(iso.group(1))
    dm = re.search(r"\b(\d{1,2})\s*[/.\-]\s*(\d{1,2})\b", s)
    if dm:
        a, b = int(dm.group(1)), int(dm.group(2))
        if 1 <= b <= 12:
            return b
        if 1 <= a <= 12:
            return a
    return None


def boundary(d: date) -> int:
    """Month index just after a period ending on `d`, snapped to the nearest
    month end (30 Jun and 28 Jun both close June; 5 Jul also closes June)."""
    idx = d.year * 12 + d.month - 1
    return idx + 1 if d.day >= 16 else idx


def start_index(d: date) -> int:
    idx = d.year * 12 + d.month - 1
    return idx if d.day <= 15 else idx + 1


def fy_start(fiscal_year: int, fye: int) -> int:
    return fiscal_year * 12 + fye - 12


def fiscal_year_of(end: int, fye: int) -> int:
    """Fiscal year containing the month just before boundary `end`."""
    last = end - 1
    year, month = divmod(last, 12)
    return year if month + 1 <= fye else year + 1


def month_first(idx: int) -> date:
    return date(idx // 12, idx % 12 + 1, 1)


def month_last(end: int) -> date:
    y, m = divmod(end - 1, 12)
    return date(y, m + 1, calendar.monthrange(y, m + 1)[1])


_DISCRETE = {(3, 6): "Q2", (6, 9): "Q3", (9, 12): "Q4", (6, 12): "H2"}


def span_tag(a: int, b: int) -> str | None:
    """"H1", "9M", "Q3" for months a..b of a fiscal year; None if it has none."""
    return {3: "Q1", 6: "H1"}.get(b, f"{b}M") if a == 0 else _DISCRETE.get((a, b))


def code_for(fiscal_year: int, fye: int, a: int, b: int) -> str | None:
    """Period code for months a..b of the fiscal year. As in the rest of the
    platform, an interim code carries the calendar year the period ends in:
    with a March year end, the six months to 30 Sep 2025 are H1_2025 although
    they belong to FY2026."""
    if (a, b) == (0, 12):
        return f"FY{fiscal_year}"
    tag = span_tag(a, b)
    return f"{tag}_{month_last(fy_start(fiscal_year, fye) + b).year}" if tag else None


def fiscal_year_for_label(label: str, fye: int) -> int | None:
    """The fiscal year a period code belongs to (see code_for)."""
    m, win = re.search(r"(\d{4})", label), window_for_label(label)
    if m is None or win is None:
        return None
    year = int(m.group(1))
    if win == (0, 12):
        return year
    return year + year - month_last(fy_start(year, fye) + win[1]).year


def window_for_label(label: str) -> tuple[int, int] | None:
    """(a, b) months into the fiscal year for a period code."""
    tag = label.split("_")[0].upper() if "_" in label else label.upper()
    if re.fullmatch(r"FY\d{4}A?", tag):
        return 0, 12
    fixed = {"Q1": (0, 3), "H1": (0, 6), "Q2": (3, 6), "Q3": (6, 9), "Q4": (9, 12), "H2": (6, 12)}
    if tag in fixed:
        return fixed[tag]
    m = re.fullmatch(r"(\d{1,2})M", tag)
    if m and 1 <= int(m.group(1)) <= 12:
        return 0, int(m.group(1))
    return None


def derive_period(period_type: str, end: date, fye: int, start: date | None = None,
                  months: int | None = None) -> dict[str, Any]:
    """Everything the entry form shows from the type and dates. Raises
    InterimError on a period the platform must refuse."""
    if period_type not in ("interim", "annual"):
        raise InterimError("Choose Interim or Annual")
    e = boundary(end)
    fy = fiscal_year_of(e, fye)
    fs = fy_start(fy, fye)
    s = start_index(start) if start else fs
    if s < fs:
        raise InterimError(
            f"The period crosses the fiscal year end ({month_last(fs).strftime('%d %b %Y')}). "
            "Enter each fiscal year separately.")
    n = e - s
    if n <= 0:
        raise InterimError("The period covers 0 months; check the start and end dates")
    if months is not None and not 1 <= months <= 12:
        raise InterimError("Months covered must be between 1 and 12")
    if period_type == "annual" and (n != 12 or (months not in (None, 12))):
        raise InterimError(f"An annual period must cover 12 months; this covers {months if months not in (None, 12) else n}")
    if period_type == "interim" and (n >= 12 or months == 12):
        raise InterimError("A 12-month period is annual, not interim")
    if months is not None and months != n:
        raise InterimError(f"The dates cover {n} months, not {months}; change the start or end date")
    a, b = s - fs, e - fs
    code = code_for(fy, fye, a, b)
    if code is None:
        raise InterimError(
            "A period that doesn't start on the first day of the fiscal year must be a quarter or the second half")
    return {
        "label": code, "period_type": period_type, "fiscal_year": fy,
        "period_start": month_first(s), "period_end": month_last(e),
        "months_covered": n, "cumulative": a == 0,
        "time_factor": n / 12, "a": a, "b": b,
    }


# ─── Periods ─────────────────────────────────────────────────────────────────

@dataclass
class Period:
    """One actual (or stored forecast) column, in model currency and unit."""
    label: str
    fiscal_year: int
    a: int  # months into the fiscal year, start (inclusive)
    b: int  # … and end (exclusive)
    lines: dict[str, float]
    annual: bool = False
    flagged: bool = False  # open "needs review" flags
    derived: set[str] = field(default_factory=set)
    capex: float | None = None
    one_offs: list[dict[str, Any]] = field(default_factory=list)
    segments: dict[str, float] = field(default_factory=dict)
    fx_effect: dict[str, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    balance: dict[str, float] = field(default_factory=dict)

    @property
    def months(self) -> int:
        return self.b - self.a


def standard_lines(raw: dict[str, float | None]) -> tuple[dict[str, float], set[str], list[str]]:
    """The ten P&L lines from catalogue figures, filling a missing line only
    when the others determine it. Returns (lines, derived keys, notes)."""
    def g(k: str) -> float | None:
        v = raw.get(k)
        return float(v) if v is not None else None

    def mag(k: str) -> float | None:
        v = g(k)
        return abs(v) if v is not None else None

    notes: list[str] = []
    out: dict[str, float | None] = {
        "revenue": g("revenue"), "cogs": mag("cogs"), "gross_profit": g("gross_profit"),
        "opex": mag("opex_total"), "ebitda": g("ebitda"), "da": mag("da"), "ebit": g("ebit"),
        "profit_before_tax": g("profit_before_tax"), "tax": mag("tax_expense"), "net_income": g("net_income"),
    }
    given = {k for k, v in out.items() if v is not None}
    interest = mag("interest_expense")

    def fill(key: str, *vals: float | None, f) -> None:
        if out[key] is None and all(v is not None for v in vals):
            out[key] = f(*vals)

    if out["opex"] is None:
        parts = [mag(k) for k in _OPEX_PARTS]
        if any(v is not None for v in parts):
            out["opex"] = sum(v for v in parts if v is not None)
    fill("gross_profit", out["revenue"], out["cogs"], f=lambda r, c: r - c)
    fill("cogs", out["revenue"], out["gross_profit"], f=lambda r, p: r - p)
    fill("ebit", out["ebitda"], out["da"], f=lambda e, d: e - d)
    fill("ebit", out["profit_before_tax"], interest, f=lambda p, i: p + i)
    fill("ebitda", out["ebit"], out["da"], f=lambda e, d: e + d)

    # Reported opex often includes D&A; the model's opex never does. Take it
    # out when the reported EBIT shows it is in there, so both sides match.
    gp, opex, ebit, da = out["gross_profit"], out["opex"], out["ebit"], out["da"]
    if None not in (gp, opex, ebit, da) and da and "ebit" in given and "opex" in given:
        other = g("other_income") or 0.0
        tol = 0.005 * max(abs(out["revenue"] or 0), 1.0)
        if da > 2 * tol and min(abs(gp - opex - ebit), abs(gp - opex + other - ebit)) <= tol:
            out["opex"] = opex - da
            notes.append("Reported operating expenses include depreciation & amortisation; "
                         "it is taken out here because the model's operating expenses exclude it.")
    fill("ebitda", out["gross_profit"], out["opex"], f=lambda p, o: p - o)
    fill("opex", out["gross_profit"], out["ebitda"], f=lambda p, e: p - e)
    if out["profit_before_tax"] is not None and out["net_income"] is not None:
        # Gives the right sign for a tax credit, which |tax| cannot.
        out["tax"] = out["profit_before_tax"] - out["net_income"]
    fill("net_income", out["profit_before_tax"], out["tax"], f=lambda p, t: p - t)
    lines = {k: v for k, v in out.items() if v is not None}
    return lines, set(lines) - given, notes


def combine(chain: list[Period]) -> Period:
    """Add up consecutive periods into one window (H1 + Q3 = 9M). A line
    counts only when every piece has it."""
    if len(chain) == 1:
        return chain[0]
    keys = set.intersection(*(set(p.lines) for p in chain))
    segs: dict[str, float] = {}
    for p in chain:
        for k, v in p.segments.items():
            segs[k] = segs.get(k, 0.0) + v
    if not all(p.segments for p in chain):
        segs = {}
    notes: list[str] = []
    for p in chain:
        notes += [n for n in p.notes if n not in notes]
    return Period(
        label=" + ".join(p.label for p in chain), fiscal_year=chain[0].fiscal_year,
        a=chain[0].a, b=chain[-1].b,
        lines={k: sum(p.lines[k] for p in chain) for k in keys},
        flagged=any(p.flagged for p in chain),
        derived={k for p in chain for k in p.derived if k in keys},
        capex=sum(p.capex for p in chain) if all(p.capex is not None for p in chain) else None,
        one_offs=[o for p in chain for o in p.one_offs], segments=segs,
        fx_effect={k: sum(p.fx_effect.get(k, 0.0) for p in chain) for k in keys if any(p.fx_effect for p in chain)},
        notes=notes, balance=chain[-1].balance,
    )


def window(periods: list[Period], fy: int, a: int, b: int) -> Period | None:
    """Actuals for months a..b of a fiscal year: one period that covers
    exactly that, else consecutive periods that add up to it."""
    mine = [p for p in periods if p.fiscal_year == fy]
    for p in mine:
        if (p.a, p.b) == (a, b):
            return p
    for p in sorted(mine, key=lambda x: x.months, reverse=True):
        if p.b == b and p.a > a:
            head = window(mine, fy, a, p.a)
            if head is not None:
                return combine([head, p])
    return None


def latest_window(periods: list[Period], fy: int) -> Period | None:
    """The year's furthest year-to-date actual. A lone quarter that nothing
    completes stands on its own."""
    mine = [p for p in periods if p.fiscal_year == fy]
    for b in sorted({p.b for p in mine}, reverse=True):
        w = window(mine, fy, 0, b)
        if w is not None:
            return w
    return max(mine, key=lambda p: p.b, default=None)


# ─── Forecast ────────────────────────────────────────────────────────────────

@dataclass
class Forecast:
    """Full-year forecast for one fiscal year."""
    lines: dict[str, float]
    streams: dict[str, float] = field(default_factory=dict)
    capex: float | None = None
    derived: bool = False
    source: str = "model"  # model | management
    # [(y index, weight)] of the model years it was built from
    weights: list[tuple[int, float]] = field(default_factory=list)
    label: str = ""


def y_window(y: int, valuation_boundary: int) -> tuple[int, int]:
    return valuation_boundary + 12 * (y - 1), valuation_boundary + 12 * y


def fy_weights(fy: int, fye: int, valuation_boundary: int, n_years: int) -> list[tuple[int, float]] | None:
    """How a fiscal year is made up of model years: Y1 is the 12 months after
    the valuation date, Y0 the 12 before it. None when the model doesn't
    cover the year, or covers it with the base year alone."""
    fs = fy_start(fy, fye)
    out = []
    for y in range(0, n_years + 1):
        s, e = y_window(y, valuation_boundary)
        n = min(e, fs + 12) - max(s, fs)
        if n > 0:
            out.append((y, n / 12))
    if abs(sum(w for _, w in out) - 1) > _EPS or not any(y >= 1 for y, _ in out):
        return None
    return out


def model_years(inputs: dict, proj: dict) -> tuple[list[dict[str, float]], list[dict[str, float]], list[float]]:
    """(lines, streams, capex) per model year Y0..Yn, from the DCF engine's
    projections. The model carries no finance costs, so PBT equals EBIT."""
    p = inputs.get("projections") or {}
    n = len(proj["revenue"]) - 1

    def compose(rev, gp, opex, da, tax) -> dict[str, float]:
        ebitda = gp - opex
        ebit = ebitda - da
        return {"revenue": rev, "cogs": rev - gp, "gross_profit": gp, "opex": opex, "ebitda": ebitda,
                "da": da, "ebit": ebit, "profit_before_tax": ebit, "tax": tax, "net_income": ebit - tax}

    years = [compose(proj["revenue"][y], proj["gross_profit"][y - 1],
                     proj["gross_profit"][y - 1] - proj["ebitda"][y - 1],
                     -proj["da"][y - 1], -proj["tax"][y - 1]) for y in range(1, n + 1)]
    rev0 = proj["revenue"][0]
    ratio = rev0 / years[0]["revenue"] if years and years[0]["revenue"] else 0.0

    def y0(key: str, fallback: str) -> float:
        v = p.get(key)
        return float(v) if isinstance(v, (int, float)) else years[0][fallback] * ratio if years else 0.0

    gp0 = y0("gross_profit_y0", "gross_profit")
    opex0 = abs(y0("opex_y0", "opex"))
    da0 = (float(p["ebitda_y0"]) - float(p["ebit_y0"])
           if isinstance(p.get("ebitda_y0"), (int, float)) and isinstance(p.get("ebit_y0"), (int, float))
           else (years[0]["da"] * ratio if years else 0.0))
    base = compose(rev0, gp0, opex0, da0, abs(y0("tax_y0", "tax")))
    streams = [{str(s.get("name") or "?"): s["revenue"][y] for s in proj.get("by_segment") or []} for y in range(n + 1)]
    capex = [abs(proj["capex"][0]) * ratio if years else 0.0] + [abs(c) for c in proj["capex"]]
    return [base, *years], streams, capex


def model_forecast(fy: int, fye: int, valuation_boundary: int, inputs: dict, proj: dict) -> Forecast | None:
    lines, streams, capex = model_years(inputs, proj)
    weights = fy_weights(fy, fye, valuation_boundary, len(lines) - 1)
    if weights is None:
        return None
    names = {n for s in streams for n in s}
    derived = len(weights) > 1
    return Forecast(
        lines={k: sum(lines[y][k] * w for y, w in weights) for k in LINE_ORDER},
        streams={n: sum(streams[y].get(n, 0.0) * w for y, w in weights) for n in names},
        capex=sum(capex[y] * w for y, w in weights),
        derived=derived, weights=weights,
        label=" + ".join(f"{round(w * 12)}/12 of Y{y}" for y, w in weights) if derived else f"Y{weights[0][0]}",
    )


# ─── Pro-rata ────────────────────────────────────────────────────────────────

@dataclass
class Shares:
    """Share of the full year each line should have earned by now."""
    basis: str  # seasonal_prior_year | time | manual | annual
    revenue: float
    by_line: dict[str, float] = field(default_factory=dict)
    # line -> "own" (its own prior-year share) or "revenue"
    source: dict[str, str] = field(default_factory=dict)

    def of(self, line: str) -> float:
        return self.by_line.get(line, self.revenue)


def _as_reported(w: Period, value: float | None) -> bool:
    """A negative item in an interim period: shown as is, never pro-rated."""
    return w.months < 12 and value is not None and value < 0


def seasonal_shares(w: Period, prior_fy: Period | None, prior_w: Period | None,
                    forecast_revenue: float | None) -> tuple[Shares | None, str | None]:
    """Prior-year seasonal shares, or (None, why the prior year can't be used)."""
    span = _span_name(w)
    if prior_fy is None and prior_w is None:
        return None, f"no FY{w.fiscal_year - 1} actuals to take the seasonal pattern from"
    if prior_fy is None:
        return None, f"no full-year FY{w.fiscal_year - 1} actual"
    if prior_w is None:
        return None, f"no {span} comparative for FY{w.fiscal_year - 1}"
    fy_rev, w_rev = prior_fy.lines.get("revenue"), prior_w.lines.get("revenue")
    if not fy_rev or not w_rev or fy_rev <= 0 or w_rev <= 0:
        return None, f"FY{w.fiscal_year - 1} has no usable revenue"
    if prior_fy.flagged or prior_w.flagged:
        which = prior_fy.label if prior_fy.flagged else prior_w.label
        return None, f"{which} has open 'needs review' flags. Seasonal is used automatically once they are all reviewed"
    if forecast_revenue and fy_rev < 0.1 * forecast_revenue:
        return None, f"FY{w.fiscal_year - 1} revenue is under 10% of the forecast, too small to be a base"
    p = w_rev / fy_rev
    if not 0 < p < 1:
        return None, f"{prior_w.label} revenue is not below the FY{w.fiscal_year - 1} total"
    out = Shares("seasonal_prior_year", p)
    for line in BASE_LINES:
        x, y = prior_w.lines.get(line), prior_fy.lines.get(line)
        own = line != "revenue" and x and y and x > 0 and y > 0 and 0 < x / y < 1
        out.by_line[line] = x / y if own else p
        out.source[line] = "own" if own or line == "revenue" else "revenue"
    return out, None


def _span_name(w: Period) -> str:
    return f"FY{w.fiscal_year}" if w.months == 12 else span_tag(w.a, w.b) or f"{w.months}-month"


def choose_shares(w: Period, prior_fy: Period | None, prior_w: Period | None, forecast_revenue: float | None,
                  settings: dict) -> tuple[Shares, list[Shares], list[str]]:
    """(the basis used, the other bases available, notes on any fallback)."""
    if w.months == 12:
        return Shares("annual", 1.0), [], []
    time = Shares("time", w.months / 12)
    seasonal, why = seasonal_shares(w, prior_fy, prior_w, forecast_revenue)
    manual = None
    raw = (settings.get("manual_seasonality") or {}).get(_span_name(w))
    if isinstance(raw, (int, float)) and 0 < raw < 1:
        manual = Shares("manual", float(raw))
    want = settings.get("pro_rata_basis") or "seasonal_prior_year"
    notes: list[str] = []
    if want == "manual" and manual is not None:
        used = manual
    elif want == "time":
        used = time
    elif seasonal is not None:
        used = seasonal
        if want == "manual":
            notes.append(f"No manual share is set for {_span_name(w)}; the prior-year seasonal share is used instead.")
    else:
        used = time
        notes.append(f"Time basis used: {why}.")
    return used, [s for s in (seasonal, time, manual) if s is not None and s is not used], notes


# ─── Table ───────────────────────────────────────────────────────────────────

_ONE_OFF_TARGET = {"revenue": "revenue", "cogs": "cogs", "opex": "opex", "opex_total": "opex",
                   **{k: "opex" for k in _OPEX_PARTS}, "da": "da", "tax_expense": "tax", "tax": "tax"}


def one_off_lines(items: list[dict[str, Any]]) -> dict[str, float]:
    """One-off amounts per P&L line, subtotals included. An amount is as it
    appears on its line: a one-off cost on a cost line is positive; on any
    other line it is signed by its effect on profit."""
    base = {k: 0.0 for k in BASE_LINES}
    other = interest = 0.0
    for it in items or []:
        amount, line = float(it.get("amount") or 0), str(it.get("line") or "other_income")
        if line in _ONE_OFF_TARGET:
            base[_ONE_OFF_TARGET[line]] += amount
        elif line == "interest_expense":
            interest -= amount
        else:
            other += amount
    out = dict(base)
    out["gross_profit"] = base["revenue"] - base["cogs"]
    out["ebitda"] = out["gross_profit"] - base["opex"] + other
    out["ebit"] = out["ebitda"] - base["da"]
    out["profit_before_tax"] = out["ebit"] + interest
    out["net_income"] = out["profit_before_tax"] - base["tax"]
    return out


def _compose(vals: dict[str, float | None], key: str) -> float | None:
    prev, minus = CHAIN[key]
    x, y = vals.get(prev), (vals.get(minus) if minus else 0.0)
    return None if x is None or y is None else x - y


def prorated(forecast: dict[str, float], shares: Shares) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for k in LINE_ORDER:
        if k in CHAIN:
            out[k] = _compose(out, k)
            if out[k] is None and forecast.get(k) is not None:
                out[k] = forecast[k] * shares.revenue
        else:
            out[k] = forecast[k] * shares.of(k) if forecast.get(k) is not None else None
    return out


def annualised(actual: dict[str, float], one_offs: dict[str, float], shares: Shares) -> dict[str, float | None]:
    """(A − one-offs) / p + one-offs, line by line; subtotals add up."""
    out: dict[str, float | None] = {}
    for k in LINE_ORDER:
        a, o = actual.get(k), one_offs.get(k, 0.0)
        if a is None:
            out[k] = None
        elif k in CHAIN and _compose(out, k) is not None:
            residual = a - _compose(actual, k)
            residual_one_off = o - _compose(one_offs, k)
            out[k] = _compose(out, k) + (residual - residual_one_off) / shares.revenue + residual_one_off
        else:
            out[k] = (a - o) / shares.of(k) + o
    return out


def status_for(variance_pct: float | None, favourable: bool | None, bands: dict[str, float]) -> str | None:
    """on_track within the first band, watch within the second, off_track
    beyond. A gap in the right direction beyond the first band is "ahead"."""
    if variance_pct is None:
        return None
    size = abs(variance_pct)
    if size <= bands["on_track"] + _EPS:
        return "on_track"
    if favourable:
        return "ahead"
    return "watch" if size <= bands["watch"] + _EPS else "off_track"


def _variance(actual: float | None, target: float | None, cost: bool, bands: dict) -> dict[str, Any]:
    if actual is None or target is None:
        return {"variance": None, "variance_pct": None, "favourable": None, "status": None}
    v = actual - target
    pct = v / abs(target) if abs(target) > _EPS else None
    fav = None if abs(v) < _EPS else (v < 0) == cost
    return {"variance": v, "variance_pct": pct, "favourable": fav, "status": status_for(pct, fav, bands)}


def line_table(w: Period, fc: Forecast | None, shares: Shares, ltm: dict[str, float], prior_fy: Period | None,
               prior_w: Period | None, bands: dict[str, float]) -> list[dict[str, Any]]:
    f = fc.lines if fc else {}
    fp = prorated(f, shares)
    offs = one_off_lines(w.one_offs)
    ann = annualised(w.lines, offs, shares)
    rows = []
    for k in LINE_ORDER:
        a = w.lines.get(k)
        # Subtotals are still composed through a loss, so the lines below one add up.
        loss_fc, loss_a = _as_reported(w, f.get(k)), _as_reported(w, a)
        target = None if loss_fc else fp.get(k)
        rows.append({
            "key": k, "label": LINE_LABELS[k], "is_cost": k in COST_LINES,
            "forecast": f.get(k), "factor": (None if loss_fc else shares.of(k) if k in BASE_LINES else
                                             (fp[k] / f[k] if fp.get(k) is not None and f.get(k) else None)),
            "factor_source": shares.source.get(k), "prorated": target, "actual": a,
            "forecast_not_prorated": loss_fc, "actual_not_prorated": loss_a,
            "derived": k in w.derived, "annualised": None if loss_a else ann.get(k), "ltm": ltm.get(k),
            "prior_fy": prior_fy.lines.get(k) if prior_fy else None,
            "prior_interim": prior_w.lines.get(k) if prior_w else None,
            "one_off": offs.get(k) or 0.0, "fx_effect": w.fx_effect.get(k),
            **_variance(a, target, k in COST_LINES, bands),
        })
    return rows


def ratio_rows(w: Period, fc: Forecast | None, shares: Shares, ltm: dict[str, float]) -> list[dict[str, Any]]:
    """Margins compare as percentages (points of difference), never pro-rated."""
    fp = prorated(fc.lines, shares) if fc else {}

    def ratio(vals: dict, key: str) -> float | None:
        r, x = vals.get("revenue"), vals.get(key)
        return x / r if r and x is not None else None

    out = []
    for key, label, line, higher_better in RATIOS:
        f_full = ratio(fc.lines, line) if fc else None
        f, a = ratio(fp, line), ratio(w.lines, line)
        if fc and _as_reported(w, fc.lines.get(line)):
            f = None
        diff = a - f if a is not None and f is not None else None
        out.append({"key": key, "label": label, "forecast": f_full, "prorated": f, "actual": a, "difference": diff,
                    "favourable": None if diff is None or abs(diff) < 5e-5 else (diff > 0) == higher_better,
                    "ltm": ratio(ltm, line)})
    return out


def norm_stream(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


def stream_rows(w: Period, fc: Forecast | None, shares: Shares, prior_fy: Period | None, prior_w: Period | None,
                bands: dict[str, float], configured: list[str]) -> list[dict[str, Any]]:
    """Revenue by stream, matched by name to the company's own streams."""
    names: dict[str, str] = {}
    for n in [*(fc.streams if fc else {}), *configured, *w.segments]:
        names.setdefault(norm_stream(n), n)

    def pick(d: dict[str, float] | None, key: str) -> float | None:
        hits = [v for n, v in (d or {}).items() if norm_stream(n) == key]
        return sum(hits) if hits else None

    rows = []
    for key, name in names.items():
        f = (pick(fc.streams, key) or 0.0) if fc else None
        a = pick(w.segments, key)
        x = pick(prior_w.segments, key) if prior_w else None
        y = pick(prior_fy.segments, key) if prior_fy else None
        own = shares.basis == "seasonal_prior_year" and x and y and 0 < x / y < 1
        p = x / y if own else shares.revenue
        row = {"name": name, "forecast": f, "factor": p, "prorated": f * p if f is not None else None, "actual": a,
               "annualised": a / p if a is not None and not _as_reported(w, a) else None,
               "ltm": y + a - x if None not in (x, y, a) else None,
               "variance": None, "variance_pct": None, "favourable": None, "status": None}
        if f is not None and abs(f) < _EPS:
            row["status"] = "unforecast" if a else "not_launched"
            row["variance"] = a if a else None
        elif f is not None and a is not None:
            row.update(_variance(a, f * p, False, bands))
        rows.append(row)
    return rows


def ltm_lines(w: Period, prior_fy: Period | None, prior_w: Period | None) -> dict[str, float]:
    """FY prior + YTD − prior YTD. For a full year it is the year itself."""
    if w.a == 0 and w.b == 12:
        return dict(w.lines)
    if w.a != 0 or prior_fy is None or prior_w is None:
        return {}
    return {k: prior_fy.lines[k] + w.lines[k] - prior_w.lines[k]
            for k in LINE_ORDER if k in prior_fy.lines and k in w.lines and k in prior_w.lines}


# ─── The whole comparison ────────────────────────────────────────────────────

def trend(periods: list[Period], fy: int, forecasts: dict[int, Forecast | None], shares_by_b: dict[int, float]) -> list[dict]:
    """Cumulative revenue and EBITDA at each period end, for the year and the
    one before, against the seasonal and straight-line paths."""
    out = []
    for year in (fy - 1, fy):
        fc = forecasts.get(year)
        ends = {p.b for p in periods if p.fiscal_year in (fy - 1, fy)} | {3, 6, 9, 12}
        points = []
        for b in sorted(ends):
            w = window(periods, year, 0, b)
            share = 1.0 if b == 12 else shares_by_b.get(b)
            pt: dict[str, Any] = {"months": b, "label": f"{b}M"}
            for k in ("revenue", "ebitda"):
                f = fc.lines.get(k) if fc else None
                if f is not None and f < 0:
                    f = None  # a forecast loss has no path through the year
                pt[k] = w.lines.get(k) if w else None
                pt[f"{k}_straight"] = f * b / 12 if f is not None else None
                pt[f"{k}_seasonal"] = f * share if f is not None and share is not None else None
            points.append(pt)
        out.append({"fiscal_year": year, "points": points, "has_forecast": fc is not None})
    return out


def track(periods: list[Period], forecast_for, settings: dict | None = None, fiscal_year: int | None = None,
          configured_streams: list[str] | None = None) -> dict[str, Any] | None:
    """Actual vs forecast for one fiscal year (the latest with actuals when
    not given). `forecast_for(fy)` returns a Forecast or None."""
    settings = settings or {}
    bands = {**DEFAULT_BANDS, **{k: float(v) for k, v in (settings.get("variance_bands") or {}).items() if v}}
    years = sorted({p.fiscal_year for p in periods})
    if not years:
        return None
    fy = fiscal_year if fiscal_year in years else years[-1]
    w = latest_window(periods, fy)
    if w is None:
        return None
    fc = forecast_for(fy)
    prior_fy = window(periods, fy - 1, 0, 12)
    prior_w = prior_fy if w.months == 12 else window(periods, fy - 1, w.a, w.b)
    f_rev = fc.lines.get("revenue") if fc else None
    used, others, notes = choose_shares(w, prior_fy, prior_w, f_rev, settings)
    notes += w.notes
    ltm = ltm_lines(w, prior_fy, prior_w)
    if not ltm and w.months < 12:
        notes.append(f"LTM needs the full year FY{fy - 1} and its {_span_name(w)} comparative.")
    if w.a != 0:
        notes.append(f"{w.label} is a single period with nothing before it this year, so it is compared "
                     "with that period's own share of the forecast.")
    if fc is None:
        notes.append(f"The forecast does not cover FY{fy}, so there is nothing to compare with.")
    elif fc.derived:
        notes.append(f"FY{fy} forecast is derived by time-weighting the model years ({fc.label}), because the "
                     "model's years don't line up with fiscal years.")
    if fc is not None and fc.source == "model":
        notes.append("The model carries no finance costs, so its profit before tax equals EBIT.")

    def view(s: Shares) -> dict[str, Any]:
        return {"basis": s.basis, "basis_label": BASIS_LABELS[s.basis], "factor": s.revenue,
                "rows": line_table(w, fc, s, ltm, prior_fy, prior_w, bands),
                "ratios": ratio_rows(w, fc, s, ltm)}

    shares_by_b: dict[int, float] = {}
    if used.basis != "time":
        for b in range(1, 12):
            # Same rules as the table: no line from a prior year it can't use.
            s, _ = seasonal_shares(Period("", fy, 0, b, {}), prior_fy, window(periods, fy - 1, 0, b), f_rev)
            if s is not None:
                shares_by_b[b] = s.revenue
    if used.basis == "manual" and w.a == 0:
        shares_by_b[w.b] = used.revenue

    def run_rate(key: str) -> dict[str, Any] | None:
        a = w.lines.get(key)
        if a is None:
            return None
        f = fc.lines.get(key) if fc else None
        left = 12 - w.b if w.a == 0 else None
        off = one_off_lines(w.one_offs).get(key, 0.0)
        ann = next(r["annualised"] for r in main["rows"] if r["key"] == key)
        return {"achieved_per_month": None if _as_reported(w, a) else (a - off) / w.months,
                "required_per_month": (f - a) / left if f is not None and f >= 0 and left else None,
                "months_left": left, "annualised": ann,
                "annualised_pct_of_forecast": ann / f if f and f > 0 and ann is not None else None}

    main = view(used)
    negative = [r["label"] for r in main["rows"] if r["forecast_not_prorated"] or r["actual_not_prorated"]]
    if negative:
        notes.append(f"Negative figures are shown as reported and not pro-rated: {', '.join(negative)}.")
    streams = stream_rows(w, fc, used, prior_fy, prior_w, bands, configured_streams or [])
    if w.segments and w.lines.get("revenue"):
        gap = w.lines["revenue"] - sum(w.segments.values())
        if abs(gap) > 0.005 * abs(w.lines["revenue"]):
            notes.append(f"Revenue by stream differs from total revenue by {gap:,.0f}.")
    return {
        "fiscal_year": fy, "available_years": years, "period_label": w.label,
        "is_annual": w.months == 12, "months_covered": w.months, "end_month": w.b,
        **main, "alternatives": [view(s) for s in others],
        "forecast_source": fc.source if fc else None, "forecast_derived": bool(fc and fc.derived),
        "forecast_label": fc.label if fc else None, "forecast_weights": fc.weights if fc else [],
        "streams": streams, "one_offs": w.one_offs,
        "run_rate": {"revenue": run_rate("revenue"), "ebitda": run_rate("ebitda")},
        "trend": trend(periods, fy, {fy: fc, fy - 1: forecast_for(fy - 1)}, shares_by_b),
        "balance": w.balance, "bands": bands, "notes": notes,
        "has_ltm": bool(ltm), "ltm": ltm,
    }


# ─── Roll-forward ────────────────────────────────────────────────────────────

def roll_forward_deltas(periods: list[Period], fy: int, fye: int, valuation_boundary: int, fc: Forecast,
                        settings: dict, n_years: int) -> tuple[list[dict[str, float]], list[str]]:
    """What replacing forecast with actuals adds to each model year:
    blended = A + F × (1 − p), so the change is A − F × p.

    Only months after the valuation date are in the DCF. Where the actual
    straddles it, the part before is taken from the actual that ends there if
    one exists, else by months."""
    notes: list[str] = []
    prior_fy = window(periods, fy - 1, 0, 12)
    f_rev = fc.lines.get("revenue")

    def delta(b: int, w: Period) -> dict[str, float]:
        prior_w = prior_fy if b == 12 else window(periods, fy - 1, 0, b)
        s, _, why = choose_shares(w, prior_fy, prior_w, f_rev, settings)
        for n in why:
            if n not in notes:
                notes.append(n)
        fp = prorated(fc.lines, s)
        out = {"ebitda": w.lines["ebitda"] - fp["ebitda"]}
        out["da"] = w.lines["da"] - fp["da"] if "da" in w.lines else 0.0
        out["capex"] = w.capex - fc.capex * s.revenue if w.capex is not None and fc.capex is not None else 0.0
        return out

    w = latest_window(periods, fy)
    if w is None or w.a != 0:
        raise InterimError("Roll-forward needs a year-to-date actual (the quarters before it are missing)")
    if "ebitda" not in w.lines:
        raise InterimError(f"{w.label} needs EBITDA, or enough lines to derive it, before it can be rolled forward")
    if "da" not in w.lines:
        notes.append(f"{w.label} has no depreciation & amortisation; the forecast figure is kept.")
    if w.capex is None:
        notes.append(f"{w.label} has no capital expenditure; the forecast figure is kept.")
    notes.append("Working capital keeps its forecast movement; the balance sheet is information only.")
    fs = fy_start(fy, fye)
    cut = max(0, min(valuation_boundary - fs, w.b))  # months of the actual before the valuation date
    total = delta(w.b, w)
    after, span = dict(total), w.b
    if cut:
        head = window(periods, fy, 0, cut) if cut < w.b else w
        if head is not None and "ebitda" in head.lines:
            before = delta(cut, head)
            after = {k: total[k] - before[k] for k in total}
        else:
            after = {k: v * (w.b - cut) / w.b for k, v in total.items()}
            notes.append(f"No actual ends at the valuation date, so the {w.b}-month variance is split by months.")
        span = w.b - cut
    out = []
    for y in range(1, n_years + 1):
        s, e = y_window(y, valuation_boundary)
        n = min(e, fs + w.b) - max(s, fs + cut)
        if n > 0:
            out.append({"y": y, "months": n, **{k: v * n / span for k, v in after.items()}})
    if not out:
        notes.append(f"{w.label} ends on or before the valuation date, so no discounted cash flow is affected.")
    return out, notes


# ─── Suggestions ─────────────────────────────────────────────────────────────

_ONE_OFF_NAME = re.compile(
    r"\bipo\b|listing|transaction|one.?off|exceptional|non.?recurring|fair.?value|impairment|disposal|"
    r"restructur|write.?off|subsid|grant|settlement|other_(income|gain|expense)|other income|other gain", re.I)


def suggest_one_offs(figures: list[dict[str, Any]], revenue: float | None) -> list[dict[str, Any]]:
    """Candidates for the analyst to confirm: large other income or expense,
    listing or transaction costs, fair-value items, anything flagged."""
    out = []
    for f in figures:
        v, key, label = f.get("value"), str(f.get("line_item")), str(f.get("label") or f.get("line_item"))
        if v is None or key in ("revenue", "cogs", "gross_profit", "opex_total", "ebitda", "ebit",
                                "profit_before_tax", "tax_expense", "net_income", "da"):
            continue
        named = bool(_ONE_OFF_NAME.search(key) or _ONE_OFF_NAME.search(label))
        large = bool(revenue) and abs(v) >= 0.02 * abs(revenue)
        if (named and large) or (f.get("review_note") and large and f.get("statement") == "income_statement"):
            out.append({"line": key, "amount": abs(v) if key.startswith("opex_") or key == "interest_expense" else v,
                        "note": f"{label.strip()} looks non-recurring"})
    return out
