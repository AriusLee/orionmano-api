# Latest financials and actual vs forecast

Release note for analysts.

## What you can do now

- **Add latest financials** (Historical figures, or the new Actual vs forecast tab). Mark the period Interim or Annual, enter the end date, then upload management accounts or type the figures. Uploaded figures appear in the form with their page, for you to confirm.
- **Actual vs forecast** shows the results against the forecast for the same fiscal year: variance, annualised, last twelve months, revenue by stream, trend, and the monthly run-rate still needed.
- **Excel** on that tab downloads the workpaper with an added Actual vs Forecast sheet, with live formulas.

## Before you start

Set the company's **financial year end** in Settings. The comparison won't run without it.

Interim codes use the calendar year the period ends in. With a 31 March year end, the six months to 30 September 2025 are H1_2025 and belong to FY2026.

## How interim figures are compared

- **Seasonal** (default): the share of last year's total earned in the same months. Needs last year's full year and the same interim period.
- **Time**: months divided by 12. Used when last year's full year or same interim period is missing, its revenue is under 10% of the forecast, or it has figures marked "needs review". The page says why.
- **Manual**: shares you enter in Settings on the tab.

Loss-making companies use the same seasonal basis. Negative figures (operating loss, negative EBITDA, net loss) are shown as reported and never pro-rated or annualised. If the forecast for a line is a loss, that line has no period forecast, variance or status; the actual is shown beside the full-year forecast.

The other bases are always one click away. On track is within 5%, watch within 15%, off track beyond that. You can change both limits. Better than forecast by more than the first limit shows as Ahead.

When a result is behind forecast (Watch or Off track, for a line or a revenue stream), use **Add comment** under the table to record market data and its source, and whether the cause is external, company-specific or both. The comments go into the Excel, and into the report when "Performance since the valuation date" is on.

Seasonal is used automatically once last year's "needs review" figures are all corrected or confirmed in Historical figures.

Mark one-off items when you add the period; they are not multiplied up when it is annualised.

## What does not change

Adding actuals changes no other period, lock, valuation input or version. If the year already holds a forecast, the actual is saved beside it (FY2026A).

## Changing the valuation, only if you choose to

- **Roll forward with actuals** replaces the forecast cash flow for the months covered. Later years, terminal value and every assumption stay the same. If enterprise value moves by more than 5%, a written reason is required.
- **Re-base valuation to latest actuals** moves the valuation date and base year to the last twelve months. You see every change first.

Both create a new version. Restore the earlier one from Versions to go back.

## Also new

- If any regenerate moves enterprise value by more than 25%, the previous version stays current until you confirm the new one.
- A warning appears when the model's base-year revenue matches neither the last full year nor the last twelve months.
- Periods in different currencies or units can be shown in the valuation's currency and unit. Stored figures stay as reported.
- "Performance since the valuation date" can be added to new reports, from Settings on the tab.
