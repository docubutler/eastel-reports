# s3-usage-backup-to-mongo

Loads the `pg_dump` backup of a rolled-over usage table from S3 into its own
MongoDB collection, with the same document schema as `usage_logs`.

Built for the pre-October usage data archived as:

```bash
pg_dump -h <host> -U anchor_readonly -d anchor_iot \
        -t public.iot_portal_tb_usage_log_old20260930 \
  | gzip | aws s3 cp - s3://anchor-prod-ap-southeast-5/iot_portal_tb_usage_log.sql.gz
```

That is **plain-text SQL**, not the repo's split-CSV export: a `CREATE TABLE`
block (which supplies the column names and types) followed by a
`COPY ... FROM stdin;` block holding the rows. The loader reads the types from the
dump, so nothing about the table is hardcoded.

## Run

```powershell
pip install -r requirements.txt
Copy-Item config-sample.yml config.yml     # then fill in mongo.uri
```

1. **Inspect** — header, columns, types and three sample documents. No writes,
   and it works from the local cache when one exists.

   ```powershell
   py .\load_usage_dump_to_mongo.py --inspect
   ```

2. **Load.**

   ```powershell
   py .\load_usage_dump_to_mongo.py
   ```

3. **Check.**

   ```powershell
   py .\load_usage_dump_to_mongo.py --status
   py .\load_usage_dump_to_mongo.py --verify
   ```

Other options: `--dry-run` (parse and count, write nothing), `--limit-rows N`,
`--restart`, `--batch-size`, `--on-conflict`, `--mongo-collection`,
`--cache-dir`, `--allow-live-collection`.

## Reading the throughput log

Every batch reports where its time went:

```
rows 286,000 | documents 286,000 (+10,000) | 912 docs/s | batch 11.2s = parse 1.9s + build 2.6s + write 6.7s | last id 185500001
```

- **parse** — reading the dump and converting the fields (same work as `--dry-run`)
- **build** — `transform_row` plus constructing the 10,000 upsert statements
- **write** — BSON encoding, the round trip, and the server doing the upserts

`write` includes encoding, so treat it as "everything after the documents are
built". `--dry-run` measures `parse` alone, which is the quickest way to tell
whether a slow load is Python or MongoDB: if `parse` is a small share of `batch`
and `write` dominates, the bottleneck is Mongo (or the network to it), not the
parser. The closing summary prints the same split as percentages.

A startup line reports the Mongo topology and write concern, since a sharded
cluster or `w: majority` changes what throughput to expect.

## How the load stays resumable

Three independent layers, so a failure costs seconds rather than the run:

| Layer | What it protects | After a crash |
|---|---|---|
| Download into `source.sql.gz.part`, continuing with an HTTP `Range` request | the 6 GB transfer | resumes at the last received byte |
| The finished `.part` is kept as `source.sql.gz` | all future reads | later runs are local, no network |
| A checkpoint in Mongo after every batch (`rows_seen`, `docs_written`) | the load progress | skips those rows and continues |

Re-playing a batch is harmless: every write is an upsert on the unique
`usage_log_id` index, so sending the same row twice produces one document.

Because a gzip stream cannot be seeked, a run that resumes re-reads the local file
from the start and counts lines until the checkpoint. That is a fast line loop —
no type conversion, no transform, no Mongo traffic — so it costs seconds per GB,
not a re-download.

The first run streams and loads at the same time (`load.stream: true`), while the
same bytes are written to the cache (`load.tee: true`). Set `tee: false` for a
pure stream with no local copy — retries then need the full download again. Set
`stream: false` to download completely before loading.

## Progress and state

`usage_s3_load_state`, one document per `s3://bucket/key -> db.collection`:

```
rows_seen       rows read from the dump (the resume cursor)
docs_written    documents sent to Mongo (distinct ids)
batches         committed batches
last_id         last usage_log_id written
status          running | completed
source.etag     the object this progress belongs to
```

If the source object is replaced, the stored `etag`/`size` no longer match and the
loader refuses to resume until `--restart` — that is deliberate, because a
different object means different rows.

A lock document (`lock::<state key>`) prevents two loaders from writing at once.
It expires after `load.lock_timeout_seconds`, so a killed run does not block the
next one forever.

## Upsert behaviour

`load.on_conflict`:

- `update` (default) — `$set` the whole document, so an existing
  `usage_log_id` is overwritten.
