import argparse
import copy
import gzip
import io
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from load_usage_dump_to_mongo import (  # noqa: E402
    DumpCache,
    Settings,
    new_state,
    run_locked,
)


TABLE = "public.iot_portal_tb_usage_log_old20260930"
COLUMNS = (
    "usage_log_id, account_id, msisdn, notes, act_usage_unit, cr_time, rat_type, "
    "opposite_number, roaming_destination_id"
)

DUMP = f"""--
-- PostgreSQL database dump
--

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

COPY {TABLE} ({COLUMNS}) FROM stdin;
31438253\t8\t601169070013\t00:SUCCESS\t20519.0000000000000000\t2026-01-28 11:00:56.022\t4G\t\\N\t79
31438254\t8\t601169070014\tVOICE\t120\t2026-01-28 11:01:00\tVO\t60123456789\t87
\\.

SELECT pg_catalog.setval('public.x', 1, false);
"""


class FakeStore:
    def __init__(self, payload: bytes, etag: str = "etag-1") -> None:
        self._payload = payload
        self.etag = etag

    @property
    def size(self) -> int:
        return len(self._payload)

    def get_body(self, start: int = 0):
        return io.BytesIO(self._payload[start:])

    def get_prefix(self, length: int) -> bytes:
        return self._payload[:length]

    def download_from(self, start: int, path: Path, total: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab" if start else "wb") as handle:
            handle.write(self._payload[start:])


class FakeCollection:
    def __init__(self) -> None:
        self.docs: dict = {}
        self.operations: list = []
        self.indexes: list = []
        self.events: list = []

    def create_index(self, keys, name=None, **options):
        self.indexes.append((name, tuple(keys), options))
        self.events.append(("index", name))
        return name

    def count_documents(self, _filter) -> int:
        return len(self.docs)

    def bulk_write(self, operations, ordered=False):
        self.events.append(("write", len(operations)))
        for operation in operations:
            self.operations.append(operation)
            key = operation._filter["usage_log_id"]
            payload = operation._doc
            if "$set" in payload:
                self.docs.setdefault(key, {}).update(payload["$set"])
            elif "$setOnInsert" in payload and key not in self.docs:
                self.docs[key] = dict(payload["$setOnInsert"])


class FakeDatabase(dict):
    def list_collection_names(self):
        return list(self.keys())

    def create_collection(self, name):
        self[name] = FakeCollection()


class FakeStateCollection:
    def __init__(self) -> None:
        self.docs: dict = {}

    def find_one(self, query, _projection=None):
        return copy.deepcopy(self.docs.get(query["_id"]))

    def replace_one(self, query, document, upsert=False):
        self.docs[query["_id"]] = copy.deepcopy(document)

    def delete_one(self, query):
        self.docs.pop(query["_id"], None)


def make_settings(tmp_path, **overrides):
    config = {
        "s3": {"bucket": "bucket", "key": "dump.sql.gz"},
        "mongo": {
            "uri": "mongodb://localhost:27017",
            "database": "eastel-data",
            "collection": "usage_logs_pre_20261001",
        },
        "load": {
            "cache_dir": str(tmp_path / "cache"),
            "batch_size": 1,
            "source_table": "iot_portal_tb_usage_log_old20260930",
        },
    }
    config["load"].update(overrides)
    args = argparse.Namespace(
        mongo_db="", mongo_collection="", cache_dir="", batch_size=0, on_conflict="", allow_live_collection=False
    )
    return Settings(config, args)


ARGS = SimpleNamespace(restart=False, limit_rows=0)


def run(settings, store, cache, database, state_collection, args=ARGS):
    return run_locked(settings, store, cache, args, database, state_collection, "owner")


def test_loads_every_row_from_a_cached_dump(tmp_path):
    settings = make_settings(tmp_path)
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    database = FakeDatabase()
    state_collection = FakeStateCollection()

    assert run(settings, FakeStore(b"unused"), cache, database, state_collection) == 0

    collection = database["usage_logs_pre_20261001"]
    assert len(collection.docs) == 2
    first = collection.docs[31438253]
    assert first["derived"]["service_type"] == "DATA"
    assert first["sync_metadata"]["source_table"] == "iot_portal_tb_usage_log_old20260930"
    assert first["usage_log_id"].to_decimal() == Decimal("31438253")

    state = state_collection.docs[settings.state_key]
    assert state["status"] == "completed"
    assert state["rows_seen"] == 2
    assert state["docs_written"] == 2


def test_downloads_then_loads_when_no_cache_exists(tmp_path):
    settings = make_settings(tmp_path, stream=False)
    cache = DumpCache(settings.cache_dir)
    database = FakeDatabase()
    state_collection = FakeStateCollection()

    assert run(settings, FakeStore(gzip.compress(DUMP.encode("utf-8"))), cache, database, state_collection) == 0

    assert cache.is_complete()
    assert len(database["usage_logs_pre_20261001"].docs) == 2


def test_resumes_after_the_checkpointed_row(tmp_path):
    settings = make_settings(tmp_path)
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    store = FakeStore(b"unused")
    database = FakeDatabase()
    state_collection = FakeStateCollection()
    partial = new_state(settings, store)
    partial.update(rows_seen=1, docs_written=1, batches=1, last_id=31438253)
    state_collection.docs[settings.state_key] = partial

    assert run(settings, store, cache, database, state_collection) == 0

    collection = database["usage_logs_pre_20261001"]
    assert len(collection.operations) == 1
    assert collection.operations[0]._filter["usage_log_id"] == 31438254

    state = state_collection.docs[settings.state_key]
    assert state["rows_seen"] == 2
    assert state["docs_written"] == 2


def test_ignore_mode_uses_set_on_insert(tmp_path):
    settings = make_settings(tmp_path, on_conflict="ignore")
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    database = FakeDatabase()
    state_collection = FakeStateCollection()

    assert run(settings, FakeStore(b"unused"), cache, database, state_collection) == 0

    collection = database["usage_logs_pre_20261001"]
    assert all("$setOnInsert" in operation._doc for operation in collection.operations)
    assert len(collection.docs) == 2


def test_changed_source_object_is_refused(tmp_path):
    settings = make_settings(tmp_path)
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    database = FakeDatabase()
    state_collection = FakeStateCollection()
    stale = new_state(settings, FakeStore(gzip.compress(DUMP.encode("utf-8")), etag="other"))
    state_collection.docs[settings.state_key] = stale

    assert run(settings, FakeStore(gzip.compress(DUMP.encode("utf-8"))), cache, database, state_collection) == 2


def test_restart_ignores_the_stale_checkpoint(tmp_path):
    settings = make_settings(tmp_path)
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    database = FakeDatabase()
    state_collection = FakeStateCollection()
    stale = new_state(settings, FakeStore(gzip.compress(DUMP.encode("utf-8")), etag="other"))
    state_collection.docs[settings.state_key] = stale

    restart = SimpleNamespace(restart=True, limit_rows=0)
    assert run(settings, FakeStore(gzip.compress(DUMP.encode("utf-8"))), cache, database, state_collection, restart) == 0
    assert len(database["usage_logs_pre_20261001"].docs) == 2


def test_reporting_indexes_are_built_after_the_load(tmp_path):
    settings = make_settings(tmp_path)
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    database = FakeDatabase()
    assert run(settings, FakeStore(b"unused"), cache, database, FakeStateCollection()) == 0

    names = [name for name, _keys, _options in database["usage_logs_pre_20261001"].indexes]
    assert "uq_usage_log_id" in names
    assert "ix_rat_type_usage_start_time" in names


def test_unique_index_exists_before_the_first_write(tmp_path):
    """Without the upsert key every write is a collection scan, so the load is
    quadratic. The unique index must be created before the first bulk write."""
    settings = make_settings(tmp_path)
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    database = FakeDatabase()
    assert run(settings, FakeStore(b"unused"), cache, database, FakeStateCollection()) == 0

    events = database["usage_logs_pre_20261001"].events
    first_write = next(index for index, event in enumerate(events) if event[0] == "write")
    unique_index = next(
        index for index, event in enumerate(events) if event == ("index", "uq_usage_log_id")
    )
    assert unique_index < first_write


def test_unique_index_is_the_only_one_created_before_the_load(tmp_path):
    """The 8 reporting indexes are deferred so inserts do not maintain them."""
    settings = make_settings(tmp_path)
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    database = FakeDatabase()
    assert run(settings, FakeStore(b"unused"), cache, database, FakeStateCollection()) == 0

    events = database["usage_logs_pre_20261001"].events
    first_write = next(index for index, event in enumerate(events) if event[0] == "write")
    before = [event[1] for event in events[:first_write] if event[0] == "index"]
    assert before == ["uq_usage_log_id"]


def test_before_mode_creates_every_index_up_front(tmp_path):
    settings = make_settings(tmp_path, indexes_after_load="before")
    cache = DumpCache(settings.cache_dir)
    cache.directory.mkdir(parents=True)
    cache.local_path.write_bytes(gzip.compress(DUMP.encode("utf-8")))

    database = FakeDatabase()
    assert run(settings, FakeStore(b"unused"), cache, database, FakeStateCollection()) == 0

    events = database["usage_logs_pre_20261001"].events
    first_write = next(index for index, event in enumerate(events) if event[0] == "write")
    before = [event[1] for event in events[:first_write] if event[0] == "index"]
    assert len(before) == 9


def test_unknown_index_mode_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="indexes_after_load"):
        make_settings(tmp_path, indexes_after_load="sometimes")
