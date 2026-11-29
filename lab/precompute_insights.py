"""Compute and durably store profile insights for every account with
claimed runs, most recently active first.

Runs in its own container (the backend image, same env the ingest uses), so
the walk gets a whole process instead of a thread inside a serving worker —
the in-worker walk died to deploys, memory pressure, and worker churn all
day on 2026-08-27; this environment completed the same walk in minutes.
Results land in the durable user_insights store, where serving already
reads them (Redis re-warms from the store on view, submit/claim
invalidation keeps them fresh). Does NOT take the ingest lock: it only
reads Mongo and writes the store, so it can run beside a cycle.

Skip-if-current makes reruns cheap: only accounts whose newest run
postdates their stored payload are re-walked, so the ingest cycle calls
refresh_profiles() as a stage and each cycle touches just that window's
active uploaders. (A claim of OLD runs doesn't bump the newest-run
timestamp — the submit/claim invalidation path covers that case when the
owner next views their profile.)

Standalone (full hydration or manual refresh):

    docker compose -f docker-compose.prod.yml run -T --rm --entrypoint python lake-ingest /lab/precompute_insights.py
"""

import os
import pathlib
import sys
import time

sys.path.insert(0, "/app")

LAKE = pathlib.Path(os.environ.get("LAKE_DIR", "/lake"))


def accounts_from_lake(lake: pathlib.Path | None = None) -> list[dict] | None:
    """Every account with claimed runs, newest run first, from the lake's
    doc-scalar sidecar. None when the lake has no account column yet."""
    import duckdb

    lake = lake or LAKE

    scalars = lake / "run_scalars.parquet"
    runs = lake / "runs.parquet"
    if not scalars.exists() or not runs.exists():
        return None
    con = duckdb.connect()
    try:
        cols = {
            r[0]
            for r in con.execute(
                f"DESCRIBE SELECT * FROM read_parquet('{scalars}')"
            ).fetchall()
        }
        if "user_id" not in cols:
            return None
        rows = con.execute(
            f"""
            SELECT s.user_id, max(r.submitted_at), count(*), max(s.username)
            FROM read_parquet('{scalars}') s
            JOIN read_parquet('{runs}') r USING (run_hash)
            WHERE s.user_id IS NOT NULL AND s.user_id <> ''
            GROUP BY 1 ORDER BY 2 DESC NULLS LAST
            """
        ).fetchall()
    finally:
        con.close()
    return [
        {"_id": u, "last": last, "n": n, "username": name} for u, last, n, name in rows
    ]


def accounts_from_mongo(coll) -> list[dict]:
    return list(
        coll.aggregate(
            [
                {"$match": {"user_id": {"$ne": None}}},
                {
                    "$group": {
                        "_id": "$user_id",
                        "last": {"$max": "$submitted_at"},
                        "n": {"$sum": 1},
                        "username": {"$max": "$username"},
                    }
                },
                {"$sort": {"last": -1}},
            ],
            allowDiskUse=True,
        )
    )


def refresh_profiles() -> tuple[int, int, int]:
    """Walk every account whose newest run postdates its stored payload and
    store the refreshed slices. Returns (stored, already_current, failed)."""
    from fastapi.encoders import jsonable_encoder

    from app.services import runs_db_mongo as rdm
    from app.services import user_insights as ui

    coll = rdm._get_collection()

    # The per-account killer: _percentiles needs the site-wide winrate
    # ranking, whose Redis cache lives 5 minutes while a cold account took
    # ~6 — so every account missed the cache and repaid a full aggregation
    # (~340s flat, measured 2026-08-27). The ranking barely moves during
    # this pass: build it once and pin it for the whole run.
    ranking = rdm.get_user_winrates() or {}
    rdm.get_user_winrates = lambda: ranking
    print(f"winrate ranking pinned: {len(ranking)} players", flush=True)
    users = None
    try:
        users = accounts_from_lake()
    except Exception as e:
        print(f"lake account list failed: {type(e).__name__}: {e}", flush=True)
    source = "lake"
    if users is None:
        users, source = accounts_from_mongo(coll), "mongo"
    print(f"{len(users)} accounts with claimed runs ({source})", flush=True)
    done = failed = skipped = 0
    t0 = time.time()
    for u in users:
        uid = str(u["_id"])
        try:
            doc = ui._insights_coll().find_one({"_id": f"{uid}:"}, {"updated_at": 1})
            stored_at = (doc or {}).get("updated_at")
            if stored_at is not None and u.get("last") is not None:
                if stored_at.replace(tzinfo=None) >= u["last"]:
                    skipped += 1
                    continue
            t = time.time()
            slices = ui._compute_insights_all_slices(uid, u.get("username"))
            for suffix, payload in slices.items():
                ui._store_payload(f"{uid}{suffix}", jsonable_encoder(payload))
            done += 1
            print(
                f"stored {u.get('username') or uid} runs={u['n']} "
                f"slices={len(slices)} in {time.time() - t:.0f}s "
                f"[{done + failed}/{len(users)}]",
                flush=True,
            )
        except Exception as e:
            failed += 1
            print(f"FAILED {uid}: {type(e).__name__}: {e}", flush=True)
    print(
        f"done: {done} stored, {skipped} already current, {failed} failed "
        f"in {(time.time() - t0) / 60:.1f} min",
        flush=True,
    )
    return (done, skipped, failed)


def main() -> None:
    refresh_profiles()


if __name__ == "__main__":
    main()
