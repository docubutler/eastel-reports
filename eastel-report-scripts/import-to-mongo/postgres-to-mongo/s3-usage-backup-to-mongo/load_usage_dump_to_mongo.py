"""Stream a pg_dump backup of the rolled-over usage table from S3 into MongoDB.

The backup is the plain-text SQL that ``pg_dump -t public.<table> | gzip | aws s3
cp`` produces: a CREATE TABLE block (which supplies the column names and types)
followed by a ``COPY ... FROM stdin;`` block holding the rows.

The load is resumable in three independent layers:

* the download continues from the last received byte (HTTP Range into a .part
  file), so the object is never fetched twice;
* once the .part file is complete it is kept, so every later run is a local read;
* progress is checkpointed in MongoDB after every batch of documents.

Replaying a batch is harmless: every write is an upsert keyed on the unique
``usage_log_id`` index, so the same row twice is the same document.

Documents are built with ``usage_document.transform_row``, the same function the
live sync uses, so the loaded collection has the same schema as ``usage_logs``.
"""
from __future__ import annotations

import argparse
import gzip
import io
import logging
import os
import re
import sys
import time
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterator

import boto3
import yaml
from pymongo import MongoClient, UpdateOne
from pymongo.errors import BulkWriteError, DuplicateKeyError


SYNC_FOLDER = Path(__file__).resolve().parent.parent / "postgres-to-mongo-usage-sync"
if str(SYNC_FOLDER) not in sys.path:
    sys.path.insert(0, str(SYNC_FOLDER))

from create_mongo_usage_collection import ensure_collection, ensure_usage_indexes  # noqa: E402
from usage_document import transform_row  # noqa: E402


DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.yml")
DEFAULT_MONGO_DB = "eastel-data"
DEFAULT_MONGO_COLLECTION = "usage_logs_pre_20261001"
DEFAULT_STATE_COLLECTION = "usage_s3_load_state"
DEFAULT_BATCH_SIZE = 5000
DEFAULT_PROGRESS_EVERY_ROWS = 100000
DEFAULT_LOCK_TIMEOUT_SECONDS = 3600
DEFAULT_CACHE_DIR_NAME = "usage-dump-cache"
LIVE_COLLECTIONS = {"usage_logs", "usage_sync", "usage_synced"}
CACHE_FILE_NAME = "source.sql.gz"
PART_FILE_NAME = "source.sql.gz.part"
GZIP_MAGIC = b"\x1f\x8b"
PGDUMP_MAGIC = b"PGDMP"
INSPECT_BYTES = 2 * 1024 * 1024
COPY_CHUNK_BYTES = 1 << 20
DOWNLOAD_LOG_BYTES = 256 << 20

LOG = logging.getLogger("load_usage_dump_to_mongo")

CREATE_TABLE_RE = re.compile(r"^CREATE TABLE\s+(?P<table>\S+)\s*\($", re.IGNORECASE)
COPY_RE = re.compile(
    r"^COPY\s+(?P<table>\S+)\s*\((?P<columns>.*)\)\s+FROM\s+stdin;\s*$", re.IGNORECASE
)
COPY_NO_COLUMNS_RE = re.compile(r"^COPY\s+(?P<table>\S+)\s+FROM\s+stdin;\s*$", re.IGNORECASE)
INSERT_RE = re.compile(r"^INSERT INTO\s+\S+", re.IGNORECASE)
COLUMN_LINE_RE = re.compile(r"^\s+(?P<name>\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_$]*)\s+(?P<type>.+?),?\s*$")
TYPE_HEAD_RE = re.compile(
    r"^(?P<type>[A-Za-z][A-Za-z ]*(?:\(\s*[\d\s,]+\))?(?:\s+[A-Za-z ]+)?(?:\[\])?)"
)
NON_COLUMN_PREFIXES = (
    "constraint",
    "primary key",
    "unique",
    "check",
    "exclude",
    "foreign key",
)


INT_TYPES = {
    "smallint", "integer", "bigint", "int", "int2", "int4", "int8",
    "smallserial", "serial", "bigserial", "oid",
}
NUMERIC_TYPES = {"numeric", "decimal", "money"}
FLOAT_TYPES = {"double precision", "real", "float4", "float8"}
BOOL_TYPES = {"boolean", "bool"}
TIMESTAMP_TYPES = {
    "timestamp without time zone", "timestamp with time zone", "timestamp", "timestamptz",
}
DATE_TYPES = {"date"}
TEXT_TYPES = {
    "character varying", "varchar", "character", "char", "bpchar", "text", "citext",
    "uuid", "json", "jsonb", "xml", "inet", "cidr", "macaddr", "interval",
    "time without time zone", "time with time zone", "time", "timetz",
}

COPY_ESCAPES = {
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
}


