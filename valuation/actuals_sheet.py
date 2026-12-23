"""The "Actual vs Forecast" sheet, and the roll-forward column on Projections.

Takes the comparison produced by app/services/financials/interim.track and
writes it with live formulas, so an analyst can change an actual, the basis or
the months and see the variance move. Nothing else in the workbook is touched
unless a roll-forward is applied.
"""
from __future__ import annotations

import json
from typing import Any

from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName

from build_skeleton import (  # type: ignore
    BORDER, HEADER_FILL, HEADER_FONT, NORMAL_FONT, SECTION_FILL, SECTION_FONT, SMALL_FONT,
    P_CAPEX, P_DEP, P_DNWC, P_EBIT, P_EBITDA, P_F_CAPEX, P_F_DEP, P_F_DWC, P_F_EBIT, P_F_TAX, P_FCFF, P_GP, P_NI,
    P_OPEX, P_REV, P_TAX, PROJECTION_YEARS, col_for_year, write_header_band,
)

SHEET = "Actual vs Forecast"
META_LABEL = "actuals_json"
FIRST_ROW = 14
LINES = ("revenue", "cogs", "gross_profit", "opex", "ebitda", "da", "ebit", "profit_before_tax", "tax", "net_income")
_CHAIN = {"gross_profit": ("revenue", "cogs"), "ebitda": ("gross_profit", "opex"), "ebit": ("ebitda", "da"),
          "profit_before_tax": ("ebit", None), "net_income": ("profit_before_tax", "tax")}
HEADERS = ("Line item", "FY forecast", "Pro-rata factor", "Pro-rated forecast", "Actual", "Variance", "Variance %",
           "Annualised actual", "Prior FY", "Prior-year interim", "LTM", "Of which one-off", "Status")
NOT_PRORATED = "Not pro-rated"
_INPUT = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
# Projections cells behind each forecast line; the label guards against an
# older workbook whose rows sit elsewhere.
_PROJ = {"revenue": ((P_REV, 1),), "cogs": ((P_REV, 1), (P_GP, -1)), "gross_profit": ((P_GP, 1),),
         "opex": ((P_OPEX, -1),), "ebitda": ((P_EBITDA, 1),), "da": ((P_DEP, -1),), "ebit": ((P_EBIT, 1),),
         "profit_before_tax": ((P_EBIT, 1),), "tax": ((P_TAX, -1),), "net_income": ((P_NI, 1),)}
_GUARD = {P_REV: "Total Revenue", P_GP: "Gross profit", P_EBITDA: "EBITDA", P_FCFF: "Free Cash Flow to Firm (FCFF)"}


def layout_matches(wb) -> bool:
    if "Projections" not in wb.sheetnames:
        return False
    ws = wb["Projections"]
    return all(str(ws.cell(row=r, column=1).value or "").strip() == label for r, label in _GUARD.items())


def _name(wb, name: str, ref: str) -> None:
    if name in wb.defined_names:
        del wb.defined_names[name]
    wb.defined_names[name] = DefinedName(name=name, attr_text=f"'{SHEET}'!{ref}")


