"""Cache entries that expire when their source data changes.

An entry is stored with the stamp of the data it was built from and only
counts as a hit while the caller's current stamp matches, so the TTL is a
ceiling rather than the freshness mechanism. A stamp is whatever identifies
the data: a file mtime, or an epoch token kept in Redis that writers replace
when they change the data. Read the stamp before reading the data, so an
entry built across a change carries the old stamp and is ignored.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from ..metrics import cache_errors, cache_hits, cache_misses
from . import cache

LEADERBOARD = "leaderboard"

_STAMP = "_stamp"
_DATA = "data"


def _epoch_key(name: str) -> str:
    return f"epoch:{name}"


def release_stamp(generation: float | str | None) -> str | None:
    """Stamp for data identified by `generation` (a file mtime), tied to the
    running build so a deploy that changes a payload's shape starts clean."""
    if generation is None:
        return None
    return f"{os.environ.get('GIT_SHA', '')}:{generation!r}"


def new_token() -> str:
    return uuid.uuid4().hex


def epoch(name: str) -> str | None:
    """The current token for `name`, minted on first use. None when Redis is
    off or failing, in which case callers skip the stamped cache."""
    client = cache.raw_client()
    if client is None:
        return None
    key = _epoch_key(name)
    try:
        token = client.get(key)
        if token is None:
            client.set(key, new_token(), nx=True)
            token = client.get(key)
        return token
    except Exception:
        cache_errors.labels(namespace="epoch", operation="get").inc()
        return None


def bump(name: str, token: str | None = None) -> None:
    """Replace the token for `name`, which turns every entry stamped with
    the old one into a miss."""
    client = cache.raw_client()
    if client is None:
        return
    try:
        client.set(_epoch_key(name), token or new_token())
    except Exception:
        cache_errors.labels(namespace="epoch", operation="set").inc()


def stamped_key(key: str) -> str:
    """Where the stamped entry for `key` lives. Kept apart from the plain
    key so code that reads plain values never meets a stamped one."""
    return f"{key}:@"


def _decode(raw: Any, ns: str) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        cache_errors.labels(namespace=ns, operation="decode").inc()
        return None


def get(key: str, stamp: str | None) -> Any:
    """The cached value for `key`, or None. A plain entry (a prewarmed or
    short-TTL one written with cache.set_json) is served as it stands; the
    stamped entry only while `stamp` matches the one it was stored with."""
    client = cache.raw_client()
    if client is None:
        return None
    ns = key.split(":", 1)[0]
    keys = [key] if stamp is None else [key, stamped_key(key)]
    try:
        raws = client.mget(keys)
    except Exception:
        cache_errors.labels(namespace=ns, operation="get").inc()
        return None
    plain = _decode(raws[0], ns)
    if plain is not None:
        cache_hits.labels(namespace=ns).inc()
        return plain
    entry = _decode(raws[1], ns) if stamp is not None else None
    if isinstance(entry, dict) and entry.get(_STAMP) == stamp and _DATA in entry:
        cache_hits.labels(namespace=ns).inc()
        return entry[_DATA]
    cache_misses.labels(namespace=ns).inc()
    return None


def put(key: str, value: Any, stamp: str | None, ttl_seconds: int) -> None:
    """Store `value` stamped with `stamp`. Without a stamp nothing is stored,
    because the entry could never be told apart from a stale one."""
    if stamp is None:
        return
    cache.set_json(stamped_key(key), {_STAMP: stamp, _DATA: value}, ttl_seconds)


def text_key(key: str) -> str:
    """Where the stamped text entry for `key` lives: the stamp, a newline,
    then the text exactly as stored, so a hit never decodes it."""
    return f"{key}:@t"


def get_text(key: str, stamp: str | None) -> str | None:
    """The text stored for `key` while `stamp` matches the one it was
    stored with, else None."""
    client = cache.raw_client()
    if client is None or stamp is None:
        return None
    ns = key.split(":", 1)[0]
    try:
        raw = client.get(text_key(key))
    except Exception:
        cache_errors.labels(namespace=ns, operation="get").inc()
        return None
    head = f"{stamp}\n"
    if isinstance(raw, str) and raw.startswith(head):
        cache_hits.labels(namespace=ns).inc()
        return raw[len(head) :]
    cache_misses.labels(namespace=ns).inc()
    return None


def put_text(
    key: str, text: str, stamp: str | None, ttl_seconds: int, client: Any = None
) -> None:
    """Store `text` stamped with `stamp`; nothing without a stamp. `client`
    lets a background writer use its own connection."""
    if stamp is None:
        return
    client = client or cache.raw_client()
    if client is None:
        return
    try:
        client.set(text_key(key), f"{stamp}\n{text}", ex=ttl_seconds)
    except Exception:
        cache_errors.labels(namespace=key.split(":", 1)[0], operation="set").inc()


def text_ttl(key: str, stamp: str | None, client: Any = None) -> int:
    """Seconds the text entry for `key` has left while it carries `stamp`,
    0 when it is missing or stamped otherwise. Reads the stamp only."""
    if stamp is None:
        return 0
    client = client or cache.raw_client()
    if client is None:
        return 0
    name = text_key(key)
    head = f"{stamp}\n"
    try:
        if client.getrange(name, 0, len(head.encode()) - 1) != head:
            return 0
        return max(0, int(client.ttl(name)))
    except Exception:
        cache_errors.labels(namespace=key.split(":", 1)[0], operation="get").inc()
        return 0
