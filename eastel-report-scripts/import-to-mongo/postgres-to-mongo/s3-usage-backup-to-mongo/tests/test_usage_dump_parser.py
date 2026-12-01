import argparse
import gzip
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest


SCRIPT_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from load_usage_dump_to_mongo import (  # noqa: E402
    ParseContext,
    Settings,
    decompress_prefix,
    iter_rows,
    parse_ddl_columns,
    transform_row,
    unescape_copy_field,
)


TABLE = "public.iot_portal_tb_usage_log_old20260930"
COLUMNS = (
    "usage_log_id, account_id, msisdn, notes, act_usage_unit, cr_time, rat_type, "
    "opposite_number, roaming_destination_id"
)

DUMP = f"""--
-- PostgreSQL database dump
--

SET statement_timeout = 0;
SET client_encoding = 'UTF8';

CREATE TABLE {TABLE} (
    usage_log_id numeric(32,16) NOT NULL,
    account_id numeric(32,16),
    msisdn character varying(32),
    notes text,
    act_usage_unit numeric(32,16),
    cr_time timestamp without time zone,
    rat_type character varying(4),
    opposite_number character varying(32),
    roaming_destination_id numeric(20,0)
);

ALTER TABLE {TABLE} OWNER TO anchor;

COPY {TABLE} ({COLUMNS}) FROM stdin;
31438253\t8\t601169070013\t00:SUCCESS\t20519.0000000000000000\t2026-01-28 11:00:56.022\t4G\t\\N\t79
31438254\t8\t601169070014\ttab\\there\t0E-16\t2026-01-28 11:01:00\tVO\t60123456789\t87
\\.


SELECT pg_catalog.setval('public.iot_portal_tb_usage_log_old20260930_usage_log_id_seq', 1, false);
"""


def make_settings(**overrides):
    config = {
        "s3": {"bucket": "bucket", "key": "dump.sql.gz"},
        "mongo": {"uri": "mongodb://localhost:27017", "database": "eastel-data", "collection": "usage_logs_pre_20261001"},
        "load": {"batch_size": 100, "progress_every_rows": 100000},
    }
    config["load"].update(overrides)
    args = argparse.Namespace(
        mongo_db="", mongo_collection="", cache_dir="", batch_size=0, on_conflict="", allow_live_collection=False
    )
    return Settings(config, args)


def collect(settings, text, skip_rows=0, limit_rows=0):
    ctx = ParseContext()
    rows = list(iter_rows(iter(text.splitlines()), settings, ctx, skip_rows, limit_rows, "test"))
    return rows, ctx


def test_parses_ddl_and_coerces_values():
    rows, ctx = collect(make_settings(), DUMP)

    assert ctx.table == TABLE
    assert len(ctx.columns) == 9
    assert ctx.data_rows == 2
    assert len(rows) == 2

    first = rows[0]
    assert first["usage_log_id"] == Decimal("31438253")
    assert first["account_id"] == Decimal("8")
    assert first["msisdn"] == "601169070013"
    assert first["act_usage_unit"] == Decimal("20519.0000000000000000")
    assert first["cr_time"] == datetime(2026, 1, 28, 11, 0, 56, 22000)
    assert first["rat_type"] == "4G"
    assert first["opposite_number"] is None
    assert first["roaming_destination_id"] == Decimal("79")


def test_unescapes_copy_special_characters():
    rows, _ = collect(make_settings(), DUMP)
    assert rows[1]["notes"] == "tab\there"


def test_skips_rows_already_loaded_but_counts_them():
    rows, ctx = collect(make_settings(), DUMP, skip_rows=1)

    assert len(rows) == 1
    assert rows[0]["usage_log_id"] == Decimal("31438254")
    assert ctx.data_rows == 2


def test_limit_rows_stops_early():
    rows, ctx = collect(make_settings(), DUMP, limit_rows=1)

    assert len(rows) == 1
    assert ctx.data_rows == 1


def test_documents_match_the_live_usage_schema():
    rows, _ = collect(make_settings(), DUMP)
    document = transform_row(rows[0], "iot_portal_tb_usage_log_old20260930")

    assert document["derived"] == {
        "service_type": "DATA",
        "roaming_status": "ROAMING",
        "opposite_number_type": None,
        "is_billable": True,
        "rat_family": "4G",
    }
    assert document["sync_metadata"]["source_table"] == "iot_portal_tb_usage_log_old20260930"
    assert document["usage_log_id"].to_decimal() == Decimal("31438253")


def test_voice_row_is_classified_as_voice():
    rows, _ = collect(make_settings(), DUMP)
    assert transform_row(rows[1], "t")["derived"]["service_type"] == "VOICE"
    assert transform_row(rows[1], "t")["derived"]["roaming_status"] == "NON_ROAMING"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("\\N", None),
        ("plain", "plain"),
        ("a\\tb", "a\tb"),
        ("a\\nb", "a\nb"),
        ("a\\\\b", "a\\b"),
        ("a\\rb", "a\rb"),
        ("\\101", "A"),
        ("\\x41", "A"),
    ],
)
def test_unescape_copy_field(raw, expected):
    assert unescape_copy_field(raw) == expected


def test_insert_style_dump_is_rejected():
    text = f"CREATE TABLE {TABLE} (\n    usage_log_id numeric(32,16)\n);\nINSERT INTO {TABLE} VALUES (1);\n"
    with pytest.raises(ValueError, match="INSERT"):
        collect(make_settings(), text)


def test_truncated_copy_block_is_rejected():
    text = DUMP.split("\\.")[0]
    with pytest.raises(ValueError, match="truncated"):
        collect(make_settings(), text)


def test_missing_type_information_is_rejected():
    text = f"COPY {TABLE} ({COLUMNS}) FROM stdin;\n1\t2\t3\t4\t5\t6\t7\t8\t9\n\\.\n"
    with pytest.raises(ValueError, match="no type information"):
        collect(make_settings(), text)


def test_column_types_override_fills_missing_ddl():
    settings = make_settings(
        column_types={name.strip(): "text" for name in COLUMNS.split(",")}
    )
    text = f"COPY {TABLE} ({COLUMNS}) FROM stdin;\n1\t2\t3\t4\t5\t6\t7\t8\t9\n\\.\n"
    rows, _ = collect(settings, text)
    assert rows[0]["usage_log_id"] == "1"


def test_parse_ddl_columns_ignores_constraints():
    columns = parse_ddl_columns(
        [
            "    usage_log_id numeric(32,16) NOT NULL,",
            "    cr_time timestamp(3) without time zone,",
            "    CONSTRAINT pk PRIMARY KEY (usage_log_id)",
        ]
    )
    assert columns == [
        ("usage_log_id", "numeric(32,16)"),
        ("cr_time", "timestamp(3) without time zone"),
    ]


def test_copy_without_a_column_list_uses_the_ddl_order():
    text = (
        f"CREATE TABLE {TABLE} (\n"
        "    usage_log_id numeric(32,16),\n"
        "    msisdn text\n"
        ");\n"
        f"COPY {TABLE} FROM stdin;\n"
        "31438253\t601169070013\n"
        "\\.\n"
    )
    rows, ctx = collect(make_settings(), text)

    assert ctx.columns == ["usage_log_id", "msisdn"]
    assert rows[0] == {"usage_log_id": Decimal("31438253"), "msisdn": "601169070013"}


def test_decompress_prefix_reads_a_gzip_prefix():
    text = "COPY x (a) FROM stdin;\n1\n\\.\n"
    raw = gzip.compress(text.encode("utf-8"))
    assert decompress_prefix(raw)[:20] == text[:20]
