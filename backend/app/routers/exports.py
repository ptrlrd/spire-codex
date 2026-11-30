import base64
import gzip
import logging
import io
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import bson
import orjson
from bson.codec_options import CodecOptions
from bson.raw_bson import RawBSONDocument
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from pymongo import ASCENDING
from pymongo.errors import ExecutionTimeout

from ..dependencies import VALID_LANGUAGES, shared_limiter
from ..services import rate_limit_config
from ..metrics import data_exports, run_export_pages, run_exports
from ..services.data_service import DATA_DIR
from ..services.official_content import LIVE_CAST

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/exports", tags=["Exports"])

limiter = shared_limiter

ENTITY_FILES = [
    "cards",
    "relics",
    "potions",
    "characters",
    "monsters",
    "powers",
    "events",
    "encounters",
    "enchantments",
    "keywords",
    "intents",
    "orbs",
    "afflictions",
    "modifiers",
    "achievements",
    "epochs",
]

_RUNS_DIR = (
    Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parents[3] / "data"))
    / "runs"
)

OFFICIAL_CHARACTERS = LIVE_CAST

# Upper bound on a single page so one request can't ask for the whole corpus
# while still claiming the cheap (paginated) rate-limit cost.
MAX_PAGE_LIMIT = 50000
PAGE_QUERY_TIMEOUT_MS = 60_000
UNBOUNDED_QUERY_TIMEOUT_MS = 120_000
GZIP_LEVEL = 6
BLOB_BATCH = 300
_RAW_CODEC = CodecOptions(document_class=RawBSONDocument)

VERSION_RE = re.compile(r"^v\d+(\.\d+)*(-rc\.\d+)?$")


def _parse_iso(value: str, field: str) -> datetime:
    """Parse an ISO-8601 timestamp param into an aware UTC datetime (400 on
    malformed input). Naive timestamps are assumed UTC."""
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"invalid {field}: expected an ISO-8601 timestamp"
        )
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _encode_cursor(submitted_at, run_hash: str) -> str:
    """Encode a keyset position as an opaque, URL-safe token. Runs missing a
    submitted_at sort first, encoded with an empty timestamp.

    submitted_at is normally a datetime (or None). Legacy runs imported from the
    old SQLite store can still hold it as a string, which has no isoformat() and
    used to crash here, 500-ing the whole page. Coerce anything non-datetime to
    text so a page boundary never raises. A one-time backfill converted those
    strings to real dates so the keyset walk covers the whole corpus; any
    straggler boundary just reads as its raw timestamp."""
    if submitted_at is None:
        sa = ""
    elif hasattr(submitted_at, "isoformat"):
        sa = submitted_at.isoformat()
    else:
        sa = str(submitted_at)
    return base64.urlsafe_b64encode(f"{sa}|{run_hash}".encode("utf-8")).decode("ascii")


def _decode_cursor(token: str):
    """Decode an X-Next-Cursor token back into (submitted_at|None, run_hash).
    400 on a malformed token. binascii.Error subclasses ValueError, so a bad
    base64 payload is covered too."""
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        sa_str, run_hash = raw.split("|", 1)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="invalid cursor")
    submitted_at = _parse_iso(sa_str, "cursor") if sa_str else None
    return submitted_at, run_hash


def _version_param(
    version: str | None = Query(
        None,
        description="Game version (build_id) to export, e.g. v0.111.0.",
    ),
) -> str | None:
    """Validate `version` as a dependency so a malformed value 400s during
    dependency resolution, before the rate limiter charges the request, in the
    same phase as the window/cursor params in `_page_params`."""
    if version is not None and not VERSION_RE.match(version):
        raise HTTPException(
            status_code=400, detail="version must look like v0.111.0 or v0.111.0-rc.1"
        )
    return version


