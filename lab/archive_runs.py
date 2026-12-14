"""Keep every submitted run in R2 so the site can be rebuilt without the box.

Runs on the publisher (ingest) box at the end of each ingest cycle, with the
same bucket-scoped LAKE_R2_* token as publish_lake. Layout in the bucket:

    archive/runs/NNNNN.jsonl.gz       the extract's staging pages: every run
                                      blob plus its _meta, uploaded once each
    archive/deleted.jsonl.gz          runs deleted for good on the site;
                                      restore_runs.py skips them
    archive/state/*.jsonl.gz          the current hidden / username / owner
                                      of every run (the extract's sidecars)
    archive/meta/<date>/<name>.jsonl.gz
                                      weekly dump of the other Mongo
                                      collections (users, claims, settings)

Staging pages are append-only: a page below state.json's page_next is
final. publish_lake only ever prunes under gen/, so nothing here expires.

    python /lab/archive_runs.py            upload what is new
    python /lab/archive_runs.py --meta     force the collection dump now
    python /lab/archive_runs.py --backfill-deletions
                                           one time: note every archived run
                                           that is no longer in Mongo
"""

import datetime
import gzip
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, "/lab")
sys.path.insert(0, "/app")

LAKE = pathlib.Path(os.environ.get("LAKE_DIR", "/lake"))
PREFIX = "archive/"
META_EVERY_DAYS = 7
META_KEEP = 4
META_SKIP = frozenset({"run_blobs", "runs"})
MAX_BACKFILL_SHARE = 0.05
META_MAX_BYTES = int(os.environ.get("ARCHIVE_META_MAX_MB", "2048")) * 1024 * 1024
SIDECARS = (
    "excluded_current.jsonl.gz",
    "run_scalars_current.jsonl.gz",
    "competitive_current.jsonl.gz",
)


def _remote_sizes(client, bucket: str, prefix: str) -> dict[str, int]:
    out: dict[str, int] = {}
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents") or []:
            out[obj["Key"]] = obj["Size"]
    return out


def final_pages(staging: pathlib.Path) -> list[pathlib.Path]:
    """Pages the extract will never write again: every numbered page below
    state.json's page_next. Without a state file nothing is final."""
    try:
        page_next = int(json.loads((staging / "state.json").read_text())["page_next"])
    except (OSError, ValueError, KeyError):
        return []
    pages = []
    for path in sorted(staging.glob("[0-9]*.jsonl.gz")):
        try:
            number = int(path.name.split(".")[0])
        except ValueError:
            continue
        if number < page_next:
            pages.append(path)
    return pages


def upload_pages(client, bucket: str, staging: pathlib.Path) -> dict:
    remote = _remote_sizes(client, bucket, f"{PREFIX}runs/")
    uploaded = changed = 0
    for path in final_pages(staging):
        key = f"{PREFIX}runs/{path.name}"
        size = path.stat().st_size
        if remote.get(key) == size:
            continue
        if key in remote:
            changed += 1
            print(f"archive: {path.name} changed size since upload", flush=True)
        client.upload_file(str(path), bucket, key)
        uploaded += 1
    return {"pages_uploaded": uploaded, "pages_changed": changed}


def _write_jsonl_gz(path: pathlib.Path, rows) -> int:
    n = 0
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as out:
        for row in rows:
            out.write(row + "\n")
            n += 1
    tmp.replace(path)
    return n


def upload_deletions(client, bucket: str, db, workdir: pathlib.Path) -> int:
    from app.services.runs_db_mongo import RUN_DELETIONS

    path = workdir / "deleted.jsonl.gz"
    n = _write_jsonl_gz(
        path,
        (
            json.dumps(
                {
                    "run_hash": doc["_id"],
                    "deleted_at": doc["deleted_at"].isoformat()
                    if hasattr(doc.get("deleted_at"), "isoformat")
                    else doc.get("deleted_at"),
                    "source": doc.get("source"),
                }
            )
            for doc in db[RUN_DELETIONS].find({}).sort("_id", 1)
        ),
    )
    client.upload_file(str(path), bucket, f"{PREFIX}deleted.jsonl.gz")
    return n


def page_hashes(path: pathlib.Path):
    """Run hashes of one staging page. The extract writes run_hash and then
    _meta last on every line, so the last run_hash key is the run's."""
    marker = '"run_hash":"'
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            i = line.rfind(marker)
            if i < 0:
                continue
            start = i + len(marker)
            end = line.find('"', start)
            if end > start:
                yield line[start:end]


