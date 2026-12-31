# Host income overview and history

`GET /api/host/income` continues to return the original overview and both lists without a `view` parameter. New clients can request `view=summary`, `view=earnings`, or `view=payouts`. The two history views accept `page` and `month=YYYY-MM`; activity also accepts `kind=task|call|gift|refund`. Earning months use the settlement time zone (UTC+8). Calls spanning multiple months appear once, in the month of their last recognized segment.

The summary aggregates all recognized direct personal earnings by kind, including already-issued bills. Refunds and adjustments are separate signed amounts. Guild settlement is kept separate; ledger rows collected entirely by the guild do not imply a personal payable. The original direct and guild ledger and payout policies do not change.

## Optional local display estimates

Operations can supply a recent quote from an approved FX source through the server environment setting `HOST_INCOME_FX_JSON`. Its JSON shape is:

```json
{"as_of":"<ISO-8601 timestamp with offset>","usd_to_local":{"PHP":"<PHP per 1 USD>","IDR":"<IDR per 1 USD>"}}
```

The values above are placeholders, not rates. Populate the variable through the normal environment configuration or deployment process and refresh it periodically; the app does not fetch live FX directly. Unknown/ambiguous application countries, missing or invalid quotes, and quotes older than seven days result in no local estimate. The UI then shows the original USD total and does not guess category conversions. Currency metadata and rounded minor units are for display only: billing, thresholds, fees, and actual payment remain in USD.