def _build_match(start, end, cursor, version: str | None = None) -> dict:
    """Mongo filter for the export: official runs (an official character in
    the official ascension range; A11+ is modded), an optional half-open
    [start, end) submitted_at window, an optional keyset continuation
    strictly after `cursor`'s (submitted_at, _id), and an optional
    `build_id` pin (indexed) when exporting one game version."""
    clauses: list[dict] = [
        {"character": {"$in": list(OFFICIAL_CHARACTERS)}},
        {"ascension": {"$gte": 0, "$lte": 10}},
        {"hidden": {"$ne": True}},
    ]
    if version is not None:
        clauses.append({"build_id": version})

    range_q: dict = {}
    if start is not None:
        range_q["$gte"] = start
    if end is not None:
        range_q["$lt"] = end

    if cursor is not None:
        sa, run_hash = cursor
        if sa is None:
            # Still inside the leading null/missing-submitted_at block: take
            # the remaining nulls by _id, then everything with a timestamp.
            clauses.append(
                {
                    "$or": [
                        {"submitted_at": None, "_id": {"$gt": run_hash}},
                        {"submitted_at": {"$ne": None}},
                    ]
                }
            )
        else:
            # Planner-friendly keyset: the window's lower bound moves up to
            # the cursor timestamp (one index-boundable range on the
            # (submitted_at, _id) index) and the $or only trims the boundary
            # instant. The previous shape (the start range AND a full keyset
            # $or) lost the index once the window spanned enough rows and
            # collection-scanned into the gateway timeout (2026-08-31 user
            # report: start + cursor timed out, either alone was fine).
            if start is None or sa >= start:
                range_q["$gte"] = sa
            clauses.append(
                {"$or": [{"submitted_at": {"$gt": sa}}, {"_id": {"$gt": run_hash}}]}
            )

    if range_q:
        clauses.append({"submitted_at": range_q})

    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def _page_rows(start, end, cursor, limit, version: str | None = None):
    """Return (ordered_hashes, next_cursor, tokens). Runs are ordered by
    (submitted_at, _id); next_cursor is None unless a bounded page is full
    and at least one more run follows it. `version` pins the match to one
    build_id. tokens maps each run hash of a bounded page to its player
    token, read in the same pass because the match already loads those run
    documents. An unbounded pull gets None and looks tokens up per batch
    while streaming, so its memory stays flat."""
    from ..services.player_token import player_token
    from ..services.runs_db_mongo import _get_collection

    projection = {"_id": 1, "submitted_at": 1}
    if limit is not None:
        projection.update({"username": 1, "user_id": 1, "steam_id": 1})
    coll = _get_collection()
    finder = coll.find(
        _build_match(start, end, cursor, version),
        projection,
        no_cursor_timeout=True,
    ).sort([("submitted_at", ASCENDING), ("_id", ASCENDING)])
    if limit is not None:
        finder = finder.limit(limit + 1)  # one extra row probes for a next page
    finder = finder.max_time_ms(
        PAGE_QUERY_TIMEOUT_MS if limit is not None else UNBOUNDED_QUERY_TIMEOUT_MS
    )
    try:
        docs = list(finder)
    except ExecutionTimeout:
        raise HTTPException(
            status_code=503,
            detail="export page took too long, retry with a smaller limit or window",
            headers={"Retry-After": "60"},
        ) from None
    finally:
        finder.close()

    next_cursor = None
    if limit is not None and len(docs) > limit:
        docs = docs[:limit]
        last = docs[-1]
        next_cursor = _encode_cursor(last.get("submitted_at"), last["_id"])
    tokens = None
    if limit is not None:
        tokens = {doc["_id"]: player_token(doc) for doc in docs}
    return [doc["_id"] for doc in docs], next_cursor, tokens


def _page_params(
    start: str | None = Query(
        None, description="Inclusive lower bound on submitted_at (ISO-8601)."
    ),
    end: str | None = Query(
        None, description="Exclusive upper bound on submitted_at (ISO-8601)."
    ),
    cursor: str | None = Query(
        None,
        description="Opaque keyset token from a prior page's X-Next-Cursor header.",
    ),
):
    """Parse the window/cursor params as a dependency. Dependencies resolve
    before the rate-limit decorator charges the request, so a malformed value
    400s without spending budget — the same phase FastAPI validates ``limit``
    in. Parsed inside the handler these would be charged first (60 for an
    unbounded request), letting a few junk requests lock an IP out."""
    return (
        _parse_iso(start, "start") if start else None,
        _parse_iso(end, "end") if end else None,
        _decode_cursor(cursor) if cursor else None,
    )


