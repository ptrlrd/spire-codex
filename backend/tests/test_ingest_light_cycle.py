"""A light cycle runs only the frequent stages, publishes without rebuilding
the daily artifacts, and never ships the partial set a failed full cycle
leaves behind."""

import importlib.util
import json
import os
import pathlib
import sys
import types

import pytest

_LAB = pathlib.Path(__file__).resolve().parents[2] / "lab"

LIGHT = [
    "leaderboard_summary",
    "community_payload",
    "stats_core",
    "profiles",
    "player_stats",
    "user_winrates",
    "competitive_store",
]
HEAVY = [
    "entity_store",
    "encounter_store",
    "entity_cube",
    "deep_tables",
    "charts_blob",
    "metric_history",
    "frame",
    "player_elo",
    "seed_profiles",
    "seed_predict",
    "replay_guard",
    "runs_export",
    "run_vectors",
]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        f"{name}_light_under_test", _LAB / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _module(monkeypatch, name: str, **attrs):
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


class Cycle:
    """The ingest with every stage replaced by a recorder."""

    def __init__(self, lake: pathlib.Path, monkeypatch):
        self.lake = lake
        self.ran: list[str] = []
        self.carried: list[frozenset] = []
        self.fail: set[str] = set()
        self.new_rows = 0
        self.cursor = 0
        (lake / "staging").mkdir()

        def stage(name, result=0, writes=()):
            def run(*_args, **_kwargs):
                self.ran.append(name)
                if name in self.fail:
                    raise RuntimeError(f"{name} boom")
                for artifact in writes:
                    (lake / artifact).write_text(name)
                return result

            return run

        def extract():
            self.cursor += self.new_rows
            (lake / "staging" / "state.json").write_text(
                json.dumps({"submitted_at": str(self.cursor)})
            )
            return (self.new_rows, 0)

        _module(monkeypatch, "extract", main=extract)
        _module(monkeypatch, "fcntl", flock=lambda *a: None, LOCK_EX=1, LOCK_NB=2)
        con = types.SimpleNamespace(
            execute=lambda *a: types.SimpleNamespace(fetchone=lambda: (0, 0)),
            close=lambda: None,
        )
        _module(monkeypatch, "duckdb", connect=lambda *a: con)
        _module(
            monkeypatch,
            "build_lake",
            build=lambda con: {
                "parsed": 0,
                "pages": 0,
                "parse_seconds": 0,
                "assemble_seconds": 0,
            },
        )
        lake_stats = types.SimpleNamespace(
            prepare_build_session=lambda: con,
            cleanup_build_session=lambda: None,
            build_and_store_payload=stage(
                "community_payload", writes=["community_payload.json"]
            ),
            build_entity_store=stage("entity_store", writes=["entity_store.json"]),
            build_encounter_store=stage("encounter_store"),
            build_entity_cube=stage("entity_cube"),
            build_deep_tables=stage("deep_tables"),
            refresh_stats_core=stage("stats_core"),
        )
        services = _module(monkeypatch, "app.services", lake_stats=lake_stats)
        _module(monkeypatch, "app", services=services)
        for name, attr, fn in (
            ("charts_blob_lake", "build_charts_blob", stage("charts_blob")),
            (
                "run_entity_stats",
                "archive_entity_metric_history_from_lake",
                stage("metric_history"),
            ),
            (
                "runs_db_mongo",
                "refresh_leaderboard_summary",
                stage("leaderboard_summary"),
            ),
            (
                "charts_stats",
                "store_frame_parquet",
                stage("frame", writes=["frame.parquet"]),
            ),
        ):
            sub = _module(monkeypatch, f"app.services.{name}", **{attr: fn})
            setattr(services, name, sub)
        timed = {"seconds": 0, "users": 0, "rows": 0}
        for name, attr, fn in (
            ("precompute_insights", "refresh_profiles", stage("profiles", (0, 0, 0))),
            (
                "player_elo_board",
                "build",
                stage("player_elo", {"players": [], "total_rated": 0}),
            ),
            ("player_stats", "build", stage("player_stats", timed)),
            ("user_winrates", "build", stage("user_winrates", timed)),
            (
                "competitive_store",
                "build",
                stage("competitive_store", {**timed, "runs": 0, "forfeits": 0}),
            ),
            (
                "seed_profiles",
                "build",
                stage("seed_profiles", {"seeds": 0, "facts": 0}),
            ),
            ("seed_predict", "build", stage("seed_predict")),
            (
                "replay_guard",
                "run",
                stage("replay_guard", {"flagged": 0, "hidden": 0, "already_hidden": 0}),
            ),
            ("edge_purge", "purge", lambda: True),
        ):
            _module(monkeypatch, name, **{attr: fn})
        _module(
            monkeypatch,
            "publish_lake",
            HEAVY_FILES=frozenset({"entity_store.json"}),
            publish=lambda carry=frozenset(): self.carried.append(carry),
        )
        monkeypatch.setattr(os, "sysconf", lambda name: 4096, raising=False)
        monkeypatch.setenv("LAKE_R2_PUBLISH", "off")

        self.ingest = _load("ingest")
        monkeypatch.setattr(self.ingest, "LAKE", lake)
        monkeypatch.setattr(self.ingest, "_archive_runs", stage("archive"))
        monkeypatch.setattr(self.ingest, "_runs_export", stage("runs_export"))
        monkeypatch.setattr(self.ingest, "_run_vectors", stage("run_vectors"))

    def run(self, light: bool = False, new_rows: int = 1) -> None:
        self.ran.clear()
        self.new_rows = new_rows
        # Generation ids and mtimes are compared against the cycle start.
        for artifact in self.lake.iterdir():
            if artifact.is_file():
                os.utime(artifact, (1, 1))
        self.ingest.main(light=light)

    def manifest(self) -> dict:
        return json.loads((self.lake / "generation.json").read_text())

    def last_metric(self) -> dict:
        lines = (self.lake / "ingest_metrics.jsonl").read_text().splitlines()
        return json.loads(lines[-1])


