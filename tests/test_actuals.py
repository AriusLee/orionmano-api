"""Section 9 of the interim / annual actuals brief, through the real API and
database, for December, March and October year ends."""
import json
from datetime import date
from pathlib import Path

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.models.financials import FinancialPeriod
from app.models.valuation_version import ValuationVersion
from app.services.financials import interim as im
from app.services.valuation_model import versions
from conftest import FIG, add_period, code, entry, make_company, model_inputs, row

FYES = [12, 3, 10]


def end_of(fy, fye, months):
    return im.month_last(im.fy_start(fy, fye) + months)


async def company_for(db, fye, **kw):
    return await make_company(db, fye=fye, valuation_date=end_of(2025, fye, 12).isoformat(), **kw)


async def snapshot(db, company_id, skip=()):
    """Every stored field of every period, figure and version."""
    db.expunge_all()
    periods = (await db.execute(select(FinancialPeriod).where(FinancialPeriod.company_id == company_id))).scalars().all()
    vs = (await db.execute(select(ValuationVersion).where(ValuationVersion.company_id == company_id))).scalars().all()

    def cols(o):
        return {c.key: str(getattr(o, c.key)) for c in o.__table__.columns}
    return {
        "periods": {p.label: {**cols(p), "figures": sorted((cols(f) for f in p.figures), key=lambda x: x["line_item"])}
                    for p in periods if p.label not in skip},
        "versions": {str(v.id): json.dumps(cols(v), sort_keys=True) for v in vs},
        "inputs": {str(v.id): json.dumps(v.inputs, sort_keys=True) for v in vs},
    }


async def post(client, c, body, ok=True, **kw):
    r = await client.post(f"/companies/{c.id}/financials/latest", json={**body, **kw})
    if ok:
        assert r.status_code == 200, r.text
    return r


async def avf(client, c, **params):
    r = await client.get(f"/companies/{c.id}/financials/actual-vs-forecast", params=params)
    assert r.status_code == 200, r.text
    return r.json()


H1 = {"revenue": 900, "cogs": 430, "gross_profit": 470, "opex_total": 200, "ebitda": 270, "da": 45, "ebit": 225,
      "profit_before_tax": 225, "tax_expense": 40, "net_income": 185, "capex": 50}


@pytest.mark.parametrize("fye", FYES)
async def test_reference_numbers(db, client, fye):
    c = await company_for(db, fye)
    body = entry(end_of(2026, fye, 6), 900)
    check = (await client.post(f"/companies/{c.id}/financials/latest/check", json=body)).json()
    assert check["errors"] == [] and check["derived"]["label"] == code("H1", 2026, fye) and check["derived"]["fiscal_year"] == 2026
    await post(client, c, body)
    data = await avf(client, c)
    r = data["result"]
    seasonal, time = row(r, "revenue"), row(r, "revenue", "time")
    assert r["basis"] == "seasonal_prior_year" and r["fiscal_year"] == 2026 and not r["forecast_derived"]
    assert r["factor"] == pytest.approx(0.40)
    assert seasonal["ltm"] == pytest.approx(2100)
    assert seasonal["annualised"] == pytest.approx(2250)
    assert time["annualised"] == pytest.approx(1800)
    assert seasonal["forecast"] == pytest.approx(2400)
    assert seasonal["prorated"] == pytest.approx(960)
    assert seasonal["variance_pct"] == pytest.approx(-0.0625) and seasonal["status"] == "watch"
    assert time["prorated"] == pytest.approx(1200)
    assert time["variance_pct"] == pytest.approx(-0.25) and time["status"] == "off_track"
    rate = r["run_rate"]["revenue"]
    assert rate["required_per_month"] == pytest.approx(250) and rate["achieved_per_month"] == pytest.approx(150)
    assert "seasonal" in data["commentary"][0]