LAKE_DIR = Path(os.environ.get("LAKE_DIR", "/lake"))
DUMP_NAME = "runs_export.jsonl.gz"
DUMP_MANIFEST = "runs_export.json"
DUMP_PATH = "/exports/runs-latest.jsonl.gz"


def dump_manifest() -> dict | None:
    """The daily full-corpus dump's manifest, when the serving box has pulled
    one alongside the dump itself; None means the streaming path still owes
    the full export."""
    try:
        if not (LAKE_DIR / DUMP_NAME).exists():
            return None
        return json.loads((LAKE_DIR / DUMP_MANIFEST).read_text(encoding="utf-8"))
    except Exception:
        return None


def _dump_hint_headers(version: str | None) -> dict[str, str]:
    """Headers that point a walk starting at the beginning at the static file
    holding the same runs, and say how far that file reaches."""
    manifest = dump_manifest()
    if manifest is None:
        return {}
    if version is None:
        entry, url = manifest, DUMP_PATH
    else:
        entry = (manifest.get("versions") or {}).get(version) or {}
        url = entry.get("url")
    if not url:
        return {}
    headers = {"X-Export-Dump": str(url)}
    if manifest.get("generated_at"):
        headers["X-Export-Generated-At"] = str(manifest["generated_at"])
    if entry.get("data_through"):
        headers["X-Export-Data-Through"] = str(entry["data_through"])
    return headers


def _export_cost(request: Request) -> int:
    """Rate-limit cost: a bounded (paginated) pull is cheap; an unbounded full
    dump stays rare. 60 against the 120/hour bucket reproduces the historical
    2/hour ceiling for the full export."""
    return 1 if request.query_params.get("limit") else 60


def _read_file_blob(run_hash: str) -> dict | None:
    run_file = _RUNS_DIR / f"{run_hash}.json"
    try:
        return json.loads(run_file.read_text(encoding="utf-8").strip())
    except Exception:
        # Missing file, bad bytes, bad JSON — the caller skips this run.
        return None


def _player_tokens(hashes: list[str]) -> dict[str, str | None]:
    """run_hash -> pseudonymous player token for one export batch. The raw
    blob carries no account identity, so this is the only place it enters the
    export, already hashed."""
    from ..services.player_token import player_token
    from ..services.runs_db_mongo import _get_collection

    docs = _get_collection().find(
        {"_id": {"$in": hashes}}, {"username": 1, "user_id": 1, "steam_id": 1}
    )
    return {doc["_id"]: player_token(doc) for doc in docs}


def _raw_blobs(hashes: list[str]) -> dict[str, bytes]:
    """Undecoded blob BSON by run hash, one round trip per batch. The stream
    decodes each run only when it writes it, so a batch never sits in memory
    as hundreds of decoded documents for the garbage collector to walk."""
    from ..services.runs_db_mongo import _blob_collection

    coll = _blob_collection().with_options(codec_options=_RAW_CODEC)
    out: dict[str, bytes] = {}
    for doc in coll.find({"_id": {"$in": hashes}}, {"blob": 1}).batch_size(
        max(2, len(hashes))
    ):
        blob = doc.get("blob")
        if isinstance(blob, RawBSONDocument):
            out[doc["_id"]] = blob.raw
    return out