# --------------------------------------------------------------------------- cli


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Load a pg_dump (.sql.gz) usage-table backup from S3 into MongoDB."
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to YAML config file.")
    parser.add_argument("--inspect", action="store_true", help="Print the dump header and sample documents, then exit.")
    parser.add_argument("--status", action="store_true", help="Print stored progress, then exit.")
    parser.add_argument("--verify", action="store_true", help="Compare stored progress with the target collection, then exit.")
    parser.add_argument("--dry-run", action="store_true", help="Parse and count rows; write nothing anywhere.")
    parser.add_argument("--restart", action="store_true", help="Ignore the checkpoint and load from the first row.")
    parser.add_argument("--limit-rows", type=int, default=0, help="Stop after N data rows (testing).")
    parser.add_argument("--batch-size", type=int, default=0, help="Override load.batch_size.")
    parser.add_argument("--on-conflict", choices=["update", "ignore"], default="", help="Override load.on_conflict.")
    parser.add_argument("--mongo-db", default="", help="Override mongo.database.")
    parser.add_argument("--mongo-collection", default="", help="Override mongo.collection.")
    parser.add_argument("--cache-dir", default="", help="Override load.cache_dir.")
    parser.add_argument(
        "--allow-live-collection",
        action="store_true",
        help="Permit writing into a live collection (usage_logs and friends).",
    )
    return parser.parse_args()


# --------------------------------------------------------------------------- config


def load_config(config_path: str) -> dict[str, Any]:
    path = Path(config_path).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a YAML object: {path}")
    return data


def section(config: dict[str, Any], name: str) -> dict[str, Any]:
    value = config.get(name) or {}
    if not isinstance(value, dict):
        raise ValueError(f"Config key '{name}' must be a YAML object.")
    return value


def pick(cli_value: Any, config_value: Any, env_name: str, default: Any) -> Any:
    env_value = os.getenv(env_name)
    if env_value not in (None, ""):
        return env_value
    if cli_value not in (None, "", 0):
        return cli_value
    if config_value not in (None, "", 0):
        return config_value
    return default


class Settings:
    def __init__(self, config: dict[str, Any], args: argparse.Namespace) -> None:
        s3 = section(config, "s3")
        mongo = section(config, "mongo")
        load = section(config, "load")

        self.bucket = str(pick("", s3.get("bucket"), "S3_BUCKET", "")).strip()
        self.key = str(pick("", s3.get("key"), "S3_KEY", "")).strip()
        if not self.bucket or not self.key:
            raise ValueError("s3.bucket and s3.key are required.")
        self.s3_region = str(s3.get("region") or "").strip()
        self.s3_endpoint_url = str(s3.get("endpoint_url") or "").strip()
        self.s3_profile = str(s3.get("profile") or "").strip()

        self.mongo_uri = str(pick("", mongo.get("uri"), "MONGO_URI", "")).strip()
        if not self.mongo_uri:
            raise ValueError("mongo.uri is required (or set MONGO_URI).")
        self.mongo_db = str(pick(args.mongo_db, mongo.get("database"), "MONGO_DB", DEFAULT_MONGO_DB)).strip()
        self.mongo_collection = str(
            pick(args.mongo_collection, mongo.get("collection"), "MONGO_COLLECTION", DEFAULT_MONGO_COLLECTION)
        ).strip()
        self.state_collection = str(
            pick("", mongo.get("state_collection"), "MONGO_STATE_COLLECTION", DEFAULT_STATE_COLLECTION)
        ).strip()

        self.cache_dir = Path(
            str(pick(args.cache_dir, load.get("cache_dir"), "LOAD_CACHE_DIR", DEFAULT_CACHE_DIR_NAME))
        ).expanduser()
        self.stream = bool(load.get("stream", True))
        self.tee = bool(load.get("tee", True))
        self.on_conflict = str(
            pick(args.on_conflict, load.get("on_conflict"), "LOAD_ON_CONFLICT", "update")
        ).strip().lower()
        if self.on_conflict not in {"update", "ignore"}:
            raise ValueError("load.on_conflict must be 'update' or 'ignore'.")
        self.batch_size = int(pick(args.batch_size, load.get("batch_size"), "LOAD_BATCH_SIZE", DEFAULT_BATCH_SIZE))
        if self.batch_size <= 0:
            raise ValueError("load.batch_size must be positive.")
        self.id_field = str(load.get("id_field") or "usage_log_id").strip()
        self.source_table_label = str(load.get("source_table") or "").strip()
        self.source_table_filter = str(load.get("source_table_filter") or "").strip()
        column_types = load.get("column_types") or {}
        if not isinstance(column_types, dict):
            raise ValueError("load.column_types must be a YAML object of column -> postgres type.")
        self.column_types = {str(key): str(value) for key, value in column_types.items()}
        self.strict_types = bool(load.get("strict_types", False))
        self.indexes_after_load = str(load.get("indexes_after_load", "after")).strip().lower()
        if self.indexes_after_load not in {"after", "before", "none"}:
            raise ValueError("load.indexes_after_load must be 'after', 'before' or 'none'.")
        self.allow_live_collection = bool(
            args.allow_live_collection or load.get("allow_live_collection", False)
        )
        self.lock_timeout_seconds = int(load.get("lock_timeout_seconds", DEFAULT_LOCK_TIMEOUT_SECONDS))
        self.progress_every_rows = int(load.get("progress_every_rows", DEFAULT_PROGRESS_EVERY_ROWS))
        self.encoding = str(load.get("encoding") or "utf-8").strip()

        self.state_key = f"s3://{self.bucket}/{self.key}->{self.mongo_db}.{self.mongo_collection}"
        self.lock_key = f"lock::{self.state_key}"

    @property
    def source_label(self) -> str:
        return self.source_table_label


