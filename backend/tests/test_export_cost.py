"""A paged export reads each run document once, serializes without the slow
encoder, compresses at the dump's level, and points a walk from the start at
the static file that already holds those runs."""

import gzip
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import bson
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lab"))

import export_dump  # noqa: E402
from app.main import app  # noqa: E402
from app.routers import exports  # noqa: E402
from app.services import runs_db_mongo  # noqa: E402
from app.services.player_token import player_token  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, order):
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    def max_time_ms(self, ms):
        return self

    def __iter__(self):
        return iter(self.docs)

    def close(self):
        pass


class _Coll:
    def __init__(self, docs):
        self.docs = docs
        self.projections = []

    def find(self, query, projection=None, **kwargs):
        self.projections.append(projection)
        return _Cursor(list(self.docs))


def _docs():
    stamp = datetime(2026, 11, 1, tzinfo=timezone.utc)
    return [
        {"_id": "a", "submitted_at": stamp, "username": "Yitsy", "user_id": "u1"},
        {"_id": "b", "submitted_at": stamp, "username": None, "user_id": "u2"},
        {"_id": "c", "submitted_at": stamp, "username": "Zed", "steam_id": "s3"},
    ]


def _lines(chunks: bytes) -> list[dict]:
    text = gzip.GzipFile(fileobj=io.BytesIO(chunks)).read().decode("utf-8")
    return [json.loads(line) for line in text.splitlines()]


@pytest.fixture
def no_limiter(monkeypatch):
    from app.dependencies import shared_limiter

    monkeypatch.setattr(shared_limiter, "enabled", False)


def test_bounded_page_reads_tokens_with_the_page_query(monkeypatch):
    monkeypatch.setenv("PLAYER_TOKEN_SECRET", "s")
    coll = _Coll(_docs())
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)

    hashes, next_cursor, tokens = exports._page_rows(None, None, None, 2, None)

    assert hashes == ["a", "b"]
    assert next_cursor is not None
    assert coll.projections == [
        {"_id": 1, "submitted_at": 1, "username": 1, "user_id": 1, "steam_id": 1}
    ]
    assert tokens == {"a": player_token({"username": "Yitsy", "user_id": "u1"})} | {
        "b": None
    }
    assert tokens["a"]


def test_unbounded_pull_keeps_the_lean_projection(monkeypatch):
    coll = _Coll(_docs())
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)

    hashes, next_cursor, tokens = exports._page_rows(None, None, None, None, None)

    assert hashes == ["a", "b", "c"]
    assert next_cursor is None and tokens is None
    assert coll.projections == [{"_id": 1, "submitted_at": 1}]


def test_stream_uses_page_tokens_without_a_second_run_read(monkeypatch):
    def _boom(hashes):
        raise AssertionError("run documents read twice")

    monkeypatch.setattr(exports, "_player_tokens", _boom)
    monkeypatch.setattr(
        exports,
        "_raw_blobs",
        lambda hashes: {h: bson.encode({"seed": h.upper()}) for h in hashes},
    )

    chunks = b"".join(exports._stream_runs_jsonl(["a", "b"], {"a": "tok", "b": None}))

    assert _lines(chunks) == [
        {"seed": "A", "run_hash": "a", "player_token": "tok"},
        {"seed": "B", "run_hash": "b", "player_token": None},
    ]


def test_stream_without_page_tokens_still_looks_them_up(monkeypatch):
    asked = []
    monkeypatch.setattr(
        exports,
        "_player_tokens",
        lambda hashes: asked.append(list(hashes)) or {"a": "tok"},
    )
    monkeypatch.setattr(
        exports,
        "_raw_blobs",
        lambda hashes: {h: bson.encode({"seed": h}) for h in hashes},
    )

    chunks = b"".join(exports._stream_runs_jsonl(["a", "b"]))

    assert asked == [["a", "b"]]
    assert [x["player_token"] for x in _lines(chunks)] == ["tok", None]


def test_stream_is_not_compressed_at_the_slowest_level(monkeypatch):
    monkeypatch.setattr(
        exports,
        "_raw_blobs",
        lambda hashes: {h: bson.encode({"seed": h}) for h in hashes},
    )
    chunks = b"".join(exports._stream_runs_jsonl(["a"], {}))
    assert chunks[:2] == b"\x1f\x8b"
    assert chunks[8] != 2
    assert exports.GZIP_LEVEL == 6