def backfill_deletions(db, staging: pathlib.Path) -> int:
    from app.services.runs_db_mongo import RUN_DELETIONS, record_run_deletion

    live = {doc["_id"] for doc in db["runs"].find({}, {"_id": 1}).hint("_id_")}
    known = {doc["_id"] for doc in db[RUN_DELETIONS].find({}, {"_id": 1})}
    total = 0
    missing: set[str] = set()
    for path in final_pages(staging):
        for run_hash in page_hashes(path):
            total += 1
            if run_hash not in live and run_hash not in known:
                missing.add(run_hash)
    if total and len(missing) > total * MAX_BACKFILL_SHARE:
        raise RuntimeError(
            f"{len(missing):,} of {total:,} archived runs are not in Mongo; "
            "refusing to note them all as deleted"
        )
    for run_hash in sorted(missing):
        record_run_deletion(run_hash, "backfill", db)
    return len(missing)


def upload_sidecars(client, bucket: str) -> int:
    n = 0
    for name in SIDECARS:
        path = LAKE / name
        if path.exists():
            client.upload_file(str(path), bucket, f"{PREFIX}state/{name}")
            n += 1
    return n


def _meta_due(client, bucket: str, today: datetime.date) -> bool:
    try:
        body = client.get_object(Bucket=bucket, Key=f"{PREFIX}meta/latest.json")
        last = datetime.date.fromisoformat(json.loads(body["Body"].read())["date"])
    except Exception:
        return True
    return (today - last).days >= META_EVERY_DAYS


def dump_meta(client, bucket: str, db, workdir: pathlib.Path, today) -> dict:
    """Every collection except the runs and their blobs (the pages carry
    those) and any collection over ARCHIVE_META_MAX_MB, which is reported
    instead of dumped. Extended JSON keeps ObjectIds and dates exact."""
    from bson import json_util

    stamp = today.isoformat()
    counts: dict[str, int] = {}
    skipped: dict[str, int | str] = {}
    for name in sorted(db.list_collection_names()):
        if name in META_SKIP or name.startswith("system."):
            continue
        try:
            size = int(db.command("collStats", name).get("size") or 0)
        except Exception:
            size = 0
        if size > META_MAX_BYTES:
            skipped[name] = size
            continue
        path = workdir / f"{name}.jsonl.gz"
        counts[name] = _write_jsonl_gz(
            path,
            (
                json_util.dumps(doc, json_options=json_util.CANONICAL_JSON_OPTIONS)
                for doc in db[name].find({}).batch_size(500)
            ),
        )
        client.upload_file(str(path), bucket, f"{PREFIX}meta/{stamp}/{name}.jsonl.gz")
        path.unlink()
    client.put_object(
        Bucket=bucket,
        Key=f"{PREFIX}meta/latest.json",
        Body=json.dumps(
            {"date": stamp, "collections": counts, "skipped": skipped}, indent=1
        ).encode(),
        ContentType="application/json",
    )
    pruned = _prune_meta(client, bucket)
    return {"collections": counts, "skipped": skipped, "pruned": pruned}


def _prune_meta(client, bucket: str) -> int:
    keys = _remote_sizes(client, bucket, f"{PREFIX}meta/")
    dates = sorted({k.split("/")[2] for k in keys if k.count("/") >= 3}, reverse=True)
    doomed = [
        {"Key": k}
        for k in keys
        if k.count("/") >= 3 and k.split("/")[2] not in set(dates[:META_KEEP])
    ]
    for i in range(0, len(doomed), 1000):
        client.delete_objects(Bucket=bucket, Delete={"Objects": doomed[i : i + 1000]})
    return len(doomed)


def run(force_meta: bool = False, client=None, db=None) -> dict:
    import publish_lake

    t0 = time.time()
    client = client or publish_lake._client()
    bucket = publish_lake._bucket()
    if db is None:
        from app.services.runs_db_mongo import _get_collection

        db = _get_collection().database
    workdir = LAKE / "archive_tmp"
    workdir.mkdir(parents=True, exist_ok=True)
    out: dict = upload_pages(client, bucket, LAKE / "staging")
    out["deleted"] = upload_deletions(client, bucket, db, workdir)
    out["sidecars"] = upload_sidecars(client, bucket)
    today = datetime.datetime.now(datetime.timezone.utc).date()
    if force_meta or _meta_due(client, bucket, today):
        out["meta"] = dump_meta(client, bucket, db, workdir, today)
    out["seconds"] = round(time.time() - t0, 1)
    print(f"archive: {json.dumps(out)}", flush=True)
    return out


if __name__ == "__main__":
    try:
        if "--backfill-deletions" in sys.argv:
            from app.services.runs_db_mongo import _get_collection

            added = backfill_deletions(_get_collection().database, LAKE / "staging")
            print(f"archive: {added:,} deleted runs noted", flush=True)
        run(force_meta="--meta" in sys.argv)
    except Exception as e:
        print(f"archive failed: {e}", flush=True)
        sys.exit(1)