def _dump_line(obj: dict) -> bytes:
    try:
        return orjson.dumps(obj)
    except TypeError:
        return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def _stream_runs_jsonl(hashes, page_tokens: dict | None = None):
    """Gzipped JSONL of the requested runs: Mongo blobs first (the canonical
    store, batched like _BlobProvider), per-run file fallback for anything
    not there. Every per-run failure SKIPS instead of raising: an exception
    mid-generator used to kill the stream after the 200 was already sent,
    handing clients a silently truncated file (found 2026-08-25 when a
    poison run aborted a 50k-page export 236 lines in). page_tokens is the
    player token per run hash when the page query already read them; without
    it each batch looks its own up."""
    buf = io.BytesIO()
    gz = gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=GZIP_LEVEL)
    written = skipped = 0

    for i in range(0, len(hashes), BLOB_BATCH):
        batch = hashes[i : i + BLOB_BATCH]
        fetched: dict[str, bytes] = {}
        tokens: dict = page_tokens or {}
        try:
            fetched = _raw_blobs(batch)
            if page_tokens is None:
                tokens = _player_tokens(batch)
        except Exception as e:
            # SQLite dev mode or a Mongo hiccup: files still serve below.
            logger.warning(
                "run export: blob batch read failed, %d runs left to file fallback: %s",
                len(batch),
                e,
            )
            fetched = {}
        for run_hash in batch:
            try:
                raw = fetched.pop(run_hash, None)
                obj = (bson.decode(raw) if raw else None) or _read_file_blob(run_hash)
                if obj is None:
                    skipped += 1
                    continue
                # The blob has no identifier of its own (the hash is
                # derived), so stamp it in — consumers link back to
                # /runs/<run_hash> with it.
                obj["run_hash"] = run_hash
                obj["player_token"] = tokens.get(run_hash)
                gz.write(_dump_line(obj))
                gz.write(b"\n")
                written += 1
            except Exception:
                skipped += 1
                continue
            if buf.tell() > 65536:
                gz.flush()
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()

    gz.close()
    if skipped:
        logger.warning("run export: wrote %d, skipped %d", written, skipped)
    tail = buf.getvalue()
    if tail:
        yield tail


