"""The R2 run archive: final staging pages go up once, deletions and the
other collections are kept beside them, and a restore brings back the last
copy of every run that was not deleted."""

import datetime
import gzip
import importlib
import json
import pathlib
import sys
from types import SimpleNamespace

import pytest
from bson import ObjectId

from app.services import admin_db, runs_db_mongo

_LAB = pathlib.Path(__file__).resolve().parents[2] / "lab"


@pytest.fixture
def lab(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(_LAB))
    monkeypatch.setenv("LAKE_R2_BUCKET", "lake")
    monkeypatch.setenv("LAKE_DIR", str(tmp_path / "lake"))
    for name in ("archive_runs", "restore_runs"):
        sys.modules.pop(name, None)
    archive = importlib.import_module("archive_runs")
    restore = importlib.import_module("restore_runs")
    return SimpleNamespace(archive=archive, restore=restore)


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def get_paginator(self, _name):
        s3 = self

        class Pager:
            def paginate(self, Bucket, Prefix):
                yield {
                    "Contents": [
                        {"Key": k, "Size": len(v)}
                        for k, v in sorted(s3.objects.items())
                        if k.startswith(Prefix)
                    ]
                }

        return Pager()

    def upload_file(self, path, bucket, key):
        self.objects[key] = pathlib.Path(path).read_bytes()

    def download_file(self, bucket, key, path):
        pathlib.Path(path).write_bytes(self.objects[key])

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise KeyError(Key)
        return {"Body": SimpleNamespace(read=lambda: self.objects[Key])}

    def delete_objects(self, Bucket, Delete):
        for obj in Delete["Objects"]:
            self.objects.pop(obj["Key"], None)


class Cursor(list):
    def sort(self, *a):
        return self

    def hint(self, *a):
        return self

    def batch_size(self, *a):
        return self


class FakeColl:
    def __init__(self, docs=None, size=0):
        self.docs = {d["_id"]: d for d in (docs or [])}
        self.size = size

    def find(self, query=None, projection=None):
        return Cursor([dict(d) for d in self.docs.values()])

    def update_one(self, query, update, upsert=False):
        self.docs.setdefault(query["_id"], {"_id": query["_id"]}).update(update["$set"])

    def insert_many(self, docs, ordered=True):
        for d in docs:
            self.docs[d["_id"]] = d

    def estimated_document_count(self):
        return len(self.docs)

    def count_documents(self, query, limit=0):
        return int(query["_id"] in self.docs)


class FakeDB(dict):
    def __missing__(self, name):
        self[name] = FakeColl()
        return self[name]

    def list_collection_names(self):
        return list(self)

    def command(self, name, coll):
        return {"size": self[coll].size}