@pytest.mark.parametrize("fye", FYES)
async def test_unit_guard(db, client, fye):
    c = await company_for(db, fye)
    before = await snapshot(db, c.id)
    body = entry(end_of(2026, fye, 6), 900_000)
    check = (await client.post(f"/companies/{c.id}/financials/latest/check", json=body)).json()
    assert any("Check the unit" in w for w in check["warnings"])
    assert (await post(client, c, body, ok=False)).status_code == 400
    assert await snapshot(db, c.id) == before
    # The same figure stated in whole units converts and raises no ±50% warning.
    check = (await client.post(f"/companies/{c.id}/financials/latest/check", json={**body, "unit": "units"})).json()
    assert not any("Check the unit" in w for w in check["warnings"])
    assert next(x for x in check["converted"] if x["line_item"] == "revenue")["value"] == pytest.approx(900)


@pytest.mark.parametrize("fye", FYES)
async def test_history_and_valuation_unchanged(db, client, fye):
    c = await company_for(db, fye)
    await post(client, c, entry(end_of(2026, fye, 6), 900, figures=H1))
    before = await snapshot(db, c.id)
    v0 = await versions.active_version(db, c.id)
    values = (v0.id, v0.ev, v0.equity_value, v0.summary["per_share"])
    await post(client, c, entry(end_of(2026, fye, 9), 1500, months=9), confirm_warnings=True)
    assert await snapshot(db, c.id, skip=(code("9M", 2026, fye),)) == before
    v1 = await versions.active_version(db, c.id)
    assert (v1.id, v1.ev, v1.equity_value, v1.summary["per_share"]) == values
    data = await avf(client, c)
    assert data["settings"]["mode"] == "tracking_only"
    assert data["baseline"]["id"] == str(v0.id) and data["baseline"]["frozen"]


@pytest.mark.parametrize("fye", FYES)
async def test_roll_forward_contained(db, client, fye, monkeypatch):
    from app.services.agent.skills import produce_valuation_inputs as producer

    def never(*a, **k):
        raise AssertionError("the producer must not run")
    monkeypatch.setattr(producer.ProduceValuationInputsSkill, "execute", never)
    from compute import compute_summary
    c = await company_for(db, fye)
    base = await versions.active_version(db, c.id)
    b = compute_summary(base.inputs)
    await post(client, c, entry(end_of(2026, fye, 6), 900, figures=H1))
    url = f"/companies/{c.id}/valuation/roll-forward"
    p = (await client.get(f"{url}/preview")).json()
    assert len(await versions.list_versions(db, c.id)) == 1  # a preview writes nothing
    assert [y["y"] for y in p["years"]] == [1]
    # A × (1 − tax) etc: blended = actual + forecast × (1 − p), by hand.
    y1 = b["projections"]
    tax = -y1["tax"][0] / y1["ebit"][0]
    f_ebitda_p = 2400 * .4 - 1200 * .4 - 480 * .5
    d_ebitda, d_da, d_capex = 270 - f_ebitda_p, 45 - 96 * .5, 50 - 120 * .4
    d_fcff = (d_ebitda - d_da) * (1 - tax) + d_da - d_capex
    assert p["years"][0]["delta_fcff"] == pytest.approx(d_fcff)
    wacc = b["wacc"]["per_management"]["wacc"]
    assert p["delta_ev"] == pytest.approx(d_fcff / (1 + wacc))

    assert (await client.post(url, json={"confirm": False})).status_code == 400
    r = await client.post(url, json={"confirm": True, "reason": "H1 accounts received"})
    assert r.status_code == 200, r.text
    db.expunge_all()
    new = await versions.active_version(db, c.id)
    assert new.trigger == "roll_forward" and new.version_no == 2 and code("H1", 2026, fye) in new.note
    s = new.summary
    assert s["projections"] == json.loads(json.dumps(b["projections"]))
    a_dcf, b_dcf = s["dcf"]["per_management"], b["dcf"]["per_management"]
    assert a_dcf["terminal_value"] == pytest.approx(b_dcf["terminal_value"], abs=1e-9)
    assert s["roll_forward"]["fcff"][1:] == b["projections"]["fcff"][1:]
    assert new.ev == pytest.approx(p["ev_after"], rel=1e-9)  # LibreOffice = engine = preview
    strip = lambda d: {k: v for k, v in d.items() if k != "roll_forward"}
    assert strip(new.inputs) == strip((await versions.get_version(db, c.id, base.id)).inputs)
    # The workbook's own formulas give the same answer.
    wb = load_workbook(xlsx(new.xlsx_filename))
    assert "Projections!J" in wb["DCF"]["D11"].value and wb["DCF"]["I18"].value.startswith("=Projections!H")
    back = await client.post(f"/companies/{c.id}/valuation/versions/{base.id}/restore")
    assert back.status_code == 200, back.text
    db.expunge_all()
    cur = await versions.active_version(db, c.id)
    assert cur.ev == pytest.approx(base.ev) and not cur.inputs.get("roll_forward")


