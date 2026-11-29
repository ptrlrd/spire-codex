"""Replay upload, playback, and removal. See services/replays_db.py."""

import json
import os
import re

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from ..dependencies import shared_limiter
from ..services import rate_limit_config
from ..services import competitive_starts
from ..services import replays_db
from ..services.auth_jwt import require_user
from ..services.replays_db import MAX_GZ_BYTES, ReplayRejected

router = APIRouter(prefix="/api/runs", tags=["Runs"])
limiter = shared_limiter
CACHE_CONTROL = "public, no-cache"


_ENTITY_TAG = r'(?:W/)?"[^"]*"'
_ENTITY_TAG_LIST = re.compile(rf"\s*{_ENTITY_TAG}(?:\s*,\s*{_ENTITY_TAG})*\s*")
_ENTITY_TAG_VALUE = re.compile(r'(?:W/)?"([^"]*)"')


def _etag_matches(header: str | None, etag: str) -> bool:
    """RFC 9110 If-None-Match for GET: a list of quoted entity tags (commas
    are legal inside a tag, so parse tags rather than split), weak
    comparison, and the * wildcard. A malformed header never matches."""
    if not header:
        return False
    if header.strip() == "*":
        return True
    if not _ENTITY_TAG_LIST.fullmatch(header):
        return False
    bare = etag.strip('"')
    return any(tag == bare for tag in _ENTITY_TAG_VALUE.findall(header))


async def _read_capped(request: Request, cap: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > cap:
        raise HTTPException(status_code=413, detail=f"Replay over {cap // 1024} KB")
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > cap:
                raise HTTPException(
                    status_code=413, detail=f"Replay over {cap // 1024} KB"
                )
            chunks.append(chunk)
    except ClientDisconnect:
        raise HTTPException(status_code=499, detail="Client closed the upload")
    return b"".join(chunks)


def _raise(e: ReplayRejected) -> None:
    raise HTTPException(
        status_code=e.status, detail={"code": e.code, "message": e.detail}
    )


def _gzip_body(request: Request, body: bytes) -> None:
    encoding = request.headers.get("content-encoding", "").lower()
    if encoding not in ("", "gzip") or not body.startswith(replays_db.GZIP_MAGIC):
        raise HTTPException(status_code=415, detail="Body must be gzip NDJSON")


def _with_url(result: dict) -> dict:
    site_base = os.environ.get("PUBLIC_SITE_BASE", "https://spire-codex.com").rstrip(
        "/"
    )
    result["url"] = f"{site_base}/runs/{result['run_hash']}/replay"
    return result


@router.post("/competitive/start", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("replays.competitive_start", "30/minute")
)
async def competitive_start(request: Request):
    """The mod reports that a run began with competitive mode on, so a run
    that never sends a clean replay still counts as a competitive loss."""
    user = require_user(request)
    raw = await _read_capped(request, 4096)
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be JSON")
    try:
        return await run_in_threadpool(competitive_starts.record_start, user, body)
    except competitive_starts.BadStart as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/replay", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("replays.upload_bare", "30/minute"))
async def upload_replay_by_header(request: Request):
    """Store a gzipped NDJSON replay without naming the run. The run is found
    among your uploaded runs from the replay's own seed and start time."""
    user = require_user(request)
    body = await _read_capped(request, MAX_GZ_BYTES)
    _gzip_body(request, body)
    try:
        result = await run_in_threadpool(replays_db.accept_upload_by_header, body, user)
    except ReplayRejected as e:
        _raise(e)
    return _with_url(result)


@router.post("/{run_hash}/replay", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("replays.upload", "30/minute"))
async def upload_replay(run_hash: str, request: Request):
    """Store the gzipped NDJSON replay for a run you own. Upload the .run
    first; the replay is matched against it and rejected on mismatch."""
    user = require_user(request)
    body = await _read_capped(request, MAX_GZ_BYTES)
    _gzip_body(request, body)
    try:
        result = await run_in_threadpool(replays_db.accept_upload, run_hash, body, user)
    except ReplayRejected as e:
        _raise(e)
    return _with_url(result)


@router.get("/{run_hash}/replay", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("replays.get", "120/minute"))
async def get_replay(run_hash: str, request: Request):
    """The stored replay, served as the original gzip bytes."""
    visible = await run_in_threadpool(replays_db.replay_visible, run_hash)
    if not visible:
        raise HTTPException(status_code=404, detail="Replay not found")
    sha = await run_in_threadpool(replays_db.replay_sha, run_hash)
    if sha is None:
        raise HTTPException(status_code=404, detail="Replay not found")
    etag = f'"{sha}"'
    cache = {"ETag": etag, "Cache-Control": CACHE_CONTROL, "Vary": "Accept-Encoding"}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=cache)
    found = await run_in_threadpool(replays_db.get_replay_bytes, run_hash)
    if found is None:
        raise HTTPException(status_code=404, detail="Replay not found")
    data, sha = found
    return Response(
        content=data,
        media_type="application/x-ndjson",
        headers={**cache, "Content-Encoding": "gzip"},
    )


@router.delete("/{run_hash}/replay", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("replays.delete", "30/minute"))
async def delete_replay(run_hash: str, request: Request):
    """Remove the replay for a run you own (signed-in owner only)."""
    user = require_user(request)
    try:
        removed = await run_in_threadpool(replays_db.delete_replay, run_hash, user)
    except ReplayRejected as e:
        _raise(e)
    return {"success": True, "removed": removed}
