"""Redis cache for one player's own stats reads.

Each player gets one hash per identity (account id, SteamID64). Every write
to that player's runs drops the whole hash, and the TTL is only a backstop.
A read that was computing while a write landed must not put its stale answer
back, so a store only goes through while the hash still carries the token the
read opened it with.

Fail-safe like the app cache: Redis unset, down or slow reads as a miss and
the value is computed directly.
"""

from __future__ import annotations

import json
import secrets
from typing import Any, Callable, Iterable

from ..metrics import cache_errors, cache_hits, cache_misses
from . import cache as app_cache

NAMESPACE = "player_stats"
TTL_SECONDS = 3600
_TOKEN_FIELD = "_token"


def user_key(user_id: Any) -> str:
    return f"{NAMESPACE}:u:{user_id}"


def steam_key(steam_id: Any) -> str:
    return f"{NAMESPACE}:s:{steam_id}"


def _error(operation: str) -> None:
    cache_errors.labels(namespace=NAMESPACE, operation=operation).inc()


def _open(client: Any, key: str) -> str | None:
    try:
        pipe = client.pipeline(transaction=True)
        pipe.hsetnx(key, _TOKEN_FIELD, secrets.token_hex(8))
        pipe.ttl(key)
        pipe.hget(key, _TOKEN_FIELD)
        _, ttl, token = pipe.execute()
        if ttl is not None and ttl < 0:
            client.expire(key, TTL_SECONDS)
        return token
    except Exception:
        _error("open")
        return None


def _store(
    client: Any,
    key: str,
    field: str,
    token: str,
    value: Any,
    encode: Callable[[Any], Any] | None,
) -> None:
    try:
        payload = json.dumps(encode(value) if encode else value)
        with client.pipeline(transaction=True) as pipe:
            pipe.watch(key)
            if pipe.hget(key, _TOKEN_FIELD) != token:
                return
            pipe.multi()
            pipe.hset(key, field, payload)
            pipe.execute()
    except Exception as exc:
        if type(exc).__name__ != "WatchError":
            _error("set")


def cached(
    key: str,
    field: str,
    compute: Callable[[], Any],
    encode: Callable[[Any], Any] | None = None,
    decode: Callable[[Any], Any] | None = None,
) -> Any:
    """`field` of the player hash at `key`, computing and storing it on a
    miss. `encode`/`decode` map a value to and from its JSON form."""
    client = app_cache.raw_client()
    if client is None:
        return compute()
    try:
        raw = client.hget(key, field)
    except Exception:
        _error("get")
        return compute()
    if raw is not None:
        try:
            value = json.loads(raw)
            value = decode(value) if decode else value
        except (ValueError, TypeError, KeyError):
            _error("decode")
        else:
            cache_hits.labels(namespace=NAMESPACE).inc()
            return value
    else:
        cache_misses.labels(namespace=NAMESPACE).inc()
    token = _open(client, key)
    value = compute()
    if token:
        _store(client, key, field, token, value, encode)
    return value


def _drop(keys: set[str]) -> None:
    if not keys:
        return
    client = app_cache.raw_client()
    if client is None:
        return
    try:
        client.delete(*sorted(keys))
    except Exception:
        _error("delete")


def forget(user_id: Any = None, steam_id: Any = None) -> None:
    """Drop a player's cached stats after their runs changed."""
    keys = set()
    if user_id:
        keys.add(user_key(user_id))
    if steam_id:
        keys.add(steam_key(steam_id))
    _drop(keys)


def forget_owners(docs: Iterable[dict]) -> None:
    """Drop the cached stats of whoever owns these run docs."""
    keys = set()
    for doc in docs:
        if doc.get("user_id"):
            keys.add(user_key(doc["user_id"]))
        if doc.get("steam_id"):
            keys.add(steam_key(doc["steam_id"]))
    _drop(keys)
