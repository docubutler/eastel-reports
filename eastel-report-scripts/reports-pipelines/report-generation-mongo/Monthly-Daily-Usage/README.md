# Monthly Daily Usage (Mongo)

Per-day 4G/5G data volume for one month, from the pre-October usage collection
(`eastel-data.usage_logs_pre_20261001`), written to CSV.

It is the Mongo equivalent of the PostgreSQL query used for the October figures:

```sql
SELECT
    usage_start_time::date                                                              AS "Date",
    ROUND(SUM(CASE WHEN rat_type = '4G' THEN act_usage_unit ELSE 0 END) / 1048576.0, 2) AS "4G Usage (MBYTE)",
    ROUND(SUM(CASE WHEN rat_type = '5G' THEN act_usage_unit ELSE 0 END) / 1048576.0, 2) AS "5G Usage (MBYTE)",
    ROUND(SUM(act_usage_unit) / 1048576.0, 2)                                           AS "Total Usage"
FROM public.iot_portal_tb_usage_log
WHERE usage_start_time >= TIMESTAMP '2026-10-01 00:00:00'
  AND usage_start_time <  TIMESTAMP '2026-11-01 00:00:00'
  AND rat_type IN ('4G', '5G')
  AND roaming_destination_id = 87
GROUP BY 1
ORDER BY 1;
```

## Run

```powershell
py monthly-daily-usage.py                       # September 2026
py monthly-daily-usage.py --month 2026-10
py monthly-daily-usage.py --output my.csv
py monthly-daily-usage.py --limit-days 2        # quick smoke test
```

Output defaults to `monthly-daily-usage-<YYYY-MM>.csv` in this folder.

Without a local `config.yml` the script falls back to the S3 dump loader's config,
which already holds the URI, database and collection. `MONGO_URI`, `MONGO_DB`,
`MONGO_COLLECTION`, `REPORT_MONTH` and `REPORT_OUTPUT` override everything.

## Behaviour worth knowing

- **The month is aggregated one day at a time.** Each day is one index range scan
  on `ix_rat_type_roaming_destination_usage_start_time`, so the total work matches
  a single month-long aggregation, but each row is flushed to the CSV as it is
  produced and progress with an ETA is printed.
- **Cost is ~45 s per day** on the current cluster (~24 min for a 30-day month),
  because every matching document must be fetched for `act_usage_unit`.
- **Bounds must be real `datetime` objects.** MongoDB does not coerce ISO strings
  into BSON dates: a filter with `"2026-09-01T00:00:00Z"` matches nothing. Verified
  on this collection (string bounds → 0 rows, datetime bounds → 1,114,381 rows for
  1 September).
- **Rounding is done in Python** with `ROUND_HALF_UP` on `Decimal`, so results
  match PostgreSQL's `ROUND`. Mongo's `$round` uses half-to-even and would differ
  in the last digit.
- Day boundaries are UTC, which equals `usage_start_time::date` because the source
  column is `timestamp without time zone`.
- `roaming_destination_id = 87` is domestic (home network); any other value is
  roaming.

## September vs October 2026

| | September (Mongo, 30 days) | October (Postgres, 31 days) |
|---|---|---|
| Total | 6.27 G-MB (4G 4.65 + 5G 1.61) | 7.43 G-MB (4G 5.52 + 5G 1.90) |
| Mean per day | 208,943,328 MB | 239,578,762 MB |
| Median per day | 209,185,589 MB | 235,985,424 MB |
| Std dev (cv) | 27,615,520 (13.2 %) | 24,702,308 (10.3 %) |
| Min / max | 132.5M / 301.0M | 209.5M / 342.3M |
| 5G share | 25.7 % | 25.6 % |
| Growth | — | 4G +18.7 %, 5G +18.0 % |

September is **12.8 % lower per day** (15.6 % lower in total), and both RAT types
grew by nearly the same amount (18.7 % / 18.0 %) with an unchanged 5G share. That
is the signature of subscriber growth rather than a change in how usage is
recorded. `4G + 5G = Total` holds to within 0.01 MB on every row of both months
(rounding of the three columns independently).

## Anomalies found while checking the two months

Both are properties of the source data, not of the load.

**30 September 2026 is short (132.5M MB, −37 % against the month's mean).** The
archive ends at `usage_start_time = 2026-09-30 23:53:40.115` — the table was cut
over at ~23:54. The hourly profile shows the evening collapsing progressively
(`19h 5.9M → 20h 5.0M → 21h 4.1M → 22h 2.5M → 23h 0.5M`) while the document count
stays normal (~60k/hour). Rows exist but their usage was never updated again, i.e.
sessions still open at the cutover kept their last reported values. So September
is under-reported by the tail of the 30th, and any usage those sessions generated
after the cutover lives in the October table.

**16–17 September shows an ingestion gap and catch-up.** On 16 September hour 23
there are only 9,358 documents / 1.16M MB where a normal hour has ~50k documents /
7–9M MB; on 17 September hour 00 there are 77,457 documents / **79.4M MB**, roughly
1.5× a normal full hour. The pipeline stopped on the evening of the 16th and the
backlog was flushed at midnight. The two days together (463.2M) are ~11 % above two
mean days (417.9M), which is consistent with sessions that were open across the gap
being written once with their final, larger usage.

**1 October is high (342.3M MB, +43 % against the October mean).** Not investigated
from the source; it is the mirror of the 30 September boundary and may include
usage for sessions that were open at the rollover.
