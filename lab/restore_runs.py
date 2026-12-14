"""Rebuild runs from the R2 run archive that archive_runs.py keeps.

Run inside the backend image with MONGO_URL pointing at the Mongo to fill
and the LAKE_R2_* token in the env:

    python /lab/restore_runs.py download /restore
    python /lab/restore_runs.py meta /restore/meta/<date>
    python /lab/restore_runs.py runs /restore [--limit N] [--dry-run]

Order matters: restore the collection dump (users first of all) before the
runs, so restored runs link back to their accounts.

`runs` replays every archived run through submit_run, oldest first, so the
run docs, blobs and run files come back the way an upload makes them. A run
that appears on several pages is restored from its last copy, runs noted in
deleted.jsonl.gz are left out, and a run whose doc already exists is
skipped, so the command can be rerun after an interruption. Each restored
doc then gets its archived owner and hidden flag back.
"""

import gzip
import json
import pathlib
import sys

sys.path.insert(0, "/lab")
sys.path.insert(0, "/app")

PREFIX = "archive/"


def download(dest: pathlib.Path, client=None) -> int:
    import publish_lake

    client = client or publish_lake._client()
    bucket = publish_lake._bucket()
    n = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=PREFIX):
        for obj in page.get("Contents") or []:
            path = dest / obj["Key"][len(PREFIX) :]
            if path.exists() and path.stat().st_size == obj["Size"]:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            client.download_file(bucket, obj["Key"], str(path))
            n += 1
    return n


def restore_meta(folder: pathlib.Path, db) -> dict:
    """Insert each dumped collection into the database, only where that
    collection is empty, so a live collection is never doubled up."""
    from bson import json_util

    out: dict[str, int | str] = {}
    for path in sorted(folder.glob("*.jsonl.gz")):
        name = path.name[: -len(".jsonl.gz")]
        if db[name].estimated_document_count():
            out[name] = "skipped: not empty"
            continue
        batch: list = []
        n = 0
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                batch.append(json_util.loads(line))
                if len(batch) >= 500:
                    db[name].insert_many(batch, ordered=False)
                    n += len(batch)
                    batch = []
        if batch:
            db[name].insert_many(batch, ordered=False)
            n += len(batch)
        out[name] = n
    return out


def deleted_hashes(root: pathlib.Path) -> set[str]:
    path = root / "deleted.jsonl.gz"
    if not path.exists():
        return set()
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return {json.loads(line)["run_hash"] for line in f if line.strip()}


def _pages(root: pathlib.Path) -> list[pathlib.Path]:
    return sorted((root / "runs").glob("[0-9]*.jsonl.gz"))


def last_copies(root: pathlib.Path) -> dict[str, tuple[int, int]]:
    """run hash -> (page index, line index) of its last archived copy."""
    import archive_runs

    last: dict[str, tuple[int, int]] = {}
    for p, path in enumerate(_pages(root)):
        for i, run_hash in enumerate(archive_runs.page_hashes(path)):
            last[run_hash] = (p, i)
    return last


def archived_runs(root: pathlib.Path):
    """(run_hash, blob, meta) for every run to restore, oldest page first."""
    deleted = deleted_hashes(root)
    last = last_copies(root)
    for p, path in enumerate(_pages(root)):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for i, line in enumerate(f):
                obj = json.loads(line)
                run_hash = obj.pop("run_hash", None)
                meta = obj.pop("_meta", None) or {}
                if not run_hash or run_hash in deleted:
                    continue
                if last.get(run_hash) != (p, i):
                    continue
                yield run_hash, obj, meta


def _owner_fields(meta: dict) -> dict:
    from bson import ObjectId

    out: dict = {}
    if meta.get("user_id"):
        try:
            out["user_id"] = ObjectId(meta["user_id"])
        except Exception:
            pass
    if meta.get("username"):
        out["username"] = meta["username"]
    if meta.get("hidden"):
        out["hidden"] = True
    return out


def restore_runs(
    root: pathlib.Path, coll=None, submit=None, limit=None, dry_run=False
) -> dict:
    if coll is None or submit is None:
        from app.services import runs_db_mongo

        coll = coll or runs_db_mongo._get_collection()
        submit = submit or runs_db_mongo.submit_run
    counts = {"restored": 0, "existing": 0, "failed": 0, "rehashed": 0}
    for run_hash, blob, meta in archived_runs(root):
        if limit is not None and counts["restored"] >= limit:
            break
        if coll.count_documents({"_id": run_hash}, limit=1):
            counts["existing"] += 1
            continue
        if dry_run:
            counts["restored"] += 1
            continue
        result = submit(blob, username=meta.get("username"), verified=False)
        if not (result.get("success") or result.get("duplicate")):
            counts["failed"] += 1
            continue
        if not coll.count_documents({"_id": run_hash}, limit=1):
            counts["rehashed"] += 1
            continue
        fields = _owner_fields(meta)
        if fields:
            coll.update_one({"_id": run_hash}, {"$set": fields})
        counts["restored"] += 1
        if counts["restored"] % 10_000 == 0:
            print(f"restore: {json.dumps(counts)}", flush=True)
    return counts


def main(argv: list[str]) -> None:
    if len(argv) < 3 or argv[1] not in ("download", "meta", "runs"):
        print(__doc__)
        sys.exit(2)
    target = pathlib.Path(argv[2])
    if argv[1] == "download":
        print(f"restore: {download(target):,} files downloaded", flush=True)
        return
    if argv[1] == "meta":
        from app.services.runs_db_mongo import _get_collection

        out = restore_meta(target, _get_collection().database)
        print(f"restore: {json.dumps(out)}", flush=True)
        return
    limit = None
    if "--limit" in argv:
        limit = int(argv[argv.index("--limit") + 1])
    out = restore_runs(target, limit=limit, dry_run="--dry-run" in argv)
    print(f"restore: {json.dumps(out)}", flush=True)


if __name__ == "__main__":
    main(sys.argv)