def _page(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")


def _run(run_hash, floor=1, **meta):
    return {
        "seed": "S",
        "floor": floor,
        "run_hash": run_hash,
        "_meta": {"username": None, "user_id": None, "hidden": False, **meta},
    }


def _staging(tmp_path, pages, page_next):
    staging = tmp_path / "lake" / "staging"
    for i, rows in enumerate(pages):
        _page(staging / f"{i:05d}.jsonl.gz", rows)
    (staging / "state.json").write_text(json.dumps({"page_next": page_next}))
    return staging


def test_only_final_pages_go_up_and_only_once(lab, tmp_path):
    staging = _staging(tmp_path, [[_run("a")], [_run("b")], [_run("c")]], 2)
    s3 = FakeS3()
    assert lab.archive.upload_pages(s3, "lake", staging) == {
        "pages_uploaded": 2,
        "pages_changed": 0,
    }
    assert sorted(s3.objects) == [
        "archive/runs/00000.jsonl.gz",
        "archive/runs/00001.jsonl.gz",
    ]
    assert lab.archive.upload_pages(s3, "lake", staging)["pages_uploaded"] == 0


def test_no_state_file_means_nothing_is_final(lab, tmp_path):
    staging = tmp_path / "lake" / "staging"
    _page(staging / "00000.jsonl.gz", [_run("a")])
    assert lab.archive.final_pages(staging) == []


def test_page_hashes_reads_the_runs_own_hash(lab, tmp_path):
    path = tmp_path / "p.jsonl.gz"
    _page(path, [{"nested": {"run_hash": "inner"}, **_run("outer")}])
    assert list(lab.archive.page_hashes(path)) == ["outer"]


def test_backfill_notes_archived_runs_gone_from_mongo(lab, tmp_path):
    rows = [_run(f"r{i}") for i in range(40)]
    staging = _staging(tmp_path, [rows], 1)
    db = FakeDB(runs=FakeColl([{"_id": f"r{i}"} for i in range(1, 40)]))
    assert lab.archive.backfill_deletions(db, staging) == 1
    assert set(db[runs_db_mongo.RUN_DELETIONS].docs) == {"r0"}
    assert db[runs_db_mongo.RUN_DELETIONS].docs["r0"]["source"] == "backfill"
    assert lab.archive.backfill_deletions(db, staging) == 0


def test_backfill_refuses_a_partial_mongo_read(lab, tmp_path):
    staging = _staging(tmp_path, [[_run(f"r{i}") for i in range(10)]], 1)
    db = FakeDB(runs=FakeColl([{"_id": "r1"}]))
    with pytest.raises(RuntimeError):
        lab.archive.backfill_deletions(db, staging)
    assert db[runs_db_mongo.RUN_DELETIONS].docs == {}


def test_meta_dump_skips_runs_and_big_collections_and_keeps_four(lab, tmp_path):
    s3 = FakeS3()
    when = datetime.datetime(2026, 12, 1)
    db = FakeDB(
        users=FakeColl([{"_id": ObjectId(), "username": "peter", "created_at": when}]),
        runs=FakeColl([{"_id": "a"}]),
        run_blobs=FakeColl([{"_id": "a"}]),
        replays=FakeColl([{"_id": "a"}], size=10 * 1024**3),
    )
    work = tmp_path / "work"
    work.mkdir()
    for day in range(1, 7):
        out = lab.archive.dump_meta(s3, "lake", db, work, datetime.date(2026, 12, day))
    assert out["collections"] == {"users": 1}
    assert out["skipped"] == {"replays": 10 * 1024**3}
    dates = {k.split("/")[2] for k in s3.objects if k.startswith("archive/meta/2026")}
    assert dates == {"2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06"}
    assert lab.archive._meta_due(s3, "lake", datetime.date(2026, 12, 12)) is False
    assert lab.archive._meta_due(s3, "lake", datetime.date(2026, 12, 13)) is True

    dump = tmp_path / "restore"
    lab.restore.download(dump, client=s3)
    target = FakeDB()
    assert lab.restore.restore_meta(dump / "meta" / "2026-12-06", target) == {
        "users": 1
    }
    (restored,) = target["users"].docs.values()
    assert restored == next(iter(db["users"].docs.values()))
    assert lab.restore.restore_meta(dump / "meta" / "2026-12-06", target) == {
        "users": "skipped: not empty"
    }


def test_restore_takes_the_last_copy_and_skips_deleted_runs(lab, tmp_path):
    owner = str(ObjectId())
    root = tmp_path / "restore"
    _page(
        root / "runs" / "00000.jsonl.gz",
        [_run("a", floor=1), _run("b"), _run("gone")],
    )
    _page(
        root / "runs" / "00001.jsonl.gz",
        [_run("a", floor=9, username="peter", user_id=owner, hidden=True), _run("c")],
    )
    _page(root / "deleted.jsonl.gz", [{"run_hash": "gone"}])
    coll = FakeColl([{"_id": "c"}])
    submitted: list[dict] = []

    def submit(blob, username=None, verified=True):
        submitted.append(blob)
        h = "a" if blob["floor"] == 9 else "b"
        coll.docs[h] = {"_id": h}
        return {"success": True, "run_hash": h}

    counts = lab.restore.restore_runs(root, coll=coll, submit=submit)
    assert counts == {"restored": 2, "existing": 1, "failed": 0, "rehashed": 0}
    assert [b["floor"] for b in submitted] == [1, 9]
    assert all("_meta" not in b and "run_hash" not in b for b in submitted)
    assert coll.docs["a"] == {
        "_id": "a",
        "user_id": ObjectId(owner),
        "username": "peter",
        "hidden": True,
    }
    assert lab.restore.restore_runs(root, coll=coll, submit=submit)["existing"] == 3


def test_archive_run_uploads_pages_deletions_sidecars_and_a_first_dump(lab, tmp_path):
    _staging(tmp_path, [[_run("a")]], 1)
    lake = tmp_path / "lake"
    _page(lake / "excluded_current.jsonl.gz", [{"run_hash": "x"}])
    when = datetime.datetime(2026, 12, 2, tzinfo=datetime.timezone.utc)
    db = FakeDB(
        run_deletions=FakeColl([{"_id": "z", "deleted_at": when, "source": "owner"}])
    )
    s3 = FakeS3()
    out = lab.archive.run(client=s3, db=db)
    assert out["pages_uploaded"] == 1 and out["deleted"] == 1 and out["sidecars"] == 1
    assert "meta" in out
    assert "archive/state/excluded_current.jsonl.gz" in s3.objects
    deleted = gzip.decompress(s3.objects["archive/deleted.jsonl.gz"]).decode()
    assert json.loads(deleted) == {
        "run_hash": "z",
        "deleted_at": "2026-12-02T00:00:00+00:00",
        "source": "owner",
    }
    assert "meta" not in lab.archive.run(client=s3, db=db)


def test_both_delete_paths_note_the_run(monkeypatch, tmp_path):
    noted: list[tuple] = []
    monkeypatch.setattr(
        runs_db_mongo,
        "record_run_deletion",
        lambda h, src, db=None: noted.append((h, src)),
    )

    class Coll:
        def __init__(self, docs):
            self.docs = docs

        def delete_one(self, query):
            return SimpleNamespace(
                deleted_count=int(self.docs.pop(query["_id"], 0) != 0)
            )

        def delete_many(self, query):
            return SimpleNamespace(deleted_count=0)

        def find(self, *a, **k):
            return []

    runs = Coll({"abc": {"_id": "abc"}})
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: runs)
    monkeypatch.setattr(runs_db_mongo, "_blob_collection", lambda: Coll({}))
    monkeypatch.setattr(runs_db_mongo, "_data_dir", tmp_path)
    monkeypatch.setattr(runs_db_mongo, "bump_stats_counters", lambda *a, **k: None)
    monkeypatch.setattr(runs_db_mongo, "evict_run_pages", lambda *a: None)
    monkeypatch.setattr(
        runs_db_mongo.player_stats_cache, "forget_owners", lambda *a: None
    )
    assert runs_db_mongo._remove_run({"_id": "abc", "hidden": False})

    db = {"runs": Coll({}), "run_blobs": Coll({})}
    monkeypatch.setattr(admin_db, "_enabled", lambda: True)
    monkeypatch.setattr(admin_db, "_db", lambda: db)
    admin_db.delete_run("def", tmp_path)
    assert noted == [("abc", "owner"), ("def", "admin")]


def test_a_failed_note_never_blocks_the_delete(monkeypatch):
    def boom():
        raise RuntimeError("mongo down")

    monkeypatch.setattr(runs_db_mongo, "_get_collection", boom)
    runs_db_mongo.record_run_deletion("abc", "owner")
