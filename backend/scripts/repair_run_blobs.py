"""Make each stored run blob match its run file.

A repeat upload of a run used to overwrite the stored blob while the run
file kept the first upload. This walks run_blobs in _id order and, where a
blob differs from its run file, copies the old blob into run_blob_conflicts
and replaces it with the file's contents. Blobs without a readable run file
are left alone. Dry run by default, and a dry run stops after 2000 blobs
unless --limit says otherwise. Safe to stop and run again: the last line
printed names the run to continue after.

    python -m scripts.repair_run_blobs
    python -m scripts.repair_run_blobs --apply
    python -m scripts.repair_run_blobs --apply --after 3f2a9c0000000000
"""

import argparse
import json
import time
from collections import Counter
from datetime import datetime, timezone

DRY_RUN_LIMIT = 2000


def differing_keys(blob, file_data) -> list[str]:
    """Top-level keys whose values differ between a blob and its run file."""
    if not isinstance(blob, dict) or not isinstance(file_data, dict):
        return [] if blob == file_data else ["<whole>"]
    return sorted(
        key
        for key in set(blob) | set(file_data)
        if blob.get(key, ...) != file_data.get(key, ...)
    )


def read_run_file(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def repair(
    apply: bool = False,
    after: str = "",
    limit: int | None = None,
    batch: int = 200,
    pause: float = 0.5,
    report_every: int = 25,
    out=print,
) -> dict:
    from app.services import runs_db_mongo

    blobs = runs_db_mongo._blob_collection()
    conflicts = blobs.database["run_blob_conflicts"]
    runs_dir = runs_db_mongo._data_dir / "runs"
    if limit is None and not apply:
        limit = DRY_RUN_LIMIT
    totals: Counter = Counter()
    keys: Counter = Counter()
    batches = 0

    def report() -> None:
        out(
            f"seen={totals['seen']} same={totals['same']} "
            f"differ={totals['differ']} no_file={totals['no_file']} "
            f"keys={dict(keys.most_common(8))} continue with --after {after}"
        )

    try:
        while limit is None or totals["seen"] < limit:
            size = batch if limit is None else min(batch, limit - totals["seen"])
            query = {"_id": {"$gt": after}} if after else {}
            docs = list(blobs.find(query).sort("_id", 1).limit(size))
            if not docs:
                break
            for doc in docs:
                run_hash = doc["_id"]
                file_data = read_run_file(runs_dir / f"{run_hash}.json")
                if file_data is None:
                    totals["no_file"] += 1
                    continue
                changed = differing_keys(doc.get("blob"), file_data)
                if not changed:
                    totals["same"] += 1
                    continue
                totals["differ"] += 1
                keys.update(changed)
                out(f"differ {run_hash}: {','.join(changed[:6])}")
                if apply:
                    now = datetime.now(timezone.utc)
                    conflicts.replace_one(
                        {"_id": run_hash}, {**doc, "replaced_at": now}, upsert=True
                    )
                    blobs.update_one(
                        {"_id": run_hash},
                        {"$set": {"blob": file_data, "updated_at": now}},
                    )
            totals["seen"] += len(docs)
            after = docs[-1]["_id"]
            batches += 1
            if batches % report_every == 0:
                report()
            if pause:
                time.sleep(pause)
    except KeyboardInterrupt:
        out("stopped")
    report()
    return dict(totals)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--after", default="")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch", type=int, default=200)
    parser.add_argument("--pause", type=float, default=0.5)
    args = parser.parse_args()
    if not args.apply:
        print("dry run, nothing is written")
    repair(
        apply=args.apply,
        after=args.after,
        limit=args.limit,
        batch=args.batch,
        pause=args.pause,
    )


if __name__ == "__main__":
    main()