@pytest.fixture
def cycle(tmp_path, monkeypatch):
    return Cycle(tmp_path, monkeypatch)


def test_full_cycle_runs_every_stage(cycle):
    cycle.run()
    assert set(cycle.ran) == set(LIGHT + HEAVY + ["archive"])
    assert cycle.manifest()["cycle"] == "full"
    assert cycle.manifest()["last_full_complete"] is True


def test_light_cycle_runs_only_the_light_stages(cycle):
    cycle.run()
    full_id = cycle.manifest()["generation_id"]
    cycle.run(light=True)
    assert cycle.ran == LIGHT + ["archive"]
    assert set(cycle.ingest.LIGHT_STAGES) == set(LIGHT)
    manifest = cycle.manifest()
    assert manifest["cycle"] == "light"
    assert manifest["complete"] is True
    assert manifest["full_generation_id"] == full_id
    assert manifest["last_full_complete"] is True
    assert set(manifest["stage_seconds"]) == set(LIGHT) | {"prepare_session"}
    assert cycle.last_metric()["cycle"] == "light"
    assert (cycle.lake / "entity_store.json").stat().st_mtime == 1


def test_light_cycle_needs_the_daily_artifacts_to_exist(cycle):
    with pytest.raises(SystemExit):
        cycle.run(light=True)
    assert not (cycle.lake / "generation.json").exists()
    assert cycle.last_metric()["complete"] is False


def test_failed_light_stage_leaves_the_manifest(cycle):
    cycle.run()
    before = cycle.manifest()
    cycle.fail = {"stats_core"}
    with pytest.raises(SystemExit):
        cycle.run(light=True)
    assert cycle.manifest() == before


def test_light_cycle_after_a_failed_full_carries_the_daily_files(cycle, monkeypatch):
    monkeypatch.setenv("LAKE_R2_PUBLISH", "on")
    cycle.run()
    full_id = cycle.manifest()["generation_id"]
    cycle.fail = {"entity_cube"}
    with pytest.raises(SystemExit):
        cycle.run()
    cycle.fail = set()
    cycle.run(light=True, new_rows=0)
    assert cycle.ran == LIGHT + ["archive"]
    assert cycle.carried[-1] == frozenset({"entity_store.json"})
    assert cycle.manifest()["last_full_complete"] is False
    assert cycle.manifest()["full_generation_id"] == full_id
    # The failed full cycle is retried even with nothing new.
    cycle.run(new_rows=0)
    assert "entity_cube" in cycle.ran
    assert cycle.carried[-1] == frozenset()
    cycle.run(light=True)
    assert cycle.carried[-1] == frozenset()


