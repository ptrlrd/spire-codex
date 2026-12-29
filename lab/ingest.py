"""Lake ingest cycle: incremental extract, rebuild the parquet lake, run the
stages, publish.

Runs to completion for host cron, using the backend image (pymongo for the extract,
the pinned duckdb for the build). A full cycle runs every stage; a light cycle
(--light) runs only LIGHT_STAGES and leaves the other artifacts as the last full
cycle built them.

    docker compose -f docker-compose.prod.yml run --rm lake-ingest
    docker compose -f docker-compose.prod.yml run --rm lake-ingest --light
"""

import argparse
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, "/lab")
sys.path.insert(0, "/app")

import extract

LAKE = pathlib.Path("/lake")


def _utc(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


_METRICS = "ingest_metrics.jsonl"
_STATE = "change_state.json"

# What a light cycle runs, after the extract and the parquet build every cycle
# does. Every other stage is daily work and only runs in a full cycle.
LIGHT_STAGES = frozenset(
    {
        "leaderboard_summary",
        "community_payload",
        "stats_core",
        "profiles",
        "player_stats",
        "user_winrates",
        "competitive_store",
    }
)


def _append_metric(record: dict) -> None:
    """The one writer for the metrics file. A process killed mid-write can
    leave a torn last line with no newline; the next record starts on a
    fresh line so one torn record never corrupts the ones after it."""
    path = LAKE / _METRICS
    prefix = b""
    try:
        if path.stat().st_size > 0:
            with open(path, "rb") as f:
                f.seek(-1, 2)
                if f.read(1) != b"\n":
                    prefix = b"\n"
    except OSError:
        pass
    with open(path, "ab") as f:
        f.write(
            prefix + json.dumps(record, separators=(",", ":")).encode("utf-8") + b"\n"
        )
        f.flush()
        os.fsync(f.fileno())


def _last_metric() -> dict | None:
    """The newest record that parses; a torn tail is skipped."""
    try:
        with open(LAKE / _METRICS, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return None
    for raw in reversed(lines):
        try:
            return json.loads(raw)
        except ValueError:
            continue
    return None


def mark_cycle_started(generation_id: str, t0: float, cycle: str = "full") -> None:
    """Append a start record, and first close out a previous cycle that
    started but never wrote a completion, failure, or skip record. The
    kernel's OOM killer, a host restart, and a crash outside the guarded
    stages all leave the same evidence (a start record with nothing after
    it), so the marker says "interrupted" rather than guessing the cause."""
    prev = _last_metric()
    if prev and prev.get("started") and not prev.get("complete"):
        _append_metric(
            {
                "generation_id": prev.get("generation_id"),
                "cycle": prev.get("cycle", "full"),
                "cycle_started_at": prev.get("cycle_started_at"),
                "failed_stage": "interrupted",
                "error": "no completion record; the process was killed or the box restarted",
                "complete": False,
                "published_at": _utc(t0),
            }
        )
    _append_metric(
        {
            "generation_id": generation_id,
            "cycle": cycle,
            "cycle_started_at": _utc(t0),
            "started": True,
            "complete": False,
        }
    )


def _sidecar_digest() -> str:
    """Content hash of the mutable sidecars, ignoring gzip headers
    (they embed a timestamp, so identical content still differs on bytes)."""
    import gzip
    import hashlib

    h = hashlib.sha256()
    for name in (
        "excluded_current.jsonl.gz",
        "run_scalars_current.jsonl.gz",
        "competitive_current.jsonl.gz",
    ):
        try:
            with gzip.open(LAKE / name, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        except OSError:
            h.update(b"missing")
    return h.hexdigest()


def _read_state() -> dict:
    try:
        state = json.loads((LAKE / _STATE).read_text())
    except Exception:
        return {}
    return state if isinstance(state, dict) else {}


def _write_state(state: dict) -> None:
    tmp = LAKE / (_STATE + ".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(LAKE / _STATE)


def _source_mark() -> dict:
    """What the lake was built from: the extract cursor and the sidecars."""
    try:
        cursor = json.loads((LAKE / "staging" / "state.json").read_text())
    except Exception:
        cursor = None
    return {"cursor": cursor, "digest": _sidecar_digest()}


def _record_success(cycle: str, mark: dict, generation_id: str) -> None:
    state = _read_state()
    # A full cycle covers the light stages; the reverse is not true, so the
    # heavy stages still see runs that only light cycles have handled.
    state["light"] = mark
    if cycle == "full":
        state["full"] = mark
        state["full_ok"] = True
        state["full_generation_id"] = generation_id
    _write_state(state)


def _no_source_change(
    rows_added: int, mark: dict, generation_id: str, t0: float, cycle: str
) -> bool:
    """True when this cycle can be skipped outright: no new runs and no
    hidden/deleted/username mutations since the last successful cycle that
    ran these stages. The rebuild would reproduce the artifacts already
    serving."""
    state = _read_state()
    if rows_added or state.get(cycle) != mark:
        return False
    if cycle == "full" and not state.get("full_ok"):
        return False
    record = {
        "generation_id": generation_id,
        "cycle": cycle,
        "cycle_started_at": _utc(t0),
        "skipped": "no source change",
        "complete": True,
        "published_at": _utc(time.time()),
    }
    _append_metric(record)
    return True


def main(light: bool = False) -> None:
    cycle = "light" if light else "full"

    def _selected(name: str) -> bool:
        return not light or name in LIGHT_STAGES

    # One ingest at a time: an overlapping cron start would race the shared
    # scratch DB and double the box's memory pressure. The lock lives for
    # the process; a crashed run releases it automatically.
    import fcntl

    lock = open(LAKE / "ingest.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another ingest holds /lake/ingest.lock; exiting", flush=True)
        sys.exit(1)

    t0 = time.time()
    generation_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t0))
    print(f"generation {generation_id} starting ({cycle} cycle)", flush=True)
    mark_cycle_started(generation_id, t0, cycle)

    # Fresh scratch every cycle: a DuckDB file never returns freed pages to
    # the OS, so a persistent scratch keeps last cycle's high-water mark on
    # disk forever. Nothing outside a cycle reads it (pfloors is rebuilt per
    # ingest), and the spill dir can hold orphans from a killed run.
    import shutil

    (LAKE / "build.duckdb").unlink(missing_ok=True)
    (LAKE / "build.duckdb.wal").unlink(missing_ok=True)
    shutil.rmtree(LAKE / "tmp", ignore_errors=True)

    # Extract and the SQL build have no per-stage soft-fail like the store
    # stages below, so a crash here must still leave a metrics record and a
    # nonzero exit for cron to notice.
    try:
        extracted = extract.main() or (0, 0)
        t_extract = time.time()
        mark = _source_mark()
        if _no_source_change(extracted[0], mark, generation_id, t0, cycle):
            print(
                f"generation {generation_id} skipped: no source change since "
                "the last cycle",
                flush=True,
            )
            return

        import duckdb

        con = duckdb.connect("/lake/build.duckdb")
        # build.sql inherits THIS connection's settings (its old hard-coded
        # 1800MB/2-thread block starved the parse into ~300GB of spill).
        import os as _os

        mem = _os.environ.get("LAKE_BUILD_MEMORY", "") or "3500MB"
        con.execute(f"SET memory_limit='{mem}'")
        con.execute("SET threads=5")
        con.execute("SET temp_directory='/lake/tmp'")
        con.execute("SET preserve_insertion_order=false")
        import build_lake

        built = build_lake.build(con)
        print(
            f"build.sql: done ({built['parsed']} of {built['pages']} pages parsed in "
            f"{built['parse_seconds']:.0f}s, tables assembled in "
            f"{built['assemble_seconds']:.0f}s)",
            flush=True,
        )
    except Exception as e:
        record = {
            "generation_id": generation_id,
            "cycle": cycle,
            "cycle_started_at": _utc(t0),
            "failed_stage": "extract/build",
            "error": str(e)[:500],
            "complete": False,
            "published_at": _utc(time.time()),
        }
        _append_metric(record)
        print(f"generation {generation_id} FAILED in extract/build: {e}", flush=True)
        _archive_runs()
        sys.exit(1)
    t_build = time.time()
    # Per-stage wall clock for the manifest: total_seconds said the store
    # tail was ~6.6h of a 7.1h cycle but couldn't say which stage.
    stage_seconds: dict[str, float] = {}
    ts = time.time()

    def _mark(name: str) -> None:
        nonlocal ts
        stage_seconds[name] = round(time.time() - ts, 1)
        ts = time.time()

    from app.services import lake_stats

    # From here a full cycle overwrites the heavy artifacts one at a time.
    # Until it completes they are a partial set that must not be published.
    if not light:
        _write_state({**_read_state(), "full_ok": False})

    def _stage_memory(name: str, fn):
        """Run fn while a sampler tracks peak RSS, cgroup usage (what the
        kernel kills on), DuckDB-tracked memory, and spill. ru_maxrss is
        process-lifetime, so an early big stage would hide every later
        stage's own peak; sampling at 0.5s is what makes the per-stage
        numbers real (a cycle sat at 6.985/7GiB while DuckDB reported
        4.1GiB, 2026-09-01)."""
        import os
        import threading

        page = os.sysconf("SC_PAGE_SIZE")
        peak = {"rss": 0, "cgroup": 0, "duckdb": 0, "temp": 0, "err": ""}
        stop = threading.Event()

        def sample() -> None:
            try:
                with open("/proc/self/statm") as f:
                    peak["rss"] = max(peak["rss"], int(f.read().split()[1]) * page)
            except OSError:
                pass
            try:
                with open("/sys/fs/cgroup/memory.current") as f:
                    peak["cgroup"] = max(peak["cgroup"], int(f.read()))
            except (OSError, ValueError):
                pass

        def watch() -> None:
            import duckdb

            mon = None
            try:
                mon = duckdb.connect("/lake/build.duckdb")
                while not stop.wait(0.5):
                    sample()
                    mem, temp = mon.execute(
                        "SELECT coalesce(sum(memory_usage_bytes), 0),"
                        " coalesce(sum(temporary_storage_bytes), 0)"
                        " FROM duckdb_memory()"
                    ).fetchone()
                    peak["duckdb"] = max(peak["duckdb"], int(mem))
                    peak["temp"] = max(peak["temp"], int(temp))
            except Exception as e:
                peak["err"] = repr(e)[:120]
                while not stop.wait(0.5):
                    sample()
            finally:
                if mon is not None:
                    mon.close()

        t = threading.Thread(target=watch, name=f"mem-{name}", daemon=True)
        t.start()
        try:
            return fn()
        finally:
            stop.set()
            t.join()
            mib = 1 << 20
            print(
                f"mem {name}: rss_peak={peak['rss'] // mib}MB"
                f" duckdb_peak={peak['duckdb'] // mib}MB"
                f" cgroup_peak={peak['cgroup'] // mib}MB"
                f" spill_peak={peak['temp'] // mib}MB"
                + (f" probe_error={peak['err']}" if peak["err"] else ""),
                flush=True,
            )

    try:

        def _prepare() -> None:
            lake_stats.prepare_build_session().close()

        _stage_memory("prepare_session", _prepare)
        print("build session prepared (pfloors materialized)", flush=True)
        _mark("prepare_session")
    except Exception as e:
        # Every store stage reads the session's pfloors; without it they
        # would each fail in turn and the cycle would still reach publish.
        record = {
            "generation_id": generation_id,
            "cycle": cycle,
            "cycle_started_at": _utc(t0),
            "failed_stage": "prepare_session",
            "error": str(e)[:500],
            "complete": False,
            "published_at": _utc(time.time()),
        }
        _append_metric(record)
        print(f"generation {generation_id} FAILED in prepare_session: {e}", flush=True)
        _archive_runs()
        sys.exit(1)

    # Isolated per stage: one store OOMing must not skip the independent
    # stores after it (a charts OOM used to swallow the metric-history
    # append and report itself as "community payload build failed").
    failed_stages: dict[str, str] = {}

    def _stage(name, label, fn):
        if not _selected(name):
            return
        try:
            out = _stage_memory(name, fn)
            print(label(out) if callable(label) else label, flush=True)
            _mark(name)
        except Exception as e:
            failed_stages[name] = str(e)[:200]
            print(f"{name} failed: {e}", flush=True)

    # Imported lazily inside their stages: a module import failure here
    # would skip every stage below it.
    def _charts_blob():
        from app.services import charts_blob_lake

        return charts_blob_lake.build_charts_blob()

    def _metric_history():
        from app.services.run_entity_stats import (
            archive_entity_metric_history_from_lake,
        )

        return archive_entity_metric_history_from_lake()

    def _leaderboard_summary():
        from app.services.runs_db_mongo import refresh_leaderboard_summary

        return refresh_leaderboard_summary(build=True)

    _stage(
        "leaderboard_summary",
        lambda n: f"leaderboard summary refreshed ({n} boards)",
        _leaderboard_summary,
    )
    _stage(
        "community_payload",
        "community payload stored",
        lake_stats.build_and_store_payload,
    )
    _stage("entity_store", "entity store stored", lake_stats.build_entity_store)
    _stage(
        "encounter_store", "encounter store stored", lake_stats.build_encounter_store
    )
    _stage("entity_cube", "entity cube stored", lake_stats.build_entity_cube)
    _stage(
        "deep_tables",
        lambda n: f"deep tables stored ({n} combos)",
        lake_stats.build_deep_tables,
    )
    _stage(
        "stats_core",
        lambda n: f"stats core refreshed ({n} combos)",
        lake_stats.refresh_stats_core,
    )
    _stage("charts_blob", "charts blob stored", _charts_blob)
    _stage(
        "metric_history",
        lambda n: f"metric history archived ({n} rows)",
        _metric_history,
    )
    try:
        lake_stats.cleanup_build_session()
    except Exception as e:
        print(f"build session cleanup failed: {e}", flush=True)
    ts = time.time()
    if _selected("frame_parquet"):
        try:
            from app.services.charts_stats import store_frame_parquet

            n = store_frame_parquet()
            print(f"frame parquet stored ({n} rows)", flush=True)
        except Exception as e:
            print(f"frame parquet failed: {e}", flush=True)
        _mark("frame_parquet")
    # Profile insights: re-walk only accounts with runs newer than their
    # stored payload (skip-if-current), so each cycle refreshes just that
    # window's active uploaders — seconds per account with the winrate
    # ranking pinned. This is what keeps every profile cycle-fresh; the
    # in-worker walk is only a best-effort accelerant for the owner's view.
    profiles = None
    if _selected("profiles"):
        try:
            import precompute_insights

            t_profiles = time.time()
            profiles = precompute_insights.refresh_profiles()
            print(
                f"profiles refreshed ({profiles[0]} stored, {profiles[1]} current, "
                f"{profiles[2]} failed) in {time.time() - t_profiles:.0f}s",
                flush=True,
            )
        except Exception as e:
            print(f"profile refresh failed: {e}", flush=True)
        _mark("profiles")
    if _selected("player_elo"):
        try:
            import player_elo_board

            t_elo = time.time()
            elo = player_elo_board.build()
            print(
                f"player elo board built ({len(elo['players'])} shown, {elo['total_rated']} rated) "
                f"in {time.time() - t_elo:.0f}s",
                flush=True,
            )
        except Exception as e:
            print(f"player elo board failed: {e}", flush=True)
        _mark("player_elo")
    if _selected("player_stats"):
        try:
            import player_stats

            stats = player_stats.build()
            print(
                f"player stats built ({stats['users']} players, {stats['rows']} rows) "
                f"in {stats['seconds']:.0f}s",
                flush=True,
            )
        except Exception as e:
            print(f"player stats failed: {e}", flush=True)
        _mark("player_stats")
    if _selected("user_winrates"):
        try:
            import user_winrates

            rates = user_winrates.build()
            print(
                f"user winrates built ({rates['users']} players) "
                f"in {rates['seconds']:.0f}s",
                flush=True,
            )
        except Exception as e:
            print(f"user winrates failed: {e}", flush=True)
        _mark("user_winrates")
    if _selected("competitive_store"):
        try:
            import competitive_store

            comp = competitive_store.build()
            print(
                f"competitive store built ({comp['runs']} runs, {comp['forfeits']} forfeits) "
                f"in {comp['seconds']:.0f}s",
                flush=True,
            )
        except Exception as e:
            print(f"competitive store failed: {e}", flush=True)
        _mark("competitive_store")
    if _selected("seed_profiles"):
        try:
            import seed_profiles

            t_seeds = time.time()
            seeds = seed_profiles.build()
            print(
                f"seed profiles built ({seeds['seeds']} seeds, {seeds['facts']} facts) in {time.time() - t_seeds:.0f}s",
                flush=True,
            )
        except Exception as e:
            print(f"seed profiles failed: {e}", flush=True)
        _mark("seed_profiles")
    if _selected("seed_predict"):
        try:
            import seed_predict

            predictions = seed_predict.build()
            print(f"seed predictions: {predictions}", flush=True)
        except Exception as e:
            print(f"seed predictions failed: {e}", flush=True)
        _mark("seed_predict")
    if _selected("replay_guard"):
        try:
            import replay_guard

            guard = replay_guard.run()
            print(
                f"replay guard: {guard['flagged']} flagged, {guard['hidden']} hidden, "
                f"{guard['already_hidden']} already hidden",
                flush=True,
            )
        except Exception as e:
            print(f"replay guard failed: {e}", flush=True)
        _mark("replay_guard")
    # A box that publishes to R2 must never purge the edge, even if CF creds
    # leak into its env: purging before the serving box pulls would let the
    # edge re-cache stale origin data for the whole pull gap.
    purge_ok = None
    try:
        import os

        import edge_purge

        if os.environ.get("LAKE_R2_PUBLISH", "").strip().lower() == "on":
            print("edge purge skipped: publisher role; the puller purges", flush=True)
        else:
            purge_ok = edge_purge.purge()
    except Exception as e:
        purge_ok = False
        print(f"edge purge failed: {e}", flush=True)

    # Cycle record. Stages write independently (each store is its own
    # atomic rename), so the generation manifest is the completeness
    # contract: it only advances when every required artifact was rebuilt
    # after the cycle started AND no store stage failed — a generation
    # never ships a stale non-required store under a new id (ruled
    # 2026-09-01). /health reports it; a cycle that lost a stage leaves the
    # previous manifest in place, shows up in ingest_metrics.jsonl with
    # complete=false, and exits non-zero for cron.
    published = time.time()
    manifest: dict = {
        "generation_id": generation_id,
        "cycle": cycle,
        "cycle_started_at": _utc(t0),
        "source_watermark": None,
        "rows_added": extracted[0],
        "rows_skipped": extracted[1],
        "extract_seconds": round(t_extract - t0, 1),
        "build_sql_seconds": round(t_build - t_extract, 1),
        "stores_seconds": round(published - t_build, 1),
        "stage_seconds": stage_seconds,
        "failed_stages": failed_stages,
        "total_seconds": round(published - t0, 1),
        "profiles_refreshed": profiles,
        "purge_ok": purge_ok,
        "published_at": _utc(published),
        "artifacts": {},
    }
    try:
        st = json.loads((LAKE / "staging" / "state.json").read_text())
        manifest["source_watermark"] = st.get("submitted_at")
    except Exception:
        pass
    required = ("community_payload.json", "entity_store.json", "frame.parquet")
    # A light cycle rebuilds only the payload; the daily artifacts have to
    # exist, at whatever age the last full cycle left them.
    rebuilt = ("community_payload.json",) if light else required
    mtimes: dict[str, float] = {}
    for name in required + ("community_cube.json.gz",):
        try:
            s = (LAKE / name).stat()
            manifest["artifacts"][name] = {
                "bytes": s.st_size,
                "modified_at": _utc(s.st_mtime),
            }
            mtimes[name] = s.st_mtime
        except OSError:
            manifest["artifacts"][name] = None
    # Numeric comparison: the ISO strings are second-truncated, so an old
    # artifact written earlier in the cycle's start second could pass.
    manifest["complete"] = (
        all(mtimes.get(n, 0.0) >= t0 for n in rebuilt)
        and all(n in mtimes for n in required)
        and not failed_stages
    )
    state = _read_state()
    heavy_ok = bool(state.get("full_ok")) if light else manifest["complete"]
    manifest["full_generation_id"] = (
        state.get("full_generation_id") if light else generation_id
    )
    manifest["last_full_complete"] = heavy_ok
    _append_metric(manifest)
    if manifest["complete"]:
        tmp = LAKE / "generation.json.tmp"
        tmp.write_text(json.dumps(manifest, indent=1))
        tmp.replace(LAKE / "generation.json")
        _record_success(cycle, mark, generation_id)
        print(f"generation {generation_id} published", flush=True)
        # A failed publish doesn't void the local cycle; the puller's age
        # warning is the staleness alarm.
        import os

        if os.environ.get("LAKE_R2_PUBLISH", "").strip().lower() == "on":
            try:
                import publish_lake

                publish_lake.publish(
                    carry=frozenset() if heavy_ok else publish_lake.HEAVY_FILES
                )
            except Exception as e:
                print(f"lake publish failed: {e}", flush=True)
        _archive_runs()
        if not light:
            _runs_export()
            _run_vectors()
        print("ingest complete", flush=True)
    else:
        reasons = [f"stale {n}" for n in rebuilt if mtimes.get(n, 0.0) < t0]
        reasons += [
            f"missing {n}" for n in required if n not in mtimes and n not in rebuilt
        ]
        reasons += [f"{n} failed: {err}" for n, err in failed_stages.items()]
        print(
            f"generation {generation_id} INCOMPLETE ({'; '.join(reasons)}); "
            "manifest not advanced",
            flush=True,
        )
        _archive_runs()
        sys.exit(1)
        sys.exit(1)


def _archive_runs() -> None:
    if os.environ.get("LAKE_R2_PUBLISH", "").strip().lower() != "on":
        return
    try:
        import archive_runs

        archive_runs.run()
    except Exception as e:
        print(f"run archive failed: {e}", flush=True)


def _runs_export() -> None:
    try:
        import export_dump

        t_dump = time.time()
        dump = export_dump.build()
        print(
            f"runs export built ({dump['runs']} runs, {dump['bytes']:,} bytes) in {time.time() - t_dump:.0f}s"
            if dump
            else "runs export still fresh, kept",
            flush=True,
        )
    except Exception as e:
        print(f"runs export failed: {e}", flush=True)


VECTORS_MAX_AGE_SECONDS = 20 * 3600


def _run_vectors() -> None:
    """Rebuild the archetype clusters and similar-run vectors once a day
    into /lake/vectors; the next publish ships them to the main box. Runs
    in a subprocess so its matrices never share the cycle's memory."""
    import os
    import subprocess

    out = LAKE / "vectors"
    try:
        age = time.time() - (out / "archetypes.json").stat().st_mtime
        if age < VECTORS_MAX_AGE_SECONDS:
            print("run vectors still fresh, kept", flush=True)
            return
    except OSError:
        pass
    out.mkdir(exist_ok=True)
    env = {**os.environ, "VECTORS_DIR": str(out)}
    env.pop("PROMETHEUS_MULTIPROC_DIR", None)
    env.pop("prometheus_multiproc_dir", None)
    t_vec = time.time()
    try:
        done = subprocess.run(
            [sys.executable, "-m", "scripts.build_run_vectors"],
            cwd="/app",
            env=env,
            capture_output=True,
            text=True,
            timeout=3 * 3600,
        )
    except Exception as e:
        print(f"run vectors failed: {e}", flush=True)
        return
    tail = (done.stdout or done.stderr or "").strip().splitlines()[-1:] or [""]
    if done.returncode:
        print(
            f"run vectors failed (exit {done.returncode}): {tail[0][:300]}", flush=True
        )
    else:
        print(
            f"run vectors built in {time.time() - t_vec:.0f}s: {tail[0][:300]}",
            flush=True,
        )


def cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="run one lake ingest cycle")
    parser.add_argument(
        "--light",
        action="store_true",
        help="run only the frequent stages; keep the daily artifacts",
    )
    main(light=parser.parse_args(argv).light)


if __name__ == "__main__":
    cli()
