# Host income overview and history

`GET /api/host/income` continues to return the original overview and both lists without a `view` parameter. New clients can request `view=summary`, `view=earnings`, or `view=payouts`. The two history views accept `page` and `month=YYYY-MM`; activity also accepts `kind=task|call|gift|refund`. Earning months use the settlement time zone (UTC+8). Calls spanning multiple months appear once, in the month of their last recognized segment.

The summary aggregates all recognized direct personal earnings by kind, including already-issued bills. Refunds and adjustments are separate signed amounts. Guild settlement is kept separate; ledger rows collected entirely by the guild do not imply a personal payable. When the host has personal guild allocations, `personal_summary` combines those allocations with direct earnings by kind for the cumulative App display. It excludes guild commissions and guild-only collections; the existing `summary`, unbilled balances, and payout lists retain their original meanings. The original direct and guild ledger and payout policies do not change.

## Optional local display estimates

The API automatically fetches USD reference rates from Frankfurter (`GET https://api.frankfurter.dev/v2/rates?base=USD`) at 20:00 UTC daily (04:00 the next day in Beijing). The background worker catches up on startup if no refresh has succeeded in the current cycle, retries failures after one hour, and persists successful rates in `host_income_fx_snapshot`. The table is created by normal API startup, and the task needs outbound HTTPS but no API key. No extra scheduler, restart, or app release is required for subsequent rate updates. Monitor `host_income_fx.refreshed` and `host_income_fx.refresh_failed` in the API logs.

Each quote keeps its source date (represented as UTC midnight). A failed refresh does not extend its validity, and a partial response does not replace missing currencies or roll back newer dates. An ongoing call keeps its initial quote; new calls and income views use the most recent valid stored rate.

`HOST_INCOME_FX_JSON` remains an optional manual fallback for currencies without a valid stored quote. Its JSON shape is:

```json
{"as_of":"<ISO-8601 timestamp with offset>","usd_to_local":{"PHP":"<PHP per 1 USD>","IDR":"<IDR per 1 USD>"}}
```

The values above are placeholders, not rates. No manual variable is needed for automatic updates. Unknown or ambiguous application countries, missing or invalid quotes, and quotes older than seven days fall back to USD if there is no valid manual quote. Currency metadata and rounded minor units are for display only: billing, thresholds, fees, and actual payment remain in USD.
