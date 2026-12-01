"""Build a Mongo usage document from one PostgreSQL ``iot_portal_tb_usage_log`` row.

Shared by the live sync, the backfill tool and the S3 dump loader so every writer
produces the same document shape: the table columns plus the derived block the
reports rely on plus sync_metadata.
"""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from bson.decimal128 import Decimal128


def classify_service(row: dict[str, Any]) -> str:
    rat_type = row.get("rat_type")
    direction = row.get("service_type_sub_cd")
    rating_group = row.get("rating_group")

    if rat_type == "VO" or direction in {"MO", "MT"}:
        return "VOICE"
    if rat_type == "SM" or rating_group == "SM":
        return "SMS"
    if rat_type in {"4G", "5G"}:
        return "DATA"
    return "UNKNOWN"


def classify_roaming_status(roaming_destination_id: Any) -> str | None:
    if roaming_destination_id is None:
        return None
    return "NON_ROAMING" if roaming_destination_id == 87 else "ROAMING"


def classify_number_type(opposite_number: Any) -> str | None:
    if not opposite_number:
        return None
    text = str(opposite_number)
    return "MY" if text.startswith("60") else "NON_MY"


def normalize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return Decimal128(str(value))
    return value


def transform_row(row: dict[str, Any], source_table: str) -> dict[str, Any]:
    doc = {key: normalize_value(value) for key, value in row.items()}

    doc["derived"] = {
        "service_type": classify_service(row),
        "roaming_status": classify_roaming_status(row.get("roaming_destination_id")),
        "opposite_number_type": classify_number_type(row.get("opposite_number")),
        "is_billable": bool((row.get("act_usage_unit") or 0) > 0),
        "rat_family": row.get("rat_type"),
    }
    doc["sync_metadata"] = {
        "source_table": source_table,
        "synced_at": datetime.now(timezone.utc),
    }
    return doc
