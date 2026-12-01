import json

from scripts import repair_run_blobs
from scripts.repair_run_blobs import differing_keys, read_run_file


class FakeCursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction):
        self.docs = sorted(self.docs, key=lambda d: d[key])
        return self

    def limit(self, size):
        return self.docs[:size]


class FakeCollection:
    def __init__(self, docs=()):
        self.docs = {doc["_id"]: dict(doc) for doc in docs}
        self.database = None

    def find(self, query=None):
        after = ((query or {}).get("_id") or {}).get("$gt", "")
        return FakeCursor([dict(d) for d in self.docs.values() if d["_id"] > after])

    def replace_one(self, match, doc, upsert=False):
        self.docs[match["_id"]] = dict(doc)

    def update_one(self, match, update):
        self.docs[match["_id"]].update(update["$set"])


class FakeDatabase(dict):
    def __getitem__(self, name):
        return self.setdefault(name, FakeCollection())


def setup(monkeypatch, tmp_path, blobs, files):
    from app.services import runs_db_mongo

    coll = FakeCollection(blobs)
    coll.database = FakeDatabase()
    (tmp_path / "runs").mkdir()
    for run_hash, data in files.items():
        (tmp_path / "runs" / f"{run_hash}.json").write_text(json.dumps(data))
    monkeypatch.setattr(runs_db_mongo, "_blob_collection", lambda: coll)
    monkeypatch.setattr(runs_db_mongo, "_data_dir", tmp_path)
    return coll


def test_differing_keys_names_what_changed():
    assert differing_keys({"a": 1, "b": 2}, {"a": 1, "b": 2}) == []
    assert differing_keys({"a": 1, "b": 2}, {"a": 1, "b": 3}) == ["b"]
    assert differing_keys({"a": 1}, {"a": 1, "c": None}) == ["c"]
    assert differing_keys(None, {"a": 1}) == ["<whole>"]


def test_unreadable_file_is_none(tmp_path):
    assert read_run_file(tmp_path / "missing.json") is None
    (tmp_path / "bad.json").write_text('{"seed": "S')
    assert read_run_file(tmp_path / "bad.json") is None
    (tmp_path / "list.json").write_text("[]")
    assert read_run_file(tmp_path / "list.json") is None


def test_dry_run_counts_and_writes_nothing(monkeypatch, tmp_path):
    coll = setup(
        monkeypatch,
        tmp_path,
        [
            {"_id": "a", "blob": {"seed": "S", "x": 1}},
            {"_id": "b", "blob": {"seed": "S", "x": 2}},
            {"_id": "c", "blob": {"seed": "S"}},
        ],
        {"a": {"seed": "S", "x": 1}, "b": {"seed": "S", "x": 1}},
    )
    lines = []
    totals = repair_run_blobs.repair(pause=0, out=lines.append)
    assert totals == {"seen": 3, "same": 1, "differ": 1, "no_file": 1}
    assert coll.docs["b"]["blob"] == {"seed": "S", "x": 2}
    assert not coll.database["run_blob_conflicts"].docs
    assert "differ b: x" in lines


def test_apply_replaces_the_blob_and_keeps_the_old_one(monkeypatch, tmp_path):
    coll = setup(
        monkeypatch,
        tmp_path,
        [{"_id": "b", "blob": {"seed": "S", "x": 2}, "untrusted": True}],
        {"b": {"seed": "S", "x": 1}},
    )
    repair_run_blobs.repair(apply=True, pause=0, out=lambda line: None)
    assert coll.docs["b"]["blob"] == {"seed": "S", "x": 1}
    kept = coll.database["run_blob_conflicts"].docs["b"]
    assert kept["blob"] == {"seed": "S", "x": 2}
    assert "replaced_at" in kept
    assert repair_run_blobs.repair(apply=True, pause=0, out=lambda line: None) == {
        "seen": 1,
        "same": 1,
    }


def test_a_blob_without_a_file_is_left_alone(monkeypatch, tmp_path):
    coll = setup(monkeypatch, tmp_path, [{"_id": "c", "blob": {"seed": "S"}}], {})
    repair_run_blobs.repair(apply=True, pause=0, out=lambda line: None)
    assert coll.docs["c"]["blob"] == {"seed": "S"}


def test_it_continues_after_a_given_run(monkeypatch, tmp_path):
    setup(
        monkeypatch,
        tmp_path,
        [{"_id": "a", "blob": {"x": 1}}, {"_id": "b", "blob": {"x": 1}}],
        {"a": {"x": 1}, "b": {"x": 1}},
    )
    lines = []
    totals = repair_run_blobs.repair(after="a", pause=0, out=lines.append)
    assert totals == {"seen": 1, "same": 1}
    assert lines[-1].endswith("--after b")
