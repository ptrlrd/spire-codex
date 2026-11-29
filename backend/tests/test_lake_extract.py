"""The extractor tags every staged run with the seat its document is, so
the lake build keeps one seat per document."""

import gzip
import hashlib
import importlib.util
import json
import pathlib
from datetime import datetime, timezone

_LAB = pathlib.Path(__file__).resolve().parents[2] / "lab"


def _load():
    spec = importlib.util.spec_from_file_location("lake_extract", _LAB / "extract.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Cursor(list):
    def sort(self, _spec):
        return self

    def close(self):
        pass


class _Coll:
    def __init__(self, docs):
        self.docs = docs

    def find(self, *_args, **_kwargs):
        return _Cursor(self.docs)


def _hash(blob: dict, idx: int) -> str:
    p = blob["players"][idx]
    key = (
        f"{blob['seed']}:{p['character']}:{blob['start_time']}:"
        f"{blob['run_time']}:{len(p['deck'])}:{idx}"
    )
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def test_staged_runs_carry_their_own_seat(tmp_path, monkeypatch):
    mod = _load()
    blob = {
        "seed": "S",
        "start_time": 5,
        "run_time": 9,
        "players": [
            {"character": "CHARACTER.IRONCLAD", "deck": [{"id": "CARD.BASH"}]},
            {"character": "CHARACTER.SILENT", "deck": []},
        ],
    }
    host, guest = _hash(blob, 0), _hash(blob, 1)
    now = datetime(2026, 10, 6, tzinfo=timezone.utc)
    docs = [
        {"_id": host, "character": "IRONCLAD", "submitted_at": now, "player_count": 2},
        {"_id": guest, "character": "SILENT", "submitted_at": now, "player_count": 2},
        {"_id": "legacy", "character": "SILENT", "submitted_at": now},
    ]
    monkeypatch.setattr(mod, "STAGING", tmp_path)
    monkeypatch.setattr(mod, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(mod, "_get_collection", lambda: _Coll(docs))
    monkeypatch.setattr(mod, "_refresh_excluded", lambda coll: None)
    monkeypatch.setattr(mod, "_refresh_scalars", lambda coll: None)
    monkeypatch.setattr(mod, "_refresh_competitive", lambda coll: None)
    monkeypatch.setattr(
        mod, "get_run_blobs", lambda ids: {h: json.loads(json.dumps(blob)) for h in ids}
    )
    monkeypatch.setattr(mod.sys, "argv", ["extract.py"])
    assert mod.main() == (3, 0)
    with gzip.open(tmp_path / "00000.jsonl.gz", "rt") as f:
        seats = {
            row["run_hash"]: row["_meta"]["player_index"] for row in map(json.loads, f)
        }
    assert seats == {host: 0, guest: 1, "legacy": None}


class _Find:
    def __init__(self, docs):
        self.docs = docs
        self.hinted = None

    def hint(self, name):
        self.hinted = name
        return self

    def __iter__(self):
        return iter(self.docs)


class _Runs:
    def __init__(self, indexes):
        self.indexes = indexes
        self.finds = []

    def index_information(self):
        return {name: {} for name in self.indexes}

    def find(self, query, projection):
        if query == {"hidden": True}:
            docs = [{"_id": "h1"}, {"_id": "both"}]
        elif "deleted_at" in query:
            docs = [{"_id": "d1"}, {"_id": "both"}]
        else:
            docs = [{"_id": "a"}]
        cur = _Find(docs)
        self.finds.append((query, projection, cur))
        return cur


def test_excluded_ids_come_from_two_indexed_reads():
    mod = _load()
    coll = _Runs([])
    assert mod._excluded_ids(coll) == {"h1", "d1", "both"}
    assert [q for q, _, _ in coll.finds] == [{"hidden": True}, mod.SOFT_DELETED]
    assert all("$or" not in q for q, _, _ in coll.finds)


def test_scalars_read_the_index_only_when_it_exists():
    mod = _load()
    coll = _Runs([mod.LAKE_SCALARS_INDEX])
    assert list(mod._scalar_docs(coll)) == [{"_id": "a"}]
    query, projection, cur = coll.finds[0]
    assert query == {}
    assert set(projection) == set(mod.LAKE_SCALARS_KEYS)
    assert cur.hinted == mod.LAKE_SCALARS_INDEX

    walking = _Runs([])
    assert list(mod._scalar_docs(walking)) == [{"_id": "a"}]
    assert walking.finds[0][2].hinted is None


def test_scalar_index_covers_every_field_the_sidecar_writes():
    mod = _load()
    from app.services import runs_db_mongo

    specs = {o["name"]: (k, o) for k, o in runs_db_mongo._background_index_specs()}
    keys, options = specs[runs_db_mongo.LAKE_SCALARS_INDEX]
    assert keys[0] == ("_id", 1)
    assert "partialFilterExpression" not in options
    assert {k for k, _ in keys} >= {
        "floors_reached",
        "deck_size",
        "relic_count",
        "acts_completed",
        "username",
        "hidden",
        "character",
        "build_id",
        "user_id",
        "game_mode",
    }
    deleted_keys, deleted = specs[runs_db_mongo.SOFT_DELETED_INDEX]
    assert deleted_keys == [("deleted_at", 1)]
    assert deleted["partialFilterExpression"] == mod.SOFT_DELETED