def xlsx(name):
    from app.config import settings
    return Path(settings.UPLOAD_DIR).resolve() / "valuations" / name


async def test_roll_forward_guardrail(db, client):
    c = await company_for(db, 12)
    await post(client, c, entry("2026-06-30", 300, figures={**H1, "revenue": 300, "cogs": 500, "gross_profit": -200, "ebitda": -400,
               "ebit": -445, "profit_before_tax": -445, "tax_expense": 0, "net_income": -445}), confirm_warnings=True)
    url = f"/companies/{c.id}/valuation/roll-forward"
    assert (await client.get(f"{url}/preview")).json()["exceeds_limit"]
    for body in ({"confirm": True}, {"confirm": True, "reason": "  "}, {"reason": "Weak half"}):
        assert (await client.post(url, json=body)).status_code == 400
    assert len(await versions.list_versions(db, c.id)) == 1
    r = await client.post(url, json={"confirm": True, "reason": "Weak half"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("fye", FYES)
async def test_annual_supersedes_interim(db, client, fye):
    c = await company_for(db, fye)
    await post(client, c, entry(end_of(2026, fye, 6), 900))
    await post(client, c, entry(end_of(2026, fye, 9), 1500, months=9), confirm_warnings=True)
    await post(client, c, entry(end_of(2026, fye, 12), 2300, period_type="annual", months=12, basis="audited"), confirm_warnings=True)
    r = (await avf(client, c))["result"]
    assert r["is_annual"] and r["factor"] == 1.0 and row(r, "revenue")["prorated"] == pytest.approx(2400)
    points = {p["months"]: p["revenue"] for p in r["trend"][-1]["points"]}
    assert points[6] == 900 and points[9] == 1500 and points[12] == 2300


@pytest.mark.parametrize("fye", FYES)
async def test_discrete_quarter_builds_ytd(db, client, fye):
    c = await company_for(db, fye)
    await post(client, c, entry(end_of(2026, fye, 6), 900))
    start = im.month_first(im.fy_start(2026, fye) + 6)
    await post(client, c, entry(end_of(2026, fye, 9), 600, months=3, period_start=str(start)), confirm_warnings=True)
    r = (await avf(client, c))["result"]
    assert r["months_covered"] == 9 and row(r, "revenue")["actual"] == pytest.approx(1500)
    assert r["period_label"] == f"{code('H1', 2026, fye)} + {code('Q3', 2026, fye)}"


@pytest.mark.parametrize("fye", FYES)
async def test_unforecast_stream(db, client, fye):
    c = await company_for(db, fye, streams=True)
    await post(client, c, entry(end_of(2026, fye, 6), 900, segments=[{"name": "core", "revenue": 850}, {"name": "New App", "revenue": 50}]))
    streams = {s["name"]: s for s in (await avf(client, c))["result"]["streams"]}
    assert streams["New App"]["status"] == "unforecast" and streams["New App"]["actual"] == 50
    assert streams["Core"]["actual"] == 850


@pytest.mark.parametrize("fye", FYES)
async def test_mid_year_valuation_date(db, client, fye):
    mid = end_of(2026, fye, 6)
    c = await make_company(db, fye=fye, valuation_date=mid.isoformat())
    await post(client, c, entry(mid, 900, figures=H1))
    data = await avf(client, c)
    r = data["result"]
    assert r["forecast_derived"] and any("derived" in n for n in r["notes"])
    assert row(r, "revenue")["forecast"] == pytest.approx(2000 / 2 + 2400 / 2)
    assert [(x["fiscal_year"], x["months"]) for x in data["mapping"][0]["fiscal_years"]] == [(2026, 6), (2027, 6)]
    refused = await client.get(f"/companies/{c.id}/valuation/roll-forward/preview")
    assert refused.status_code == 400 and "valuation date" in refused.json()["detail"]


@pytest.mark.parametrize("fye", FYES)
async def test_excel_export(db, client, fye):
    from app.services.agent.context import AgentContext
    from app.services.agent.registry import registry
    c = await company_for(db, fye, streams=True)
    base = await versions.active_version(db, c.id)
    out = await registry.get("generate_valuation_workpaper").execute(
        AgentContext(db=db, company_id=c.id, user_id=None), inputs=base.inputs, version_trigger="regenerate_inputs")
    assert out.data["version_id"], out.message
    db.expunge_all()
    v = await versions.active_version(db, c.id)
    await post(client, c, entry(end_of(2026, fye, 6), 900, figures=H1,
               one_off_items=[{"line": "opex_total", "amount": 20, "note": "Listing costs"}],
               segments=[{"name": "Core", "revenue": 850}, {"name": "New App", "revenue": 50}]))
    r = await client.post(f"/companies/{c.id}/financials/actual-vs-forecast/workpaper", json={})
    assert r.status_code == 200, r.text
    assert r.json()["computed"], "LibreOffice is needed for this test"
    path = xlsx(r.json()["xlsx_filename"])
    old, new = load_workbook(xlsx(v.xlsx_filename)), load_workbook(path)
    vals = load_workbook(path, data_only=True)
    assert new.sheetnames[new.sheetnames.index("Projections") + 1] == "Actual vs Forecast"
    for name in old.sheetnames:
        if name in ("README", "_meta"):
            continue
        cells = lambda wb: {x.coordinate: x.value for rw in wb[name].iter_rows() for x in rw if x.value is not None}
        assert cells(old) == cells(new), name
    for ws in vals.worksheets:
        bad = [x.coordinate for rw in ws.iter_rows() for x in rw if isinstance(x.value, str) and x.value.startswith(("#", "Err:"))
               and x.value not in ("#",)]
        assert not bad, (ws.title, bad)
    assert {"actuals_table", "actuals_months", "actuals_prorata_basis", "actuals_prorata_factor", "actuals_mode"} <= set(new.defined_names)
    ws, web = vals["Actual vs Forecast"], (await avf(client, c))["result"]
    fields = {"B": "forecast", "C": "factor", "D": "prorated", "E": "actual", "F": "variance", "G": "variance_pct", "H": "annualised",
              "I": "prior_fy", "J": "prior_interim", "K": "ltm"}
    for i, x in enumerate(web["rows"]):
        for col, f in fields.items():
            if x[f] is not None:
                assert ws[f"{col}{14 + i}"].value == pytest.approx(x[f], abs=1e-6), (x["key"], f)
    labels = {"on_track": "On track", "ahead": "Ahead", "watch": "Watch", "off_track": "Off track"}
    assert [ws[f"M{14 + i}"].value for i in range(10)] == [labels[x["status"]] for x in web["rows"]]


# ─── Beyond section 9 ────────────────────────────────────────────────────────

async def test_actual_never_overwrites_stored_forecast(db, client):
    c = await company_for(db, 12)
    await add_period(db, c.id, "FY2026", {"revenue": 2500}, role="forecast")
    before = await snapshot(db, c.id)
    body = entry("2026-12-31", 2300, period_type="annual", months=12)
    assert (await post(client, c, body, confirm_warnings=True)).json()["label"] == "FY2026A"
    after = await snapshot(db, c.id, skip=("FY2026A",))
    assert after == before


async def test_refusals(db, client):
    c = await company_for(db, 12)
    for change in ({"period_type": None}, {"months_covered": None}, {"period_start": "2025-10-01", "months_covered": 9},
                   {"months_covered": 0}, {"period_type": "annual"}, {"currency": "EUR"}, {"basis": None}):
        r = await post(client, c, {**entry("2026-06-30", 900), **change}, ok=False)
        assert r.status_code == 400, change
    await post(client, c, entry("2026-06-30", 900))
    assert (await post(client, c, entry("2026-06-30", 950), ok=False)).status_code == 400


async def test_flagged_and_loss_making_prior_year_fall_back_to_time(db, client):
    c = await company_for(db, 12, history=False)
    await add_period(db, c.id, "FY2025", FIG["FY2025"], role="actual")
    h = await add_period(db, c.id, "H1_2025", FIG["H1_2025"], role="actual")
    h.figures[0].review_note = "Check this"
    await db.commit()
    await post(client, c, entry("2026-06-30", 900))
    r = (await avf(client, c))["result"]
    assert r["basis"] == "time" and any("needs review" in n for n in r["notes"])


async def test_rebase(db, client):
    c = await company_for(db, 12)
    base = await versions.active_version(db, c.id)
    await post(client, c, entry("2026-06-30", 900, figures=H1))
    url = f"/companies/{c.id}/valuation/rebase"
    p = (await client.get(f"{url}/preview")).json()
    assert next(d for d in p["diff"] if d["key"] == "valuation_date")["to"] == "2026-06-30"
    assert (await client.post(url, json={})).status_code == 400
    r = await client.post(url, json={"confirm": True})
    assert r.status_code == 200, r.text
    db.expunge_all()
    v = await versions.active_version(db, c.id)
    assert v.trigger == "rebase" and v.inputs["projections"]["revenue_y0"] == pytest.approx(2100)
    assert v.ev == pytest.approx(p["ev_after"], rel=1e-9)
    assert v.inputs["projections"]["revenue_growth"] == base.inputs["projections"]["revenue_growth"]


async def test_y0_check(db, client):
    c = await make_company(db, inputs=model_inputs(y0=2150.0, y1=2400.0))
    assert [x["code"] for x in (await avf(client, c))["checks"]] == ["y0_not_ltm"]
    assert (await avf(client, await make_company(db)))["checks"] == []


async def test_regenerate_ev_guard(db, client):
    from compute import compute_summary
    c = await company_for(db, 12)
    old = await versions.active_version(db, c.id)
    big = model_inputs(y1=4000.0)
    new = await versions.record(db, company_id=c.id, trigger="regenerate_inputs", run={"inputs": big, "summary": compute_summary(big)})
    held = await versions.hold_if_ev_jumped(db, c.id, new.id, old.id)
    assert held["change_pct"] > 0.25
    db.expunge_all()
    assert (await versions.active_version(db, c.id)).id == old.id
    assert (await versions.latest_version(db, c.id)).id == old.id
    latest = (await client.get(f"/companies/{c.id}/valuation/latest")).json()
    assert latest["version_no"] == 1 and latest["needs_confirmation"]["version_id"] == str(new.id)
    r = await client.post(f"/companies/{c.id}/valuation/versions/{new.id}/decide", json={"accept": True})
    assert r.status_code == 200, r.text
    db.expunge_all()
    assert (await versions.active_version(db, c.id)).id == new.id


async def test_report_section_is_opt_in(db, client):
    from app.services.financials.actuals import report_section
    c = await company_for(db, 12)
    await post(client, c, entry("2026-06-30", 900, figures=H1))
    v = await versions.active_version(db, c.id)
    assert await report_section(db, c.id, v) is None
    r = await client.patch(f"/companies/{c.id}/financials/tracking-settings", json={"include_in_report": True})
    assert r.status_code == 200, r.text
    db.expunge_all()
    text = await report_section(db, c.id, v)
    assert "-6.2%" in text or "-6.3%" in text
    assert "has not been adjusted" in text


async def test_year_end_is_never_assumed(db, client):
    """Seen in real data: a March year end that nobody had entered. Read as
    December, H1_2024 (to 30 Sep 2024) lands in the wrong fiscal year."""
    from app.models.company import Company
    from app.services.financials.store import fill_period_metadata
    c = await company_for(db, 3, history=False)
    c.fye_annual = None
    await db.commit()
    for label, revenue in (("FY2024", 900), ("FY2025", 2000), ("H1_2024", 960), ("H1_2025", 935)):
        await add_period(db, c.id, label, {"revenue": revenue})
    await fill_period_metadata(db, c.id)
    r = await client.get(f"/companies/{c.id}/financials/actual-vs-forecast")
    assert r.status_code == 400 and "year end" in r.json()["detail"]
    assert (await client.post(f"/companies/{c.id}/financials/latest/check", json=entry("2025-09-30", 935))).json()["errors"]
    assert (await client.patch(f"/companies/{c.id}", json={"fye_annual": "31 March"})).status_code == 200
    db.expunge_all()
    periods = {p.label: p for p in (await db.execute(select(FinancialPeriod).where(FinancialPeriod.company_id == c.id))).scalars()}
    assert periods["H1_2024"].fiscal_year == 2025 and periods["H1_2024"].end_date == date(2024, 9, 30)
    data = await avf(client, c)
    r = data["result"]
    assert r["fiscal_year"] == 2026 and r["period_label"] == "H1_2025"
    assert row(r, "revenue")["ltm"] == pytest.approx(2000 + 935 - 960) and r["factor"] == pytest.approx(0.48)
    assert data["checks"] == []


def test_commentary_number_check():
    from app.services.financials.actuals import only_known_numbers
    facts = {"actual": 900.0, "variance_pct": -0.0625, "fiscal_year": 2026}
    assert only_known_numbers("Revenue of 900 is 6.3% below the FY2026 forecast.", facts)
    assert not only_known_numbers("Revenue should reach 2,250.", facts)


@pytest.mark.parametrize("raw,want", [("10M_2026", "10M_2026"), ("9M_2026", "9M_2026"), ("H1 2026", "H1_2026"), ("FY2026A", "FY2026A"), ("FY2026", "FY2026")])
def test_labels(raw, want):
    from app.services.financials.catalogue import normalize_period
    assert normalize_period(raw)[0] == want


async def test_uploaded_accounts_go_beside_the_forecast(db, client):
    """Extraction must not write actuals into a stored forecast column."""
    from app.models.document import Document
    from app.services.financials.store import sync_document
    c = await make_company(db, fye=12, valuation_date="2024-12-31", history=False)
    await add_period(db, c.id, "FY2025", {"revenue": 2500}, role="forecast", locked=False)
    before = await snapshot(db, c.id)
    d = Document(company_id=c.id, filename="FY2025 accounts.pdf", file_path="x", file_size=1, mime_type="application/pdf",
                 category="audit_report", extraction_status="completed", extracted_data={"financial_data": {
                     "currency": "USD", "unit": "'000", "statement_basis": "audited",
                     "income_statement": {"revenue": {"FY2025": 2100}}, "source_pages": {"income_statement": "7"}}})
    db.add(d)
    await db.commit()
    await sync_document(db, d)
    assert await snapshot(db, c.id, skip=("FY2025A",)) == before
    r = await client.get(f"/companies/{c.id}/financials/latest/prefill", params={"document_id": str(d.id), "label": "FY2025A"})
    p = r.json()
    assert p["basis"] == "audited" and p["currency"] == "USD"
    assert [(f["line_item"], f["value"], f["source_page"]) for f in p["figures"]] == [("revenue", 2100, "7")]
