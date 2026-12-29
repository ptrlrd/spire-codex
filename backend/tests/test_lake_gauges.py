import json

from fastapi.testclient import TestClient

from app import metrics


def _value(gauge) -> float:
    return gauge.collect()[0].samples[0].value


def _write(lake, generation, records):
    if generation is not None:
        (lake / "generation.json").write_text(json.dumps(generation))
    (lake / "ingest_metrics.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records)
    )


def test_complete_cycle(tmp_path, monkeypatch):
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    done = {
        "generation_id": "g2",
        "cycle_started_at": "2026-11-10T06:17:00Z",
        "published_at": "2026-11-10T07:00:00Z",
        "complete": True,
    }
    _write(tmp_path, done, [{"generation_id": "g2", "started": True}, done])

    metrics.refresh_lake_gauges()

    assert _value(metrics.lake_generation_published) == 1794294000
    assert _value(metrics.lake_last_attempt) == 1794294000
    assert _value(metrics.lake_last_attempt_complete) == 1
    assert _value(metrics.lake_ingest_running) == 0


def test_failed_cycle_keeps_the_old_generation_time(tmp_path, monkeypatch):
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    _write(
        tmp_path,
        {"generation_id": "g1", "published_at": "2026-11-10T01:00:00Z"},
        [
            {
                "generation_id": "g2",
                "cycle_started_at": "2026-11-10T06:17:00Z",
                "published_at": "2026-11-10T06:40:00Z",
                "failed_stage": "extract/build",
                "complete": False,
            }
        ],
    )

    metrics.refresh_lake_gauges()

    assert _value(metrics.lake_generation_published) == 1794272400
    assert _value(metrics.lake_last_attempt) == 1794292800
    assert _value(metrics.lake_last_attempt_complete) == 0
    assert _value(metrics.lake_ingest_running) == 0


def test_cycle_in_progress(tmp_path, monkeypatch):
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    _write(
        tmp_path,
        None,
        [
            {
                "generation_id": "g3",
                "cycle_started_at": "2026-11-10T12:17:00Z",
                "started": True,
                "complete": False,
            }
        ],
    )

    metrics.refresh_lake_gauges()

    assert _value(metrics.lake_generation_published) == 0
    assert _value(metrics.lake_last_attempt) == 1794313020
    assert _value(metrics.lake_last_attempt_complete) == 0
    assert _value(metrics.lake_ingest_running) == 1


def test_missing_or_broken_files_read_as_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    (tmp_path / "generation.json").write_text("[1, 2")
    (tmp_path / "ingest_metrics.jsonl").write_text("not json\n")

    metrics.refresh_lake_gauges()

    assert _value(metrics.lake_generation_published) == 0
    assert _value(metrics.lake_last_attempt) == 0
    assert _value(metrics.lake_last_attempt_complete) == 0
    assert _value(metrics.lake_ingest_running) == 0


def test_health_and_metrics_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    done = {
        "generation_id": "g2",
        "cycle_started_at": "2026-11-10T06:17:00Z",
        "published_at": "2026-11-10T07:00:00Z",
        "complete": True,
        "failed_stage": None,
        "rows_added": 5,
    }
    _write(tmp_path, done, [done])
    from app.main import app

    client = TestClient(app)
    body = client.get("/health").json()
    assert body["generation"] == done
    assert body["latest_attempt"] == {
        "generation_id": "g2",
        "cycle": None,
        "cycle_started_at": "2026-11-10T06:17:00Z",
        "published_at": "2026-11-10T07:00:00Z",
        "complete": True,
        "failed_stage": None,
    }
    assert body["last_full_cycle"] == {
        "complete": True,
        "failed_stage": None,
        "generation_id": "g2",
        "published_at": "2026-11-10T07:00:00Z",
    }
    text = client.get("/metrics").text
    assert "spire_codex_lake_last_full_attempt_complete 1.0" in text
    assert (
        "spire_codex_lake_generation_published_timestamp_seconds 1.794294e+09" in text
    )
    assert "spire_codex_lake_last_attempt_complete 1.0" in text


def _record(generation_id, cycle, complete, published_at, **extra):
    return {
        "generation_id": generation_id,
        "cycle": cycle,
        "complete": complete,
        "published_at": published_at,
        **extra,
    }


def test_light_success_does_not_hide_a_failed_full_cycle(tmp_path, monkeypatch):
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    records = [
        _record("f1", "full", True, "2026-11-10T01:00:00Z"),
        _record(
            "f2", "full", False, "2026-11-10T06:40:00Z", failed_stage="extract/build"
        ),
    ]
    # Enough light cycles to push both full records past the newest-record tail.
    records += [
        _record(f"l{i}", "light", True, "2026-11-10T07:00:00Z", pad="x" * 1000)
        for i in range(20)
    ]
    _write(tmp_path, None, records)

    metrics.refresh_lake_gauges()

    assert _value(metrics.lake_last_attempt_complete) == 1
    assert _value(metrics.lake_last_attempt_full) == 0
    assert _value(metrics.lake_last_full_attempt_complete) == 0
    assert _value(metrics.lake_last_full_success) == 1794272400
    assert metrics.read_lake_latest_attempt(tmp_path)["cycle"] == "light"
    assert metrics.read_lake_last_full(tmp_path) == {
        "complete": False,
        "failed_stage": "extract/build",
        "generation_id": "f1",
        "published_at": "2026-11-10T01:00:00Z",
    }


def test_running_full_cycle_reports_the_one_before_it(tmp_path, monkeypatch):
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    _write(
        tmp_path,
        None,
        [
            # Written before records carried a cycle size: a full cycle.
            {
                "generation_id": "old",
                "complete": True,
                "published_at": "2026-11-10T01:00:00Z",
            },
            {"generation_id": "f", "cycle": "full", "started": True, "complete": False},
        ],
    )

    metrics.refresh_lake_gauges()

    assert _value(metrics.lake_last_attempt_full) == 1
    assert _value(metrics.lake_last_full_attempt_complete) == 1
    assert _value(metrics.lake_last_full_success) == 1794272400


def test_no_full_cycle_in_the_log(tmp_path, monkeypatch):
    monkeypatch.setenv("LAKE_DIR", str(tmp_path))
    assert metrics.read_lake_last_full(tmp_path) is None
    _write(tmp_path, None, [_record("l", "light", True, "2026-11-10T07:00:00Z")])

    metrics.refresh_lake_gauges()

    assert metrics.read_lake_last_full(tmp_path) is None
    assert _value(metrics.lake_last_full_success) == 0
    assert _value(metrics.lake_last_full_attempt_complete) == 0