# Declared BEFORE the /{lang} route so FastAPI matches the literal
# path "runs" instead of treating it as a language code.
@router.get("/runs")
@limiter.limit(
    rate_limit_config.endpoint_limit("exports.export_runs", "120/hour"),
    cost=_export_cost,
)
def export_runs(
    request: Request,
    limit: int | None = Query(
        None,
        ge=1,
        le=MAX_PAGE_LIMIT,
        description="Max runs in this page. Omit for the full (unbounded) export.",
    ),
    page: tuple = Depends(_page_params),
    version: str | None = Depends(_version_param),
):
    """Bulk export of submitted runs as gzipped JSONL.

    Each line is the full raw game JSON as submitted by the client,
    including players, map_point_history, acts, deck, relics, and
    card_choices, plus ``run_hash`` and ``player_token``: a stable
    pseudonymous id for the submitting account (same token across renames,
    not reversible, ``null`` on anonymous runs). Only runs with official
    characters are included.

    Runs are ordered by ``(submitted_at, _id)``. With no params the response
    is the full corpus, served as a redirect to the daily dump (see the last
    note below). To pull it in reliable chunks:

    * ``limit=N`` bounds the page to N runs. When more runs follow, the
      response carries an ``X-Next-Cursor`` header; pass it back as
      ``cursor=`` to fetch the next page. The ascending order means runs
      submitted *during* a long bootstrap sort after the cursor, so a
      forward pager never misses them.
    * ``start`` / ``end`` restrict to a half-open ``[start, end)``
      submitted_at window (e.g. an incremental "everything since my last
      sync"). Combine with ``limit`` to also bound each page.
    * ``version=v0.111.0`` narrows the export to one game patch. Alone, it
      redirects to that patch's static file from the manifest's ``versions``
      map (``/exports/runs-v0.111.0.jsonl.gz``; 404 when the manifest has no
      such version). Combined with ``limit`` / ``start`` / ``end`` /
      ``cursor`` it filters the paged pull on the indexed ``build_id``
      instead, so one patch can also be walked in pages.

    Consumer notes:

    * Terminate a paged walk on the **absence of ``X-Next-Cursor``**, never on
      "fewer lines than ``limit``": a page is ``limit`` *runs*, but the streamed
      line count can differ (missing/unreadable run files are skipped, and a
      multiplayer run emits one raw line per player).
    * The cursor does **not** embed the window, so keep ``start`` / ``end``
      constant across a paged sequence.
    * ``start`` / ``end`` filter on ``submitted_at``, so they exclude legacy
      runs that have no ``submitted_at``. Omit both to receive the whole corpus.
    * ``X-Next-Cursor`` is in the CORS ``Access-Control-Expose-Headers`` list,
      so browser clients can read it too; non-browser clients never needed it.
    * A request that runs too long returns ``503`` with ``Retry-After: 60``.
      It is not the end of the data: retry the same ``cursor`` after the
      delay, or with a smaller ``limit`` or window.
    * The first page of a walk (no ``cursor``, no ``start``) carries
      ``X-Export-Dump`` when a static file already holds those runs: the full
      dump, or the per-version file when ``version`` is set. Downloading it
      once is far cheaper than paging the same runs. ``X-Export-Data-Through``
      (also ``data_through`` in the manifest) is the newest ``submitted_at``
      in that file; page on from there with ``start=`` set to it and drop any
      ``run_hash`` already seen.
    * With no params at all the response is a 302 to the daily static dump
      (``/exports/runs-latest.jsonl.gz``, built once a day, same line shape);
      ``/api/exports/runs/manifest`` says when it was generated. Only until
      the first dump exists does the bare call still stream the corpus live.
    """
    start_dt, end_dt, cursor_key = page

    (run_export_pages if limit is not None else run_exports).inc()
    if limit is None and start_dt is None and end_dt is None and cursor_key is None:
        manifest = dump_manifest()
        if manifest is not None:
            if version is None:
                return RedirectResponse(
                    DUMP_PATH,
                    status_code=302,
                    headers={
                        "Cache-Control": "no-store",
                        "X-Export-Generated-At": str(
                            manifest.get("generated_at") or ""
                        ),
                        "X-Export-Runs": str(manifest.get("runs") or ""),
                    },
                )
            entry = (manifest.get("versions") or {}).get(version)
            if entry is not None:
                return RedirectResponse(
                    entry["url"],
                    status_code=302,
                    headers={
                        "Cache-Control": "no-store",
                        "X-Export-Generated-At": str(
                            manifest.get("generated_at") or ""
                        ),
                        "X-Export-Runs": str(entry.get("runs") or ""),
                    },
                )
            raise HTTPException(status_code=404, detail="no export for version")
        if version is not None:
            raise HTTPException(status_code=404, detail="no export for version")
    hashes, next_cursor, tokens = _page_rows(
        start_dt, end_dt, cursor_key, limit, version
    )

    headers = {
        "Content-Disposition": 'attachment; filename="spire-codex-runs.jsonl.gz"',
        "Cache-Control": "no-store",
    }
    if next_cursor is not None:
        headers["X-Next-Cursor"] = next_cursor
    if cursor_key is None and start_dt is None:
        headers.update(_dump_hint_headers(version))

    return StreamingResponse(
        _stream_runs_jsonl(hashes, tokens),
        media_type="application/gzip",
        headers=headers,
    )


@router.get("/runs/manifest")
def export_runs_manifest():
    """When the daily full-corpus dump was generated, how many runs it holds,
    where to fetch it, and the per-version files under ``versions`` (newest
    first). ``data_through`` is the newest ``submitted_at`` a file holds, the
    ``start`` to page on from. 404 until the first dump has been published."""
    manifest = dump_manifest()
    if manifest is None:
        raise HTTPException(status_code=404, detail="no full export published yet")
    return {**manifest, "url": DUMP_PATH}


@router.get("/{lang}")
@limiter.limit(rate_limit_config.endpoint_limit("exports.export_language", "10/hour"))
def export_language(lang: str, request: Request):
    if lang not in VALID_LANGUAGES:
        lang = "eng"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for entity in ENTITY_FILES:
            filepath = DATA_DIR / lang / f"{entity}.json"
            if filepath.exists():
                zf.write(filepath, f"{entity}.json")
    buf.seek(0)
    data_exports.labels(lang=lang).inc()
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="spire-codex-{lang}.zip"'
        },
    )