def test_full_cycle_failing_before_the_stages_leaves_daily_files_trusted(
    cycle, monkeypatch
):
    cycle.run()

    def boom():
        raise RuntimeError("mongo down")

    working = cycle.ingest.extract.main
    monkeypatch.setattr(cycle.ingest.extract, "main", boom)
    with pytest.raises(SystemExit):
        cycle.run()
    assert cycle.last_metric()["cycle"] == "full"
    monkeypatch.setattr(cycle.ingest.extract, "main", working)
    cycle.run(light=True)
    assert cycle.manifest()["last_full_complete"] is True


def test_no_change_skip_is_tracked_per_cycle_size(cycle):
    cycle.run()
    cycle.run(light=True, new_rows=0)
    assert cycle.ran == []
    assert cycle.last_metric()["skipped"] == "no source change"
    assert cycle.last_metric()["cycle"] == "light"
    cycle.run(light=True)
    # Nothing new since the light cycle, but the full one has not seen it.
    cycle.run(new_rows=0)
    assert "entity_store" in cycle.ran
    cycle.run(new_rows=0)
    assert cycle.ran == []
    cycle.run(light=True, new_rows=0)
    assert cycle.ran == []


def test_a_held_lock_still_exits(cycle, monkeypatch):
    def held(*_args):
        raise OSError("locked")

    monkeypatch.setattr(sys.modules["fcntl"], "flock", held)
    with pytest.raises(SystemExit):
        cycle.run(light=True)
    assert cycle.ran == []
    assert not (cycle.lake / "ingest_metrics.jsonl").exists()


def test_cli_flag_selects_the_cycle(cycle, monkeypatch):
    seen = []
    monkeypatch.setattr(cycle.ingest, "main", lambda light: seen.append(light))
    cycle.ingest.cli([])
    cycle.ingest.cli(["--light"])
    assert seen == [False, True]
    with pytest.raises(SystemExit):
        cycle.ingest.cli(["--ligth"])


class FakeR2:
    def __init__(self, previous: dict):
        self.objects = {"latest.json": json.dumps(previous).encode()}
        self.uploaded: list[str] = []
        self.copied: list[tuple[str, str]] = []

    def get_object(self, Bucket, Key):
        body = self.objects[Key]
        return {"Body": types.SimpleNamespace(read=lambda: body)}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body

    def upload_file(self, path, bucket, key):
        self.uploaded.append(key)

    def copy(self, source, bucket, key):
        self.copied.append((source["Key"], key))

    def get_paginator(self, _name):
        return types.SimpleNamespace(paginate=lambda **kw: [])


def test_publish_carries_heavy_files_from_the_previous_generation(
    tmp_path, monkeypatch
):
    publish_lake = _load("publish_lake")
    old = {"bytes": 3, "sha256": "old"}
    r2 = FakeR2({"generation_id": "A", "files": {"entity_store.json": old}})
    monkeypatch.setattr(publish_lake, "LAKE", tmp_path)
    monkeypatch.setattr(publish_lake, "_client", lambda: r2)
    monkeypatch.setattr(publish_lake, "_bucket", lambda: "b")
    (tmp_path / "generation.json").write_text(json.dumps({"generation_id": "B"}))
    for name in ("community_payload.json", "entity_store.json", "frame.parquet"):
        (tmp_path / name).write_text("new")

    manifest = publish_lake.publish(carry=publish_lake.HEAVY_FILES)

    assert r2.copied == [("gen/A/entity_store.json", "gen/B/entity_store.json")]
    assert manifest["files"]["entity_store.json"] == old
    # Never published before, and partial on disk: not shipped.
    assert "frame.parquet" not in manifest["files"]
    assert sorted(r2.uploaded) == [
        "gen/B/community_payload.json",
        "gen/B/generation.json",
    ]


def test_publish_without_carry_uploads_everything(tmp_path, monkeypatch):
    publish_lake = _load("publish_lake")
    r2 = FakeR2({"generation_id": "A", "files": {}})
    monkeypatch.setattr(publish_lake, "LAKE", tmp_path)
    monkeypatch.setattr(publish_lake, "_client", lambda: r2)
    monkeypatch.setattr(publish_lake, "_bucket", lambda: "b")
    (tmp_path / "generation.json").write_text(json.dumps({"generation_id": "B"}))
    (tmp_path / "entity_store.json").write_text("new")

    publish_lake.publish()

    assert r2.copied == []
    assert "gen/B/entity_store.json" in r2.uploaded