def test_lines_parse_the_same_as_the_stdlib_encoder():
    obj = {
        "name": "Sílént ウォッチャー",
        "floats": [0.1, 1e16, -3.5],
        "nested": {"a": [1, 2, {"b": None}], "ok": True},
        "big": 2**63 - 1,
    }
    assert json.loads(exports._dump_line(obj)) == json.loads(json.dumps(obj))
    assert b"\n" not in exports._dump_line(obj)


def test_lines_the_fast_encoder_rejects_fall_back():
    obj = {"huge": 2**70, 5: "int key"}
    assert json.loads(exports._dump_line(obj)) == {"huge": 2**70, "5": "int key"}


class _BlobColl:
    def __init__(self, docs):
        self.docs = docs
        self.calls = []

    def with_options(self, codec_options=None):
        self.codec = codec_options
        return self

    def find(self, query, projection=None):
        self.calls.append((query, projection))
        return self

    def batch_size(self, n):
        self.batch = n
        return self

    def __iter__(self):
        return iter(self.docs)


def _raw_doc(doc):
    return bson.decode(bson.encode(doc), exports._RAW_CODEC)


def test_blobs_come_back_undecoded_in_one_batch(monkeypatch):
    coll = _BlobColl(
        [
            _raw_doc({"_id": "a", "blob": {"seed": "A", "players": [{"id": 1}]}}),
            _raw_doc({"_id": "b", "blob": None}),
            _raw_doc({"_id": "c"}),
        ]
    )
    monkeypatch.setattr(runs_db_mongo, "_blob_collection", lambda: coll)

    out = exports._raw_blobs(["a", "b", "c"])

    assert coll.calls == [({"_id": {"$in": ["a", "b", "c"]}}, {"blob": 1})]
    assert coll.batch == 3
    assert coll.codec.document_class is exports._RAW_CODEC.document_class
    assert list(out) == ["a"] and isinstance(out["a"], bytes)
    assert bson.decode(out["a"]) == {"seed": "A", "players": [{"id": 1}]}


def test_stream_falls_back_to_files_when_the_blob_read_fails(tmp_path, monkeypatch):
    def _down(hashes):
        raise RuntimeError("mongo down")

    monkeypatch.setattr(exports, "_raw_blobs", _down)
    monkeypatch.setattr(exports, "_RUNS_DIR", tmp_path)
    (tmp_path / "a.json").write_text('{"seed": "A"}', encoding="utf-8")

    chunks = b"".join(exports._stream_runs_jsonl(["a", "gone"], {"a": "tok"}))

    assert _lines(chunks) == [{"seed": "A", "run_hash": "a", "player_token": "tok"}]


def test_stream_batches_blob_reads(monkeypatch):
    sizes = []
    monkeypatch.setattr(exports, "BLOB_BATCH", 2)
    monkeypatch.setattr(
        exports,
        "_raw_blobs",
        lambda hashes: (
            sizes.append(len(hashes)) or {h: bson.encode({"seed": h}) for h in hashes}
        ),
    )

    chunks = b"".join(exports._stream_runs_jsonl(list("abcde"), {}))

    assert sizes == [2, 2, 1]
    assert [x["run_hash"] for x in _lines(chunks)] == list("abcde")


def _publish(tmp_path, manifest):
    (tmp_path / "runs_export.jsonl.gz").write_bytes(b"x")
    (tmp_path / "runs_export.json").write_text(json.dumps(manifest))


_MANIFEST = {
    "generated_at": "2026-11-28T04:00:00Z",
    "runs": 7,
    "data_through": "2026-11-27T22:10:05.123000Z",
    "versions": {
        "v0.111.0": {
            "runs": 5,
            "url": "/exports/runs-v0.111.0.jsonl.gz",
            "data_through": "2026-11-20T01:02:03.000000Z",
        }
    },
}


def test_first_page_points_at_the_static_file(tmp_path, monkeypatch, no_limiter):
    monkeypatch.setattr(exports, "LAKE_DIR", tmp_path)
    monkeypatch.setattr(exports, "_page_rows", lambda *a, **k: ([], None, {}))
    _publish(tmp_path, _MANIFEST)

    r = client.get("/api/exports/runs", params={"limit": 10})
    assert r.status_code == 200
    assert r.headers["x-export-dump"] == "/exports/runs-latest.jsonl.gz"
    assert r.headers["x-export-generated-at"] == "2026-11-28T04:00:00Z"
    assert r.headers["x-export-data-through"] == "2026-11-27T22:10:05.123000Z"

    r = client.get("/api/exports/runs", params={"limit": 10, "version": "v0.111.0"})
    assert r.status_code == 200
    assert r.headers["x-export-dump"] == "/exports/runs-v0.111.0.jsonl.gz"
    assert r.headers["x-export-data-through"] == "2026-11-20T01:02:03.000000Z"

    r = client.get("/api/exports/runs", params={"limit": 10, "version": "v0.99.0"})
    assert r.status_code == 200
    assert "x-export-dump" not in r.headers


