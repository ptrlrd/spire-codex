"""Move run documents off their per-room history.

Older run documents carry the whole per-room history, which is most of
their size and is also kept in run_blobs and in the run file. This walks
the runs in _id order and, for each one, stores the small digest the site
reads (boss rooms, ancient offers, shop potion offers) when it is missing.
With --strip it also removes the history, but only from a run whose blob
or run file exists, and never from a run whose sampled blob history
differs from the document's. Dry run by default, and a dry run stops after
2000 runs unless --limit says otherwise. Safe to stop and run again: the
last line printed names the run to continue after.

    python -m scripts.slim_run_docs
    python -m scripts.slim_run_docs --apply
    python -m scripts.slim_run_docs --apply --strip
    python -m scripts.slim_run_docs --apply --strip --after 3f2a9c0000000000
"""

import argparse
import time
from collections import Counter

DIGEST = ("boss_rooms", "ancient_choices", "shop_potions")
HISTORY = "map_point_history"
FIELDS = {HISTORY: 1, **{key: 1 for key in DIGEST}}
DRY_RUN_LIMIT = 2000
UNCHECKED = object()


def plan(doc, digest, strip, backed_up, fallback=None, blob_history=UNCHECKED):
    """The update for one run document and what was decided about it."""
    update: dict = {}
    outcomes: list[str] = []
    has_history = HISTORY in doc
    if any(key not in doc for key in DIGEST):
        source = doc.get(HISTORY) if has_history else fallback
        if not has_history and fallback is None:
            outcomes.append("no_source")
        update["$set"] = {
            key: value for key, value in digest(source).items() if key not in doc
        }
        outcomes.append("digest")
    if not has_history:
        return update, outcomes
    if blob_history is not UNCHECKED and blob_history != doc.get(HISTORY):
        outcomes.append("mismatch")
        return update, outcomes
    if not backed_up:
        outcomes.append("no_backup")
        return update, outcomes
    if strip:
        update["$unset"] = {HISTORY: ""}
        outcomes.append("strip")
    return update, outcomes


def slim(
    apply: bool = False,
    strip: bool = False,
    after: str = "",
    limit: int | None = None,
    batch: int = 200,
    pause: float = 0.5,
    verify_every: int = 50,
    report_every: int = 25,
    out=print,
) -> dict:
    from pymongo import UpdateOne

    from app.services import runs_db_mongo

    coll = runs_db_mongo._get_collection()
    blobs = runs_db_mongo._blob_collection()
    runs_dir = runs_db_mongo._data_dir / "runs"
    if limit is None and not apply:
        limit = DRY_RUN_LIMIT
    totals: Counter = Counter()
    batches = 0

    def report() -> None:
        out(
            f"seen={totals['seen']} digest={totals['digest']} "
            f"strip={totals['strip']} no_backup={totals['no_backup']} "
            f"mismatch={totals['mismatch']} no_source={totals['no_source']} "
            f"continue with --after {after}"
        )

    try:
        while limit is None or totals["seen"] < limit:
            size = batch if limit is None else min(batch, limit - totals["seen"])
            query = {"_id": {"$gt": after}} if after else {}
            docs = list(coll.find(query, FIELDS).sort("_id", 1).limit(size))
            if not docs:
                break
            ids = [doc["_id"] for doc in docs]
            have_blob = {
                row["_id"] for row in blobs.find({"_id": {"$in": ids}}, {"_id": 1})
            }
            sampled = {
                doc["_id"]
                for index, doc in enumerate(docs, totals["seen"])
                if verify_every and index % verify_every == 0 and HISTORY in doc
            }
            lookups = sampled | {
                doc["_id"]
                for doc in docs
                if HISTORY not in doc and any(key not in doc for key in DIGEST)
            }
            stored = runs_db_mongo.run_histories(sorted(lookups)) if lookups else {}
            ops = []
            for doc in docs:
                run_hash = doc["_id"]
                backed_up = (
                    run_hash in have_blob or (runs_dir / f"{run_hash}.json").exists()
                )
                checked = UNCHECKED
                if run_hash in sampled and run_hash in stored:
                    checked = stored[run_hash]
                update, outcomes = plan(
                    doc,
                    runs_db_mongo.history_digest,
                    strip,
                    backed_up,
                    fallback=stored.get(run_hash),
                    blob_history=checked,
                )
                totals.update(outcomes)
                if "mismatch" in outcomes:
                    out(f"mismatch {run_hash}: blob history differs, history kept")
                if update:
                    ops.append(UpdateOne({"_id": run_hash}, update))
            if apply and ops:
                coll.bulk_write(ops, ordered=False)
            totals["seen"] += len(docs)
            after = ids[-1]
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
    parser.add_argument("--strip", action="store_true")
    parser.add_argument("--after", default="")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--batch", type=int, default=200)
    parser.add_argument("--pause", type=float, default=0.5)
    parser.add_argument("--verify-every", type=int, default=50)
    args = parser.parse_args()
    if not args.apply:
        print("dry run, nothing is written")
    slim(
        apply=args.apply,
        strip=args.strip,
        after=args.after,
        limit=args.limit,
        batch=args.batch,
        pause=args.pause,
        verify_every=args.verify_every,
    )


if __name__ == "__main__":
    main()