- `ignore` — `$setOnInsert`, so an existing document is left untouched.

The target collection is created if it does not exist. The unique
`uq_usage_log_id` index is created **before** loading — upserts depend on it, and
without it every upsert scans the whole collection, which makes load time grow
quadratically. The remaining reporting indexes are built after the load finishes
(`load.indexes_after_load: after`), which is much faster than maintaining them
during the insert. Set it to `before` to create all indexes up front, or `none` to
skip the reporting indexes entirely.

## Document shape

Rows are converted exactly as `psycopg` would: `numeric` -> `Decimal` ->
`Decimal128`, integers -> `int`, `timestamp` -> BSON date, NULL -> missing/null.
`usage_document.transform_row` then adds the `derived` block and `sync_metadata`,
the same function the live sync uses, so the loaded documents are interchangeable
with `usage_logs` ones. `sync_metadata.source_table` comes from `load.source_table`
(default: the table name in the dump, `iot_portal_tb_usage_log_old20260930`).

## Verified production run

The pre-October usage table was loaded into `eastel-data.usage_logs_pre_20261001`
on 2–3 December 2026.

| | |
|---|---|
| Source | `s3://anchor-prod-ap-southeast-5/iot_portal_tb_usage_log._old20260930_bk.sql.gz` (15.6 GiB gzipped, 60 columns) |
| Target | `eastel-data.usage_logs_pre_20261001` |
| Rows in dump | 124,907,541 |
| Documents sent | 124,907,541 (61,069 batches) |
| `--verify` | `MATCH` — documents in collection: 124,907,541 |
| Archive coverage | latest `usage_start_time` = **2026-09-30 23:53:40.115** ; no document dated 2026-10-01 or later |
| Load time | ~36 h at ~790 docs/s (~2,000-doc batches) |
| Reporting index build | ~12 h 20 min (the 8 query indexes, after the load) |

Things that run cost time, recorded so the next load can be planned:

- **The unique index must exist before the first write.** With
  `indexes_after_load: after` the loader created no index before writing, so every
  upsert was a collection scan: throughput fell 521 → 374 → 301 docs/s as the
  collection grew. Fixed — the unique key is now always created up front.
- **Batch size is not the lever.** 2,000 and 10,000-document batches both ran at
  ~900 docs/s on this cluster, so the cost is per document.
- **The write phase dominates** (60 % write, 20 % build, 16 % parse), and the
  cluster is remote (~100 ms ping, Atlas `ap-southeast-*` is not where the EC2 box
  runs). Adding `&compressors=zlib` to the URI helped ~13 %, so the link was not
  the limit — the Atlas tier was.
- **Random access grows expensive as the collection grows.** The dump is not
  ordered by `usage_log_id`, so each upsert seeks randomly in an index that no
  longer fits in the cluster cache. Per-document write cost went from 0.65 ms at
  3.7M documents to 18.5 ms at 94M. A future load at this size should use plain
  inserts with a sequential `_id` and build the unique index afterwards.

## Things to know

- **Reports query `usage_logs` by name.** They will not see the new collection
  until they use `$unionWith`, or you create a view:

  ```js
  db.createView("usage_logs_all", "usage_logs", [
    { $unionWith: { coll: "usage_logs_pre_20261001" } }
  ])
  ```

- **Renaming the collection later** is a config change plus a re-load, or a
  server-side `db.usage_logs_pre_20261001.renameCollection("<new name>")`.
  The checkpoint includes the collection name, so a new name starts a fresh load.
- **Writes into `usage_logs` are refused** unless `--allow-live-collection` is
  passed.
- **Dumps made with `--inserts`** (no `COPY` block) are rejected rather than
  guessed at, and the custom/archive format (`PGDMP`, i.e. `pg_dump -Fc`) is
  rejected too — this loader only reads plain-text dumps.
- **Load speed** is bounded by Mongo write throughput: a few thousand documents
  per second, so account for a multi-hour run on hundreds of millions of rows.
- **Read the cache before deleting it.** Without `source.sql.gz`, a re-run has to
  download the object again.

## Tests

```powershell
python -m pytest tests -q
```

They cover COPY escaping and NULL handling, type coercion, the derived block
matching the live schema, resume-from-checkpoint, `ignore` mode, and the refusal
paths (changed object, `--inserts` dump, truncated COPY block).
