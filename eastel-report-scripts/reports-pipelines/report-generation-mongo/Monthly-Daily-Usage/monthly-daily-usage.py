"""Daily 4G/5G data usage by RAT type for a month, from the loaded usage collection.

Equivalent of this PostgreSQL query, run against the Mongo collection that holds
the pre-October usage backup:

    SELECT
        usage_start_time::date                                                              AS "Date",
        ROUND(SUM(CASE WHEN rat_type = '4G' THEN act_usage_unit ELSE 0 END) / 1048576.0, 2) AS "4G Usage (MBYTE)",
        ROUND(SUM(CASE WHEN rat_type = '5G' THEN act_usage_unit ELSE 0 END) / 1048576.0, 2) AS "5G Usage (MBYTE)",
        ROUND(SUM(act_usage_unit) / 1048576.0, 2)                                           AS "Total Usage"
    FROM public.iot_portal_tb_usage_log
    WHERE usage_start_time >= TIMESTAMP '2026-09-01 00:00:00'
      AND usage_start_time <  TIMESTAMP '2026-10-01 00:00:00'
      AND rat_type IN ('4G', '5G')
      AND roaming_destination_id = 87
    GROUP BY 1
    ORDER BY 1;

The month is aggregated one day at a time. Each day is a single index range scan
on ix_rat_type_roaming_destination_usage_start_time, so the total work matches one
month-long aggregation, but the CSV is written incrementally and progress is
printed as it goes.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import yaml
from bson.decimal128 import Decimal128
from pymongo import MongoClient


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "config.yml"
# Used when there is no local config.yml: the S3 dump loader already holds the
# URI, database and collection for this data.
FALLBACK_CONFIG_PATH = (
    SCRIPT_DIR.parents[2]
    / "import-to-mongo"
    / "postgres-to-mongo"
    / "s3-usage-backup-to-mongo"
    / "config.yml"
)
DEFAULT_DATABASE = "eastel-data"
DEFAULT_COLLECTION = "usage_logs_pre_20261001"
HOME_ROAMING_DESTINATION_ID = 87
BYTES_PER_MB = Decimal(1048576)
HEADERS = ["Date", "4G Usage (MBYTE)", "5G Usage (MBYTE)", "Total Usage"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to YAML config file.")
    parser.add_argument("--month", default="2026-09", help="Month to report, YYYY-MM (default 2026-09).")
    parser.add_argument("--start", default="", help="Override the first day, YYYY-MM-DD (UTC).")
    parser.add_argument("--end", default="", help="Override the exclusive last day, YYYY-MM-DD (UTC).")
    parser.add_argument("--output", default="", help="CSV path. Default: monthly-daily-usage-<YYYY-MM>.csv")
    parser.add_argument("--database", default="", help="Override mongo.database.")
    parser.add_argument("--collection", default="", help="Override mongo.collection.")
    parser.add_argument("--limit-days", type=int, default=0, help="Only process the first N days (testing).")
    return parser.parse_args()


def load_config(path: str) -> dict[str, Any]:
    candidate = Path(path).expanduser()
    if not candidate.exists():
        if candidate == DEFAULT_CONFIG_PATH and FALLBACK_CONFIG_PATH.exists():
            print(f"using {FALLBACK_CONFIG_PATH} (no config.yml next to this script)", flush=True)
            candidate = FALLBACK_CONFIG_PATH
        else:
            raise FileNotFoundError(
                f"Config file not found: {candidate}. Copy config-sample.yml to config.yml, "
                "or set MONGO_URI / MONGO_DB / MONGO_COLLECTION."
            )
    with candidate.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a YAML object: {candidate}")
    return data


def pick(cli_value: Any, config_value: Any, env_name: str, default: Any) -> Any:
    env_value = os.getenv(env_name)
    if env_value not in (None, ""):
        return env_value
    if cli_value not in (None, ""):
        return cli_value
    if config_value not in (None, ""):
        return config_value
    return default


def month_bounds(month: str) -> tuple[datetime, datetime]:
    try:
        first = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"--month must be YYYY-MM, got {month!r}") from exc
    year, month_number = first.year + (first.month // 12), (first.month % 12) + 1
    return first, datetime(year, month_number, 1, tzinfo=timezone.utc)


def daily_pipeline(day_start: datetime, day_end: datetime) -> list[dict[str, Any]]:
    return [
        {
            "$match": {
                "usage_start_time": {"$gte": day_start, "$lt": day_end},
                "rat_type": {"$in": ["4G", "5G"]},
                "roaming_destination_id": HOME_ROAMING_DESTINATION_ID,
            }
        },
        {
            "$group": {
                "_id": None,
                # $sum keeps Decimal128 exactness; rounding happens in Python so
                # half-up matches PostgreSQL's ROUND.
                "usage_4g": {
                    "$sum": {
                        "$cond": [
                            {"$eq": ["$rat_type", "4G"]},
                            "$act_usage_unit",
                            Decimal128("0"),
                        ]
                    }
                },
                "usage_5g": {
                    "$sum": {
                        "$cond": [
                            {"$eq": ["$rat_type", "5G"]},
                            "$act_usage_unit",
                            Decimal128("0"),
                        ]
                    }
                },
                "total": {"$sum": "$act_usage_unit"},
            }
        },
    ]


def to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal128):
        return value.to_decimal()
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal(0)
    return Decimal(str(value))


def to_mb(value: Any) -> str:
    megabytes = to_decimal(value) / BYTES_PER_MB
    return str(megabytes.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def main() -> int:
    args = parse_args()
    config = load_config(args.config)
    mongo = config.get("mongo") or {}
    report = config.get("report") or {}

    uri = pick("", mongo.get("uri"), "MONGO_URI", "")
    if not uri:
        raise ValueError("mongo.uri is required (or set MONGO_URI).")
    database = pick(args.database, mongo.get("database"), "MONGO_DB", DEFAULT_DATABASE)
    collection_name = pick(args.collection, mongo.get("collection"), "MONGO_COLLECTION", DEFAULT_COLLECTION)

    month = str(pick(args.month, report.get("month"), "REPORT_MONTH", "2026-09"))
    start, end = month_bounds(month)
    if args.start:
        start = datetime.strptime(args.start, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    if args.end:
        end = datetime.strptime(args.end, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    output = Path(
        pick(args.output, report.get("output_csv"), "REPORT_OUTPUT", f"monthly-daily-usage-{month}.csv")
    ).expanduser()

    days = []
    cursor = start
    while cursor < end:
        days.append(cursor)
        cursor += timedelta(days=1)
    if args.limit_days:
        days = days[: args.limit_days]

    print(f"collection : {database}.{collection_name}", flush=True)
    print(f"period     : {start:%Y-%m-%d} .. {end:%Y-%m-%d} (exclusive), {len(days)} day(s), UTC", flush=True)
    print(f"filters    : rat_type in (4G, 5G), roaming_destination_id = {HOME_ROAMING_DESTINATION_ID}", flush=True)
    print(f"output     : {output}", flush=True)
    print("", flush=True)

    client = MongoClient(uri, serverSelectionTimeoutMS=15000, socketTimeoutMS=None)
    try:
        collection = client[database][collection_name]
        output.parent.mkdir(parents=True, exist_ok=True)
        started = time.perf_counter()
        written = 0

        with output.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(HEADERS)
            handle.flush()

            for index, day in enumerate(days, start=1):
                day_end = day + timedelta(days=1)
                day_started = time.perf_counter()
                grouped = list(collection.aggregate(daily_pipeline(day, day_end), allowDiskUse=True))
                totals = grouped[0] if grouped else {}

                row = [
                    day.strftime("%Y-%m-%d"),
                    to_mb(totals.get("usage_4g")),
                    to_mb(totals.get("usage_5g")),
                    to_mb(totals.get("total")),
                ]
                writer.writerow(row)
                handle.flush()
                written += 1

                elapsed = time.perf_counter() - started
                remaining = (elapsed / index) * (len(days) - index)
                print(
                    f"[{index:>2}/{len(days)}] {row[0]}  4G {row[1]:>14}  5G {row[2]:>14}  "
                    f"total {row[3]:>14}  ({time.perf_counter() - day_started:.1f}s, "
                    f"eta {remaining / 60:.0f} min)",
                    flush=True,
                )

        print("", flush=True)
        print(f"wrote {written} row(s) to {output} in {(time.perf_counter() - started) / 60:.1f} min", flush=True)
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(2)