def test_later_pages_and_windows_carry_no_pointer(tmp_path, monkeypatch, no_limiter):
    monkeypatch.setattr(exports, "LAKE_DIR", tmp_path)
    monkeypatch.setattr(exports, "_page_rows", lambda *a, **k: ([], None, {}))
    _publish(tmp_path, _MANIFEST)
    cursor = exports._encode_cursor(datetime(2026, 11, 1, tzinfo=timezone.utc), "a")

    r = client.get("/api/exports/runs", params={"limit": 10, "cursor": cursor})
    assert r.status_code == 200 and "x-export-dump" not in r.headers

    r = client.get(
        "/api/exports/runs", params={"limit": 10, "start": "2026-11-01T00:00:00Z"}
    )
    assert r.status_code == 200 and "x-export-dump" not in r.headers


def test_first_page_has_no_pointer_before_the_first_dump(
    tmp_path, monkeypatch, no_limiter
):
    monkeypatch.setattr(exports, "LAKE_DIR", tmp_path)
    monkeypatch.setattr(exports, "_page_rows", lambda *a, **k: ([], None, {}))
    r = client.get("/api/exports/runs", params={"limit": 10})
    assert r.status_code == 200 and "x-export-dump" not in r.headers


def test_data_through_is_accepted_as_a_start(tmp_path, monkeypatch, no_limiter):
    seen = []
    monkeypatch.setattr(
        exports, "_page_rows", lambda *a, **k: seen.append(a) or ([], None, {})
    )
    r = client.get(
        "/api/exports/runs",
        params={"limit": 10, "start": _MANIFEST["data_through"]},
    )
    assert r.status_code == 200
    assert seen[0][0] == datetime(2026, 11, 27, 22, 10, 5, 123000, tzinfo=timezone.utc)


def test_new_headers_are_readable_from_a_browser():
    from app.main import _cors_expose_headers

    assert {
        "X-Next-Cursor",
        "X-Export-Dump",
        "X-Export-Generated-At",
        "X-Export-Data-Through",
    } <= set(_cors_expose_headers)


def test_dump_manifest_records_how_far_each_file_reaches(tmp_path, monkeypatch):
    monkeypatch.setattr(export_dump, "LAKE", tmp_path)
    monkeypatch.setattr(export_dump, "STAGING", tmp_path / "staging")
    (tmp_path / "staging").mkdir()
    monkeypatch.setenv("JWT_SECRET", "s")

    def row(run_hash, build_id, submitted_at, **meta):
        return {
            "run_hash": run_hash,
            "build_id": build_id,
            "_meta": {"submitted_at": submitted_at, **meta},
        }

    rows = [
        row("h1", "v0.111.0", "2026-11-01T10:00:00+00:00"),
        row("h2", "v0.111.0", "2026-11-03T10:00:00.250000+00:00"),
        row("h3", "v0.112.0", "2026-11-02T12:00:00"),
        row("h4", "v0.112.0", None),
        row("h5", "v0.112.0", "2026-11-09T00:00:00+00:00", hidden=True),
        row("h6", "v0.113.0", None),
    ]
    with gzip.open(tmp_path / "staging" / "00001.jsonl.gz", "wt") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)

    manifest = export_dump.build(force=True)

    assert manifest["runs"] == 5
    assert manifest["data_through"] == "2026-11-03T10:00:00.250000Z"
    versions = manifest["versions"]
    assert versions["v0.111.0"]["data_through"] == "2026-11-03T10:00:00.250000Z"
    assert versions["v0.112.0"]["data_through"] == "2026-11-02T12:00:00.000000Z"
    assert versions["v0.113.0"]["data_through"] is None
    assert exports._parse_iso(manifest["data_through"], "start") == datetime(
        2026, 11, 3, 10, 0, 0, 250000, tzinfo=timezone.utc
    )