def configure_logging(config: dict[str, Any]) -> None:
    level = str(section(config, "logging").get("level") or "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )


def human_bytes(value: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024 or unit == "TiB":
            return f"{value:,.1f} {unit}"
        value /= 1024
    return f"{value:,.1f} TiB"


# --------------------------------------------------------------------------- s3


class S3Store:
    def __init__(self, settings: Settings) -> None:
        session = boto3.session.Session(profile_name=settings.s3_profile or None)
        self.client = session.client(
            "s3",
            region_name=settings.s3_region or None,
            endpoint_url=settings.s3_endpoint_url or None,
        )
        self.bucket = settings.bucket
        self.key = settings.key
        self._head: dict[str, Any] | None = None

    @property
    def head(self) -> dict[str, Any]:
        if self._head is None:
            self._head = self.client.head_object(Bucket=self.bucket, Key=self.key)
        return self._head

    @property
    def size(self) -> int:
        return int(self.head["ContentLength"])

    @property
    def etag(self) -> str:
        return str(self.head.get("ETag", "")).strip('"')

    def get_body(self, start: int = 0) -> Any:
        kwargs: dict[str, Any] = {"Bucket": self.bucket, "Key": self.key}
        if start:
            kwargs["Range"] = f"bytes={start}-"
        return self.client.get_object(**kwargs)["Body"]

    def get_prefix(self, length: int) -> bytes:
        body = self.client.get_object(
            Bucket=self.bucket, Key=self.key, Range=f"bytes=0-{length - 1}"
        )["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def download_from(self, start: int, path: Path, total: int) -> None:
        """Append the object from ``start`` to ``path`` using a Range request."""
        body = self.get_body(start)
        done = start
        next_log = start + DOWNLOAD_LOG_BYTES
        started = time.perf_counter()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("ab" if start else "wb") as handle:
                while True:
                    chunk = body.read(COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    if done >= next_log:
                        next_log = done + DOWNLOAD_LOG_BYTES
                        elapsed = max(time.perf_counter() - started, 1e-9)
                        LOG.info(
                            "downloaded %s / %s (%s, %s/s)",
                            human_bytes(done),
                            human_bytes(total),
                            f"{done * 100 / total:.1f}%" if total else "-",
                            human_bytes((done - start) / elapsed),
                        )
        finally:
            body.close()


class DumpCache:
    """Local copy of the S3 object: .part while downloading, then the final file."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.local_path = directory / CACHE_FILE_NAME
        self.part_path = directory / PART_FILE_NAME

    def part_size(self) -> int:
        return self.part_path.stat().st_size if self.part_path.exists() else 0

    def is_complete(self) -> bool:
        return self.local_path.exists()

    def finalise(self, expected_size: int) -> None:
        actual = self.part_size()
        if actual != expected_size:
            raise RuntimeError(
                f"downloaded {actual:,} bytes but the object is {expected_size:,}; the transfer "
                "was truncated. Re-run to resume it."
            )
        os.replace(self.part_path, self.local_path)
        LOG.info("cached dump ready: %s (%s)", self.local_path, human_bytes(actual))


class TeeReader(io.RawIOBase):
    """Reads from an S3 body while appending the same bytes to a local file."""

    def __init__(self, body: Any, handle: Any) -> None:
        self._body = body
        self._handle = handle
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        chunk = self._body.read(COPY_CHUNK_BYTES if size is None or size < 0 else size)
        if chunk:
            self._handle.write(chunk)
            self.bytes_read += len(chunk)
        return chunk


def _open_local_text(settings: Settings, path: Path):
    return gzip.open(
        path, "rt", encoding=settings.encoding, errors="surrogateescape", newline=""
    )


def iter_dump_lines(settings: Settings, store: S3Store, cache: DumpCache) -> Iterator[str]:
    """Yield the dump as text lines, downloading (or resuming) as needed."""
    cache.directory.mkdir(parents=True, exist_ok=True)

    if cache.is_complete():
        LOG.info("reading cached dump: %s", cache.local_path)
        with _open_local_text(settings, cache.local_path) as handle:
            yield from handle
        return

    total = store.size

    start = cache.part_size() if settings.tee else 0
    if start:
        LOG.info("resuming download at %s of %s", human_bytes(start), human_bytes(total))
        store.download_from(start, cache.part_path, total)
        cache.finalise(total)
        with _open_local_text(settings, cache.local_path) as handle:
            yield from handle
        return

    if not settings.stream:
        LOG.info("downloading %s", human_bytes(total))
        store.download_from(0, cache.part_path, total)
        cache.finalise(total)
        with _open_local_text(settings, cache.local_path) as handle:
            yield from handle
        return

    LOG.info("streaming from s3://%s/%s (%s)", store.bucket, store.key, human_bytes(total))
    body = store.get_body(0)
    part_handle = cache.part_path.open("wb") if settings.tee else None
    try:
        source = TeeReader(body, part_handle) if part_handle else body
        reader = gzip.GzipFile(fileobj=source, mode="rb")
        try:
            with io.TextIOWrapper(
                reader, encoding=settings.encoding, errors="surrogateescape", newline=""
            ) as text:
                yield from text
        finally:
            reader.close()
    finally:
        body.close()
        if part_handle:
            part_handle.close()
    if part_handle:
        cache.finalise(total)


def read_dump_prefix(settings: Settings, store: S3Store, cache: DumpCache) -> bytes:
    """First bytes of the compressed object, from the cache when it exists."""
    if cache.is_complete():
        with cache.local_path.open("rb") as handle:
            return handle.read(INSPECT_BYTES)
    if settings.tee and cache.part_size():
        with cache.part_path.open("rb") as handle:
            return handle.read(INSPECT_BYTES)
    return store.get_prefix(INSPECT_BYTES)


def decompress_prefix(raw: bytes) -> str:
    if raw.startswith(GZIP_MAGIC):
        return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw).decode("utf-8", "replace")
    return raw.decode("utf-8", "replace")


# --------------------------------------------------------------------------- parsing


def unescape_copy_field(text: str) -> str | None:
    """Decode one COPY text-format field; ``\\N`` is SQL NULL."""
    if text == "\\N":
        return None
    if "\\" not in text:
        return text
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        index += 1
        if index >= length:
            out.append("\\")
            break
        escape = text[index]
        if escape in COPY_ESCAPES:
            out.append(COPY_ESCAPES[escape])
            index += 1
        elif escape == "x":
            digits = ""
            index += 1
            while index < length and len(digits) < 2 and text[index] in "0123456789abcdefABCDEF":
                digits += text[index]
                index += 1
            if digits:
                out.append(bytes([int(digits, 16) & 0xFF]).decode("utf-8", "surrogateescape"))
            else:
                out.append("x")
        elif escape in "01234567":
            digits = ""
            while index < length and len(digits) < 3 and text[index] in "01234567":
                digits += text[index]
                index += 1
            out.append(bytes([int(digits, 8) & 0xFF]).decode("utf-8", "surrogateescape"))
        else:
            out.append(escape)
            index += 1
    return "".join(out)


def base_type(pg_type: str) -> str:
    text = pg_type.strip().lower()
    text = re.sub(r"\[\]$", "", text)
    text = re.sub(r"\(.*?\)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def clean_column_type(text: str) -> str:
    """Drop the parts of a DDL column definition that are not the type."""
    value = text.strip().rstrip(",").strip()
    value = re.split(r"\s+DEFAULT\s+", value, maxsplit=1, flags=re.IGNORECASE)[0]
    value = re.split(r"\s+COLLATE\s+", value, maxsplit=1, flags=re.IGNORECASE)[0]
    value = re.split(r"\s+CHECK\s*\(", value, maxsplit=1, flags=re.IGNORECASE)[0]
    value = re.sub(r"\s+(NOT\s+NULL|NULL)\s*$", "", value, flags=re.IGNORECASE)
    return value.strip()


def parse_ddl_columns(lines: list[str]) -> list[tuple[str, str]]:
    columns: list[tuple[str, str]] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.lower().startswith(NON_COLUMN_PREFIXES):
            continue
        match = COLUMN_LINE_RE.match(line)
        if not match:
            continue
        type_match = TYPE_HEAD_RE.match(clean_column_type(match.group("type")))
        if not type_match:
            continue
        columns.append((match.group("name").strip('"'), type_match.group("type").strip()))
    return columns


def normalise_timestamp(text: str) -> datetime:
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    value = re.sub(r"([+-]\d{2})$", r"\1:00", value)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


class ParseContext:
    def __init__(self) -> None:
        self.tables: dict[str, list[tuple[str, str]]] = {}
        self.table: str | None = None
        self.columns: list[str] = []
        self.data_rows = 0
        self.copy_blocks = 0
        self.unknown_types: set[str] = set()

    @property
    def pg_types(self) -> dict[str, str]:
        return dict(self.tables.get(self.table or "", []))


def table_allowed(table: str, first_table: str | None, wanted: str) -> bool:
    if wanted:
        return table == wanted or table.split(".")[-1] == wanted.split(".")[-1]
    return first_table is None or table == first_table


def coerce_value(text: str | None, pg_type: str, ctx: ParseContext, strict: bool) -> Any:
    if text is None:
        return None
    kind = base_type(pg_type)
    if kind in INT_TYPES:
        return int(text)
    if kind in NUMERIC_TYPES:
        return Decimal(text)
    if kind in FLOAT_TYPES:
        return float(text)
    if kind in BOOL_TYPES:
        return text.strip().lower() in {"t", "true", "y", "yes", "1"}
    if kind in TIMESTAMP_TYPES:
        return normalise_timestamp(text)
    if kind in DATE_TYPES:
        return datetime.fromisoformat(text.strip()).replace(tzinfo=None)
    if kind in TEXT_TYPES:
        return text
    if strict:
        raise ValueError(f"unsupported PostgreSQL type '{pg_type}'; add it to load.column_types.")
    if kind not in ctx.unknown_types:
        ctx.unknown_types.add(kind)
        LOG.warning("storing unknown PostgreSQL type '%s' as text", pg_type)
    return text


def iter_rows(
    lines: Iterator[str],
    settings: Settings,
    ctx: ParseContext,
    skip_rows: int,
    limit_rows: int,
    progress_label: str,
) -> Iterator[dict[str, Any]]:
    """Yield coerced rows from the dump's COPY block."""
    state = "preamble"
    ddl_table = ""
    ddl_lines: list[str] = []
    first_table: str | None = None
    wanted = settings.source_table_filter
    types: dict[str, str] = {}
    columns: list[str] = []
    started = time.perf_counter()
    next_progress = skip_rows + settings.progress_every_rows

    for raw in lines:
        line = raw.rstrip("\r\n")

        if state == "ddl":
            if line.strip() == ");":
                ctx.tables[ddl_table] = parse_ddl_columns(ddl_lines)
                state = "preamble"
                ddl_lines = []
            else:
                ddl_lines.append(line)
            continue

        if state == "skip_rows":
            if line == "\\.":
                state = "preamble"
            continue

        if state == "rows":
            if line == "\\.":
                state = "preamble"
                continue
            if limit_rows and ctx.data_rows >= skip_rows + limit_rows:
                return
            ctx.data_rows += 1
            if ctx.data_rows <= skip_rows:
                if ctx.data_rows >= next_progress:
                    next_progress = ctx.data_rows + settings.progress_every_rows
                    LOG.info(
                        "%s: skipped %s of %s rows to resume",
                        progress_label, f"{ctx.data_rows:,}", f"{skip_rows:,}",
                    )
                continue
            values = line.split("\t")
            if len(values) != len(columns):
                raise ValueError(
                    f"row {ctx.data_rows:,} has {len(values)} fields but the COPY block "
                    f"declares {len(columns)} columns"
                )
            row: dict[str, Any] = {}
            for name, text in zip(columns, values):
                row[name] = coerce_value(
                    unescape_copy_field(text), types.get(name, "text"), ctx, settings.strict_types
                )
            yield row
            if ctx.data_rows >= next_progress:
                next_progress = ctx.data_rows + settings.progress_every_rows
                elapsed = max(time.perf_counter() - started, 1e-9)
                LOG.info(
                    "%s: %s rows parsed (%s rows/s)",
                    progress_label, f"{ctx.data_rows:,}", f"{int((ctx.data_rows - skip_rows) / elapsed):,}",
                )
            continue

        create = CREATE_TABLE_RE.match(line)
        if create:
            ddl_table = create.group("table").strip()
            state = "ddl"
            ddl_lines = []
            continue

        copy = COPY_RE.match(line)
        copy_plain = None if copy else COPY_NO_COLUMNS_RE.match(line)
        if copy or copy_plain:
            table = (copy or copy_plain).group("table").strip()
            ctx.copy_blocks += 1
            if first_table is None:
                first_table = table
            declared = ctx.tables.get(table) or ctx.tables.get(table.split(".")[-1]) or []
            if not table_allowed(table, first_table, wanted):
                LOG.info("skipping COPY block for %s", table)
                state = "skip_rows"
                continue
            ctx.table = table
            if copy:
                columns = [
                    column.strip().strip('"')
                    for column in copy.group("columns").split(",")
                    if column.strip()
                ]
            else:
                columns = [name for name, _type in declared]
                if not columns:
                    raise ValueError(
                        f"{table}: the COPY statement has no column list and the CREATE TABLE "
                        "block was not found, so the column order is unknown."
                    )
            ctx.columns = columns
            types = dict(declared)
            types.update(settings.column_types)
            missing = [name for name in columns if name not in types]
            if missing:
                raise ValueError(
                    f"no type information for column(s) {', '.join(missing)} in {table}; "
                    "add them to load.column_types."
                )
            state = "rows"
            continue

        if INSERT_RE.match(line):
            raise ValueError(
                "this dump uses INSERT statements instead of COPY; re-create it with plain "
                "pg_dump (COPY is the default) before loading."
            )

    if state == "rows":
        raise ValueError("the dump ended inside a COPY block; the object is truncated.")
    if not ctx.copy_blocks:
        raise ValueError("no COPY ... FROM stdin block found; is this a plain pg_dump file?")
    if not ctx.columns:
        raise ValueError("no usable COPY block matched load.source_table_filter.")


# --------------------------------------------------------------------------- mongo


def coerce_id(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("usage_log_id cannot be a boolean")
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, Decimal):
        return int(value)
    return int(str(value).strip())


class Writer:
    """Buffers rows and upserts them, keyed on the unique usage_log_id index."""

    def __init__(self, collection, settings: Settings, label: Callable[[], str]) -> None:
        self.collection = collection
        self.settings = settings
        self.label = label
        self._batch: dict[int, dict[str, Any]] = {}
        self.docs_written = 0
        self.last_id: int | None = None
        self.build_seconds = 0.0
        self.write_seconds = 0.0

    def add(self, row: dict[str, Any]) -> None:
        key = coerce_id(row[self.settings.id_field])
        self._batch[key] = row
        self.last_id = key

    @property
    def pending(self) -> int:
        return len(self._batch)

    def flush(self) -> int:
        if not self._batch:
            return 0
        operator = "$set" if self.settings.on_conflict == "update" else "$setOnInsert"
        source_table = self.label()
        build_started = time.perf_counter()
        operations = [
            UpdateOne(
                {self.settings.id_field: key},
                {operator: transform_row(row, source_table)},
                upsert=True,
            )
            for key, row in self._batch.items()
        ]
        self.build_seconds += time.perf_counter() - build_started
        write_started = time.perf_counter()
        try:
            self.collection.bulk_write(operations, ordered=False)
        except BulkWriteError as exc:
            raise RuntimeError(f"Mongo bulk write failed: {exc.details}") from exc
        finally:
            self.write_seconds += time.perf_counter() - write_started
        self.docs_written += len(operations)
        self._batch.clear()
        return len(operations)


def new_state(settings: Settings, store: S3Store) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "_id": settings.state_key,
        "version": 1,
        "source": {"bucket": settings.bucket, "key": settings.key, "etag": store.etag, "size": store.size},
        "target": {"database": settings.mongo_db, "collection": settings.mongo_collection},
        "on_conflict": settings.on_conflict,
        "rows_seen": 0,
        "docs_written": 0,
        "batches": 0,
        "last_id": None,
        "status": "running",
        "started_at": now,
        "updated_at": now,
        "completed_at": None,
    }


def state_is_usable(state: dict[str, Any], settings: Settings, store: S3Store) -> bool:
    return (
        state.get("source", {}).get("etag") == store.etag
        and int(state.get("source", {}).get("size", -1)) == store.size
        and state.get("target", {}).get("collection") == settings.mongo_collection
        and state.get("target", {}).get("database") == settings.mongo_db
    )


def acquire_lock(state_collection, settings: Settings, owner: str) -> bool:
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=settings.lock_timeout_seconds)
    try:
        state_collection.update_one(
            {"_id": settings.lock_key, "$or": [{"expires_at": {"$lt": now}}, {"owner_id": owner}]},
            {"$set": {"owner_id": owner, "expires_at": expires_at, "acquired_at": now}},
            upsert=True,
        )
    except DuplicateKeyError:
        return False
    document = state_collection.find_one({"_id": settings.lock_key}) or {}
    return document.get("owner_id") == owner


def refresh_lock(state_collection, settings: Settings, owner: str) -> None:
    state_collection.update_one(
        {"_id": settings.lock_key, "owner_id": owner},
        {"$set": {"expires_at": datetime.now(timezone.utc) + timedelta(seconds=settings.lock_timeout_seconds)}},
    )


def release_lock(state_collection, settings: Settings, owner: str) -> None:
    state_collection.delete_one({"_id": settings.lock_key, "owner_id": owner})


# --------------------------------------------------------------------------- commands


def print_status(settings: Settings, state_collection) -> int:
    state = state_collection.find_one({"_id": settings.state_key})
    if not state:
        print(f"no load state for {settings.state_key}")
        return 1
    print(f"source         : s3://{settings.bucket}/{settings.key}")
    print(f"target         : {settings.mongo_db}.{settings.mongo_collection}")
    print(f"rows seen      : {state.get('rows_seen', 0):,}")
    print(f"documents sent : {state.get('docs_written', 0):,}")
    print(f"batches        : {state.get('batches', 0):,}")
    print(f"last id        : {state.get('last_id')}")
    print(f"status         : {state.get('status')}")
    print(f"updated        : {state.get('updated_at')}")
    return 0


def verify(settings: Settings, state_collection, collection) -> int:
    state = state_collection.find_one({"_id": settings.state_key})
    if not state:
        print(f"no load state for {settings.state_key}")
        return 1
    counted = collection.count_documents({})
    print(f"source         : s3://{settings.bucket}/{settings.key}")
    print(f"target         : {settings.mongo_db}.{settings.mongo_collection}")
    print(f"rows in dump   : {state.get('rows_seen', 0):,} (last checkpoint)")
    print(f"documents sent : {state.get('docs_written', 0):,}")
    print(f"documents now  : {counted:,}")
    print(f"status         : {state.get('status')}")
    if counted >= int(state.get("docs_written", 0)):
        print("MATCH - every loaded document is present in the target collection.")
        return 0
    print("MISMATCH - fewer documents than were reported as sent; re-run to finish the load.")
    return 2


def inspect(settings: Settings, store: S3Store, cache: DumpCache) -> int:
    print(f"source      : s3://{settings.bucket}/{settings.key}")
    try:
        print(f"size        : {human_bytes(store.size)} ({store.size:,} bytes)")
        print(f"etag        : {store.etag}")
    except Exception as exc:  # noqa: BLE001 - inspection should still work from the cache offline
        print(f"s3 head     : unavailable ({exc})")
    raw = read_dump_prefix(settings, store, cache)
    if raw.startswith(PGDUMP_MAGIC):
        print("format      : PostgreSQL custom/archive - not supported by this loader")
        print("              re-create the backup with plain pg_dump (no -Fc) so it contains COPY blocks.")
        return 2
    print(f"compression : {'gzip' if raw.startswith(GZIP_MAGIC) else 'none'}")
    text = decompress_prefix(raw)

    ctx = ParseContext()
    sample: list[dict[str, Any]] = []
    try:
        for row in iter_rows(iter(text.splitlines()), settings, ctx, 0, 0, "inspect"):
            sample.append(row)
            if len(sample) >= 3:
                break
    except ValueError as exc:
        print(f"parse error : {exc}")
        return 2

    print(f"table       : {ctx.table or '(not found in the first 2 MiB)'}")
    print(f"columns     : {len(ctx.columns)}")
    pg_types = ctx.pg_types
    for name in ctx.columns:
        print(f"  - {name:<40} {pg_types.get(name, '(unknown)')}")
    if ctx.unknown_types:
        print(f"stored as text: {', '.join(sorted(ctx.unknown_types))}")

    label = settings.source_label or (ctx.table or settings.key).split(".")[-1]
    print(f"sample documents ({len(sample)}, header columns only):")
    for row in sample:
        document = transform_row(row, label)
        keys = ["usage_log_id", "msisdn", "rat_type", "usage_start_time", "act_usage_unit"]
        summary = {key: document.get(key) for key in keys if key in document}
        summary["derived"] = document.get("derived")
        print(f"  {summary}")
    return 0


def run_dry_run(settings: Settings, store: S3Store, cache: DumpCache, args: argparse.Namespace) -> int:
    ctx = ParseContext()
    lines = iter_dump_lines(settings, store, cache)
    started = time.perf_counter()
    ids: set[int] = set()
    try:
        for row in iter_rows(lines, settings, ctx, 0, args.limit_rows, "dry-run"):
            ids.add(coerce_id(row[settings.id_field]))
    finally:
        lines.close()
    elapsed = max(time.perf_counter() - started, 1e-9)
    print(f"table          : {ctx.table}")
    print(f"columns        : {len(ctx.columns)}")
    print(f"data rows      : {ctx.data_rows:,}")
    print(f"distinct ids   : {len(ids):,}")
    print(f"parse rate     : {int(ctx.data_rows / elapsed):,} rows/s")
    print("dry run: nothing was written")
    return 0


def run_locked(
    settings: Settings,
    store: S3Store,
    cache: DumpCache,
    args: argparse.Namespace,
    database,
    state_collection,
    owner: str,
) -> int:
    collection = ensure_collection(database, settings.mongo_collection)
    if settings.indexes_after_load == "before":
        created = ensure_usage_indexes(collection, reporting=True)
        LOG.info("indexes created before the load: %s", ", ".join(created))
    else:
        # The unique usage_log_id index must exist before the first write: an
        # upsert without it scans the whole collection, so the load is quadratic.
        unique_indexes = ensure_usage_indexes(collection, reporting=False)
        LOG.info("upsert key ready: %s", ", ".join(unique_indexes))

    state = None if args.restart else state_collection.find_one({"_id": settings.state_key})
    if state and not state_is_usable(state, settings, store):
        LOG.error("the stored checkpoint belongs to a different source object or target; use --restart.")
        return 2
    if args.restart:
        state_collection.delete_one({"_id": settings.state_key})
        state = None
    if not state:
        state = new_state(settings, store)

    skip_rows = int(state.get("rows_seen", 0))
    ctx = ParseContext()
    writer = Writer(
        collection,
        settings,
        lambda: settings.source_label or (ctx.table or settings.key).split(".")[-1],
    )
    writer.docs_written = int(state.get("docs_written", 0))
    started = time.perf_counter()
    last_refresh = time.monotonic()

    if skip_rows:
        LOG.info(
            "resuming after %s rows (%s documents already sent)",
            f"{skip_rows:,}", f"{writer.docs_written:,}",
        )
    LOG.info(
        "loading s3://%s/%s into %s.%s (%s on conflict)",
        settings.bucket, settings.key, settings.mongo_db, settings.mongo_collection,
        settings.on_conflict,
    )

    lines = iter_dump_lines(settings, store, cache)
    rate_started: float | None = None
    batch_started = time.perf_counter()
    try:
        for row in iter_rows(lines, settings, ctx, skip_rows, args.limit_rows, "load"):
            if rate_started is None:
                # Start the clock at the first loaded row so the download and the
                # resume skip do not dilute the throughput figure.
                rate_started = time.perf_counter()
            writer.add(row)
            if writer.pending >= settings.batch_size:
                flush_started = time.perf_counter()
                build_before, write_before = writer.build_seconds, writer.write_seconds
                written = writer.flush()
                parse_seconds = flush_started - batch_started
                build_seconds = writer.build_seconds - build_before
                write_seconds = writer.write_seconds - write_before
                state.update(
                    rows_seen=ctx.data_rows,
                    docs_written=writer.docs_written,
                    batches=int(state.get("batches", 0)) + 1,
                    last_id=writer.last_id,
                    updated_at=datetime.now(timezone.utc),
                )
                state_collection.replace_one({"_id": settings.state_key}, state, upsert=True)
                elapsed = max(time.perf_counter() - rate_started, 1e-9)
                LOG.info(
                    "rows %s | documents %s (+%s) | %s docs/s | batch %.1fs = "
                    "parse %.1fs + build %.1fs + write %.1fs | last id %s",
                    f"{ctx.data_rows:,}", f"{writer.docs_written:,}", f"{written:,}",
                    f"{int((writer.docs_written - skip_rows) / elapsed):,}",
                    parse_seconds + build_seconds + write_seconds,
                    parse_seconds, build_seconds, write_seconds,
                    writer.last_id,
                )
                batch_started = time.perf_counter()
                if time.monotonic() - last_refresh > 60:
                    refresh_lock(state_collection, settings, owner)
                    last_refresh = time.monotonic()
        written = writer.flush()
        if written:
            LOG.info("flushed final batch of %s document(s)", f"{written:,}")
    finally:
        lines.close()

    state.update(
        rows_seen=ctx.data_rows,
        docs_written=writer.docs_written,
        last_id=writer.last_id,
        updated_at=datetime.now(timezone.utc),
    )
    finished = not args.limit_rows or ctx.data_rows >= skip_rows + args.limit_rows
    if finished:
        state["status"] = "completed"
        state["completed_at"] = datetime.now(timezone.utc)
        if settings.indexes_after_load == "after":
            LOG.info("building the usage reporting indexes")
            ensure_usage_indexes(collection, reporting=True)
    state_collection.replace_one({"_id": settings.state_key}, state, upsert=True)

    elapsed = max(time.perf_counter() - (rate_started or started), 1e-9)
    parse_total = max(elapsed - writer.build_seconds - writer.write_seconds, 0.0)
    LOG.info(
        "done | rows %s | documents %s | %s docs/s | status %s",
        f"{ctx.data_rows:,}", f"{writer.docs_written:,}",
        f"{int(max(ctx.data_rows - skip_rows, 0) / elapsed):,}", state["status"],
    )
    LOG.info(
        "time split | parse %.1fs (%.0f%%) + build %.1fs (%.0f%%) + write %.1fs (%.0f%%)",
        parse_total, 100 * parse_total / elapsed,
        writer.build_seconds, 100 * writer.build_seconds / elapsed,
        writer.write_seconds, 100 * writer.write_seconds / elapsed,
    )
    if not finished:
        LOG.info("stopped after --limit-rows; re-run without it to continue.")
    return 0


def log_mongo_topology(client) -> None:
    """Log where writes are going and how they are acknowledged."""
    started = time.perf_counter()
    try:
        client.admin.command("ping")
        latency_ms = (time.perf_counter() - started) * 1000
        hello = client.admin.command("hello")
    except Exception as exc:  # noqa: BLE001 - diagnostics must never block the load
        LOG.warning("could not inspect the Mongo topology: %s", exc)
        return
    kind = "mongos (sharded)" if hello.get("msg") == "isdbgrid" else (
        f"replica set {hello.get('setName')}" if hello.get("setName") else "standalone"
    )
    LOG.info(
        "mongo: %s | hosts %s | ping %.1f ms | write concern %s",
        kind,
        ", ".join(hello.get("hosts") or []),
        latency_ms,
        client.write_concern.document or {"w": "default"},
    )


def run_load(settings: Settings, store: S3Store, cache: DumpCache, args: argparse.Namespace) -> int:
    if args.dry_run:
        return run_dry_run(settings, store, cache, args)

    client = MongoClient(settings.mongo_uri)
    try:
        log_mongo_topology(client)
        database = client[settings.mongo_db]
        if settings.mongo_collection in LIVE_COLLECTIONS and not settings.allow_live_collection:
            LOG.error(
                "%s is a live collection. Re-run with --allow-live-collection if this is deliberate.",
                settings.mongo_collection,
            )
            return 2
        state_collection = database[settings.state_collection]
        owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        if not acquire_lock(state_collection, settings, owner):
            LOG.error("another load holds %s; wait for it to finish or expire.", settings.lock_key)
            return 2
        try:
            return run_locked(settings, store, cache, args, database, state_collection, owner)
        finally:
            release_lock(state_collection, settings, owner)
    finally:
        client.close()


def main() -> int:
    args = parse_args()
    config = load_config(args.config)
    configure_logging(config)
    try:
        settings = Settings(config, args)
    except ValueError as exc:
        LOG.error("%s", exc)
        return 2

    store = S3Store(settings)
    cache = DumpCache(settings.cache_dir)

    if args.inspect:
        return inspect(settings, store, cache)

    if args.status or args.verify:
        client = MongoClient(settings.mongo_uri)
        try:
            database = client[settings.mongo_db]
            state_collection = database[settings.state_collection]
            if args.status:
                return print_status(settings, state_collection)
            return verify(settings, state_collection, database[settings.mongo_collection])
        finally:
            client.close()

    return run_load(settings, store, cache, args)


if __name__ == "__main__":
    sys.exit(main())