def add_sheet(wb, data: dict[str, Any], mode: str = "tracking_only") -> None:
    if SHEET in wb.sheetnames:
        del wb[SHEET]
    pos = wb.sheetnames.index("Projections") + 1 if "Projections" in wb.sheetnames else len(wb.sheetnames)
    ws = wb.create_sheet(SHEET, pos)
    last_col = len(HEADERS)
    write_header_band(ws, 1, f"Actual vs Forecast — {data['period_label']} against FY{data['fiscal_year']}", span=last_col)
    ws.cell(row=2, column=1, value=(
        "Latest actuals compared like-for-like with the forecast of the fiscal year they fall in. "
        "Tracking only: nothing in the valuation reads this sheet unless the run is a roll-forward."
    )).font = SMALL_FONT
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)

    params = [
        ("Mode", mode, "actuals_mode"),
        ("Actual period", data["period_label"], None),
        ("Months covered", data["months_covered"], "actuals_months"),
        ("Pro-rata basis", data["basis"], "actuals_prorata_basis"),
        ("Pro-rata factor (revenue)", None, "actuals_prorata_factor"),
        ("Baseline valuation version", data.get("baseline_label") or "", None),
        ("Forecast", ("Derived: " if data.get("forecast_derived") else "") + str(data.get("forecast_label") or "n/a"), None),
        ("Currency / unit", " ".join(x for x in (data.get("currency"), data.get("unit")) if x), None),
    ]
    for i, (label, value, name) in enumerate(params):
        r = 4 + i
        ws.cell(row=r, column=1, value=label).font = NORMAL_FONT
        c = ws.cell(row=r, column=2, value=value)
        c.font = Font(bold=True, size=10)
        c.alignment = Alignment(horizontal="right")
        if name:
            _name(wb, name, f"$B${r}")
    factor_cell = ws["B8"]
    factor_cell.number_format = "0.00%"

    header = FIRST_ROW - 1
    for j, h in enumerate(HEADERS, start=1):
        c = ws.cell(row=header, column=j, value=h)
        c.font, c.fill, c.border = HEADER_FONT, HEADER_FILL, BORDER
        c.alignment = Alignment(horizontal="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(j)].width = 30 if j == 1 else 15

    row_of = {k: FIRST_ROW + i for i, k in enumerate(LINES)}
    rows = {r["key"]: r for r in data["rows"]}
    rev = row_of["revenue"]
    seasonal, annual = data["basis"] == "seasonal_prior_year", data["basis"] == "annual"
    if seasonal:
        factor_cell.value = f"=J{rev}/I{rev}"
    elif data["basis"] == "manual":
        factor_cell.value, factor_cell.fill = data["factor"], _INPUT
    else:
        factor_cell.value = "=actuals_months/12"
    from_model = data.get("forecast_source") == "model" and data.get("forecast_weights") and layout_matches(wb)

    def compose(col: str, key: str) -> str:
        prev, minus = _CHAIN[key]
        return f"{col}{row_of[prev]}" + (f"-{col}{row_of[minus]}" if minus else "")

    def composable(key: str, field: str) -> bool:
        flag = {"prorated": "forecast_not_prorated", "annualised": "actual_not_prorated"}[field]
        return all(rows[x].get(field) is not None or rows[x].get(flag) for x in _CHAIN[key] if x)

    # A negative item shows "Not pro-rated", so a subtotal can't read the cell
    # above it; these spell the arithmetic out from the component lines.
    def prorated_expr(key: str) -> str:
        r = row_of[key]
        if key not in _CHAIN:
            return f"B{r}*C{r}"
        if not composable(key, "prorated"):
            return f"B{r}*actuals_prorata_factor"
        return "-".join(prorated_expr(x) for x in _CHAIN[key] if x)

    def annualised_expr(key: str) -> str:
        r = row_of[key]
        if key in _CHAIN and composable(key, "annualised"):
            prev, minus = _CHAIN[key]
            head = annualised_expr(prev) + (f"-({annualised_expr(minus)})" if minus else "")
            return (f"{head}+((E{r}-({compose('E', key)}))-(L{r}-({compose('L', key)})))"
                    f"/actuals_prorata_factor+(L{r}-({compose('L', key)}))")
        return f"(E{r}-L{r})/{'actuals_prorata_factor' if key in _CHAIN else f'C{r}'}+L{r}"

    def unless_negative(cell: str, expr: str) -> str:
        return f'=IF(AND(actuals_months<12,{cell}<0),"{NOT_PRORATED}",{expr})'

    for k in LINES:
        r, d = row_of[k], rows[k]
        sub = k in _CHAIN
        ws.cell(row=r, column=1, value=d["label"] + (" (derived)" if d.get("derived") else ""))
        if d["forecast"] is not None:
            if from_model:
                ws[f"B{r}"] = "=" + "+".join(
                    f"{w!r}*(" + "".join(f"{'+' if s > 0 else '-'}Projections!{col_for_year(y)}{pr}" for pr, s in _PROJ[k]) + ")"
                    for y, w in data["forecast_weights"])
            else:
                ws[f"B{r}"] = d["forecast"]
            if not sub:
                own = seasonal and d.get("factor_source") == "own" and k != "revenue"
                ws[f"C{r}"] = f"=J{r}/I{r}" if own else "=actuals_prorata_factor"
            else:
                ws[f"C{r}"] = f'=IFERROR(D{r}/B{r},"")'
            ws[f"D{r}"] = unless_negative(f"B{r}", prorated_expr(k))
        elif not sub and seasonal:
            ws[f"C{r}"] = f"=J{r}/I{r}" if d.get("factor_source") == "own" else "=actuals_prorata_factor"
        elif not sub:
            ws[f"C{r}"] = "=actuals_prorata_factor"
        for col, field in (("E", "actual"), ("I", "prior_fy"), ("J", "prior_interim"), ("L", "one_off")):
            v = d.get(field)
            if v is not None and not (field == "one_off" and not v):
                ws[f"{col}{r}"] = v
        if d["actual"] is not None:
            ws[f"E{r}"].fill = _INPUT
            if d["forecast"] is not None:
                ws[f"F{r}"] = f'=IF(ISNUMBER(D{r}),E{r}-D{r},"")'
                ws[f"G{r}"] = f'=IFERROR(F{r}/ABS(D{r}),"")'
                good = "<" if d["is_cost"] else ">"
                b = data["bands"]
                ws[f"M{r}"] = (f'=IF(G{r}="","",IF(ABS(G{r})<={b["on_track"]},"On track",IF(F{r}{good}0,"Ahead",'
                               f'IF(ABS(G{r})<={b["watch"]},"Watch","Off track"))))')
            ws[f"H{r}"] = unless_negative(f"E{r}", annualised_expr(k))
            if annual:
                ws[f"K{r}"] = f"=E{r}"
            elif d.get("ltm") is not None:
                ws[f"K{r}"] = f"=I{r}+E{r}-J{r}"
        for j in range(1, last_col + 1):
            c = ws.cell(row=r, column=j)
            c.font = Font(bold=True, size=10) if sub else NORMAL_FONT
            c.border = BORDER
            c.number_format = "0.0%" if j in (3, 7) else "#,##0;(#,##0);-"
    end = FIRST_ROW + len(LINES) - 1
    _name(wb, "actuals_table", f"$A${header}:${get_column_letter(last_col)}${end}")

    r = end + 2
    r = _section(ws, r, "Margins (compared as percentages, not pro-rated)", last_col)
    for label, line in (("Gross margin", "gross_profit"), ("EBITDA margin", "ebitda"), ("Opex % of revenue", "opex")):
        ws.cell(row=r, column=1, value=label).font = NORMAL_FONT
        for col in "BDEK":
            ws[f"{col}{r}"] = f'=IFERROR(IF({col}{row_of[line]}="","",{col}{row_of[line]}/{col}{rev}),"")'
            ws[f"{col}{r}"].number_format = "0.0%"
        ws[f"F{r}"] = f'=IFERROR(E{r}-D{r},"")'
        ws[f"F{r}"].number_format = "0.0%"
        r += 1

    r = _section(ws, r + 1, "Run-rate (revenue per month)", last_col)
    ws.cell(row=r, column=1, value="Achieved to date").font = NORMAL_FONT
    ws[f"B{r}"] = f"=(E{rev}-L{rev})/actuals_months"
    ws.cell(row=r + 1, column=1, value="Needed for the rest of the year").font = NORMAL_FONT
    if rows["revenue"]["forecast"] is not None:
        ws[f"B{r + 1}"] = f'=IFERROR((B{rev}-E{rev})/(12-actuals_months),"")'
    for x in (r, r + 1):
        ws[f"B{x}"].number_format = "#,##0"
    r += 2

    if data.get("streams"):
        r = _section(ws, r + 1, "Revenue by stream", last_col)
        labels = {"unforecast": "Unforecast revenue", "not_launched": "Not launched"}
        for s in data["streams"]:
            ws.cell(row=r, column=1, value=s["name"]).font = NORMAL_FONT
            ws[f"B{r}"], ws[f"C{r}"], ws[f"E{r}"] = s["forecast"], s["factor"], s["actual"]
            if s["forecast"] is not None:
                ws[f"D{r}"] = f"=B{r}*C{r}"
            if s["actual"] is not None:
                if s["annualised"] is not None:
                    ws[f"H{r}"] = f"=E{r}/C{r}"
                if s["forecast"] is not None:
                    ws[f"F{r}"] = f"=E{r}-D{r}"
                    ws[f"G{r}"] = f'=IFERROR(F{r}/ABS(D{r}),"")'
            ws[f"M{r}"] = labels.get(s["status"] or "", "")
            for col in "BDEFH":
                ws[f"{col}{r}"].number_format = "#,##0;(#,##0);-"
            for col in "CG":
                ws[f"{col}{r}"].number_format = "0.0%"
            r += 1

    if data.get("one_offs"):
        r = _section(ws, r + 1, "One-off items (not annualised)", last_col)
        for o in data["one_offs"]:
            ws.cell(row=r, column=1, value=str(o.get("line") or "").replace("_", " ")).font = NORMAL_FONT
            ws[f"E{r}"] = o.get("amount")
            ws[f"E{r}"].number_format = "#,##0;(#,##0);-"
            ws[f"F{r}"] = o.get("note")
            r += 1

    if data.get("explanations"):
        r = _section(ws, r + 1, "Market context for results behind forecast", last_col)
        for x in data["explanations"]:
            source = f"Source: {x['source']}"
            for col, span, text in (("A", 1, x["label"]), ("B", 2, x.get("cause_label") or ""), ("D", 6, x["market_data"]), ("J", 4, source)):
                c = ws[f"{col}{r}"]
                c.value = text
                c.data_type = "s"  # typed text, never a formula
                c.font = NORMAL_FONT
                c.alignment = Alignment(wrap_text=True, vertical="top")
                if span > 1:
                    ws.merge_cells(start_row=r, start_column=c.column, end_row=r, end_column=c.column + span - 1)
            height = max(sum(len(p) // w + 1 for p in t.split("\n")) for t, w in ((x["market_data"], 85), (source, 55)))
            ws.row_dimensions[r].height = min(15 * height, 400)
            r += 1

    if data.get("notes"):
        r = _section(ws, r + 1, "Notes", last_col)
        for n in data["notes"]:
            ws.cell(row=r, column=1, value=n).font = SMALL_FONT
            r += 1
    ws.freeze_panes = f"B{FIRST_ROW}"

    _readme_line(wb)
    if "_meta" in wb.sheetnames:
        wb["_meta"]["B1"] = META_LABEL
        wb["_meta"]["B2"] = json.dumps(data, default=str)


def _section(ws, row: int, title: str, span: int) -> int:
    ws.cell(row=row, column=1, value=title).font = SECTION_FONT
    ws.cell(row=row, column=1).fill = SECTION_FILL
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=span)
    return row + 1


def _readme_line(wb) -> None:
    if "README" not in wb.sheetnames:
        return
    ws = wb["README"]
    text = (f"The '{SHEET}' sheet compares the latest interim or annual actuals with the forecast. It is for tracking: "
            "the valuation reads it only in a roll-forward, where the 'blended' column on Projections feeds the DCF.")
    for r in range(1, ws.max_row + 1):
        if ws.cell(row=r, column=2).value == text:
            return
    c = ws.cell(row=ws.max_row + 2, column=2, value=text)
    c.font = SMALL_FONT


def apply_roll_forward(wb, payload: dict) -> list[str]:
    """Add a blended column beside the forecast on Projections for each year
    the actuals reach, and point that DCF period (and the sensitivity grid's
    explicit cash flows) to it. Terminal value keeps reading the baseline Y5."""
    rf = payload.get("roll_forward")
    if not isinstance(rf, dict) or not rf.get("deltas"):
        return []
    if not layout_matches(wb):
        raise ValueError("The workpaper's Projections layout is not the current one; cannot add the blended column")
    ws = wb["Projections"]
    moved: dict[str, str] = {}
    for i, d in enumerate(rf["deltas"]):
        y = int(d["y"])
        if not 1 <= y <= PROJECTION_YEARS:
            continue
        base = col_for_year(y)
        new = get_column_letter(3 + PROJECTION_YEARS + 2 + i * 2)  # J, L, …
        gap = get_column_letter(3 + PROJECTION_YEARS + 3 + i * 2)  # K, M, … holds the change
        for col, text in ((new, f"Y{y} blended"), (gap, "Actual less forecast")):
            c = ws[f"{col}4"]
            c.value, c.font, c.fill, c.border = text, HEADER_FONT, HEADER_FILL, BORDER
            c.alignment = Alignment(horizontal="center", wrap_text=True)
            ws.column_dimensions[col].width = 18
        ws[f"{new}5"] = f"{d['months']:g} months of {rf.get('label')} actuals"
        ws[f"{new}5"].font = SMALL_FONT
        for row, key, sign in ((P_EBITDA, "ebitda", 1), (P_DEP, "da", -1), (P_CAPEX, "capex", -1)):
            ws[f"{gap}{row}"] = sign * float(d.get(key) or 0)
            ws[f"{gap}{row}"].fill = _INPUT
            ws[f"{new}{row}"] = f"={base}{row}+{gap}{row}"
        ws[f"{new}{P_EBIT}"] = f"={new}{P_EBITDA}+{new}{P_DEP}"
        # Same tax rule as the forecast year, on the blended EBIT.
        ws[f"{new}{P_TAX}"] = str(ws[f"{base}{P_TAX}"].value).replace(f"{base}{P_EBIT}", f"{new}{P_EBIT}")
        ws[f"{new}{P_DNWC}"] = f"={base}{P_DNWC}"
        for row, ref in ((P_F_EBIT, P_EBIT), (P_F_TAX, P_TAX), (P_F_CAPEX, P_CAPEX), (P_F_DWC, P_DNWC)):
            ws[f"{new}{row}"] = f"={new}{ref}"
        ws[f"{new}{P_F_DEP}"] = f"=-{new}{P_DEP}"
        ws[f"{new}{P_FCFF}"] = f"=SUM({new}{P_F_EBIT}:{new}{P_F_DWC})"
        ws[f"{new}{P_FCFF}"].font = Font(bold=True)
        for col in (new, gap):
            for row in (P_EBITDA, P_DEP, P_EBIT, P_TAX, P_CAPEX, P_DNWC, P_F_EBIT, P_F_TAX, P_F_DEP, P_F_CAPEX,
                        P_F_DWC, P_FCFF):
                ws[f"{col}{row}"].number_format = "#,##0"
        moved[base] = new
        for sheet in ("DCF", "DCF (Independent)"):
            wb[sheet][f"{base}11"] = f"=Projections!{new}{P_FCFF}"
    sens = wb["Sensitivity"]
    for row in sens.iter_rows():
        for c in row:
            if isinstance(c.value, str) and c.value.startswith("=IFERROR(Projections!"):
                for base, new in moved.items():
                    # "D40/(1+" is a discounted cash flow; "H40*(1+" is the terminal value.
                    c.value = c.value.replace(f"Projections!{base}{P_FCFF}/", f"Projections!{new}{P_FCFF}/")
    return list(moved.values())
