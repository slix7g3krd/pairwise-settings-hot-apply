"""Settings that apply immediately, with a restart hint only where it is true.

The original bugs came from six separate shortcuts:

1. waiting for the next page load instead of broadcasting the new value,
2. startup-time module-level copies of translated strings,
3. restart-only settings being saved without telling the user,
4. whole-document saves overwriting a concurrent window's newer values,
5. moving the switch before knowing the save succeeded,
6. failed saves being reported as if they had succeeded.

Every public helper below accepts either a single mapping payload or
positional arguments in the documented order, and always returns a mapping
(it never raises for missing or oddly typed input).
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
from collections.abc import Callable, Mapping, MutableMapping
from typing import Any

_MISSING = object()

DEFAULT_SETTINGS: dict[str, Any] = {
    "autoplay": True,
    "locale": "en",
    "theme": "system",
    "font_size": 14,
}

HOT_APPLY = "hot"
RESTART_APPLY = "restart"

#: Settings whose device / process wiring only happens during startup.
RESTART_REQUIRED_KEYS: set[str] = {
    "gpu_acceleration",
    "hardware_acceleration",
    "startup_mode",
    "proxy",
    "kernel_driver",
    "update_channel",
}

#: Module-level text cache, populated during startup.  The language bug is
#: exactly this cache being read after the locale changed without clearing it.
_TEXT_CACHE: dict[str, Any] = {}

_SECRET_KEYS = (
    "password",
    "passwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "authorization",
    "credential",
)


# ---------------------------------------------------------------------------
# input helpers
# ---------------------------------------------------------------------------

def _bind(args: tuple[Any, ...], names: tuple[str, ...], **defaults: Any) -> dict[str, Any]:
    """Turn ``({"a": 1})`` or ``(1, 2)`` into ``{"a": 1}`` / ``{name: 1, ...}``."""
    data: dict[str, Any] = dict(defaults)
    if not args:
        return data
    if len(args) == 1 and isinstance(args[0], Mapping):
        data.update(args[0])
        return data
    for name, value in zip(names, args):
        data[name] = value
    if len(args) > len(names):
        data["extra"] = list(args[len(names):])
    return data


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _sequence(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return list(value.values())
    if isinstance(value, (str, bytes)):
        return [value]
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _key_list(value: Any) -> list[str]:
    return [str(item) for item in _sequence(value)]


def _apply_mode(key: Any) -> str:
    return RESTART_APPLY if str(key) in RESTART_REQUIRED_KEYS else HOT_APPLY


def _unwrap_state(value: Any, version: Any = None) -> tuple[dict[str, Any], Any]:
    """Accept either a plain settings map or ``{"settings": ..., "version": ...}``."""
    if isinstance(value, Mapping) and isinstance(value.get("settings"), Mapping):
        state = dict(value["settings"])
        return state, value.get("version", version)
    if isinstance(value, Mapping):
        return dict(value), version
    return {}, version


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(value)


def _coerce(value: Any, kind: Any) -> tuple[bool, Any]:
    """Coerce a submitted value to the declared schema type."""
    try:
        if kind is bool or kind == "bool":
            return True, _bool(value)
        if kind is int or kind == "int":
            return True, int(value)
        if kind is float or kind == "float":
            return True, float(value)
        if kind is str or kind == "str":
            return True, str(value)
        if callable(kind):
            result = kind(value)
            return True, result
    except (TypeError, ValueError):
        return False, value
    return True, value


# ---------------------------------------------------------------------------
# 1. hot apply -> subscription broadcast
# ---------------------------------------------------------------------------

class SubscriptionBus:
    """A tiny synchronous bus: apply publishes, widgets stay current."""

    def __init__(self) -> None:
        self._listeners: dict[str, list[Callable[..., Any]]] = {}
        self.revision = 0

    def subscribe(self, key: str, listener: Callable[..., Any]) -> None:
        self._listeners.setdefault(str(key), []).append(listener)

    def unsubscribe(self, key: str, listener: Callable[..., Any]) -> bool:
        listeners = self._listeners.get(str(key), [])
        if listener in listeners:
            listeners.remove(listener)
            return True
        return False

    def publish(self, changes: Mapping[str, Any]) -> dict[str, Any]:
        self.revision += 1
        notified: dict[str, int] = {}
        errors: list[dict[str, str]] = []
        for key, value in changes.items():
            listeners = list(self._listeners.get(str(key), []))
            listeners.extend(self._listeners.get("*", []))
            notified[str(key)] = len(listeners)
            for listener in listeners:
                error = _invoke(listener, key, value)
                if error is not None:
                    errors.append({"key": str(key), "error": error})
        return {"revision": self.revision, "notified": notified, "errors": errors}


def _invoke(listener: Callable[..., Any], key: Any, value: Any) -> str | None:
    """Call a listener without guessing from a swallowed TypeError.

    Arity is read from the signature up front, so a TypeError raised *inside*
    the listener is reported as a real error instead of causing a second call.
    """
    try:
        params = inspect.signature(listener).parameters
    except (TypeError, ValueError):
        params = {}
    takes_two = len(params) >= 2 or any(
        p.name in ("key", "name", "setting") for p in params.values()
    )
    try:
        if takes_two:
            listener(key, value)
        else:
            listener(value)
        return None
    except Exception as exc:  # noqa: BLE001 - one bad listener must not break apply
        return f"{type(exc).__name__}: {exc}"


def sha_broadcast(*args):
    """Publish a settings change to every subscriber immediately.

    Payload / positional: ``store`` (settings map), ``changes`` (new values),
    ``subscribers`` (``{key: listener | [listeners]}``), optional ``revision``
    (or ``bus``).  Restart-only keys are *not* applied and are returned under
    ``restart_required`` so the UI can show the hint.

    Returns ``{"revision", "applied", "restart_required", "notified",
    "errors", "values", "mode"}``.
    """
    p = _bind(args, ("store", "changes", "subscribers"))
    store = _mapping(p.get("store"))
    changes = p.get("changes")
    if changes is None and not any(k in p for k in ("store", "subscribers", "bus")):
        changes = p  # a raw {key: value} map is a valid changes argument
    changes = _mapping(changes)
    subscribers = _mapping(p.get("subscribers"))
    bus = p.get("bus")

    revision = p.get("revision")
    if revision is None:
        revision = store.get("_revision", 0) if isinstance(store.get("_revision", 0), int) else 0
    applied: list[str] = []
    restart_required: list[str] = []
    modes: dict[str, str] = {}
    errors: list[dict[str, str]] = []
    notified: dict[str, int] = {}

    for key, value in changes.items():
        name = str(key)
        mode = _apply_mode(name)
        modes[name] = mode
        if mode == RESTART_APPLY:
            restart_required.append(name)
            continue
        applied.append(name)
        if hasattr(bus, "publish"):
            published = bus.publish({name: value})
            notified.update(published.get("notified", {}))
            errors.extend(published.get("errors", []))
        else:
            listeners = _sequence(subscribers.get(name)) + _sequence(subscribers.get("*"))
            notified[name] = len(listeners)
            for listener in listeners:
                error = _invoke(listener, name, value)
                if error is not None:
                    errors.append({"key": name, "error": error})

    if changes:
        revision = (revision if isinstance(revision, int) else 0) + 1

    return {
        "revision": revision,
        "applied": applied,
        "restart_required": restart_required,
        "notified": notified,
        "errors": errors,
        "values": {str(k): changes[k] for k in applied},
        "mode": modes,
    }


# ---------------------------------------------------------------------------
# 2. translations -> cache invalidation
# ---------------------------------------------------------------------------

def sha_cache_invalidate(*args):
    """Clear cached copy so the next read resolves against the new locale.

    Payload / positional: ``cache`` (mutable map, defaults to the module text
    cache), ``keys`` (specific keys, a namespace string, or ``None`` for all),
    optional ``namespace`` prefix filter.

    Returns ``{"invalidated", "count", "remaining", "namespace"}``.
    """
    p = _bind(args, ("cache", "keys", "namespace"))
    cache = p.get("cache")
    if not isinstance(cache, MutableMapping):
        cache = _TEXT_CACHE
    namespace = p.get("namespace")
    keys = p.get("keys")

    if keys is None:
        targets = [
            key
            for key in list(cache)
            if namespace is None
            or str(key) == str(namespace)
            or str(key).startswith(f"{namespace}:")
        ]
    elif isinstance(keys, str) and namespace is None and keys not in cache:
        # A namespace string such as "locale" clears every string under it.
        targets = [
            key for key in list(cache)
            if str(key) == keys or str(key).startswith(f"{keys}:")
        ]
        namespace = keys
    else:
        targets = []
        for key in _sequence(keys):
            name = str(key)
            if namespace is not None and name not in cache:
                name = f"{namespace}:{name}"
            if name in cache:
                targets.append(name)

    invalidated = []
    for key in targets:
        if key in cache:
            cache.pop(key, None)
            invalidated.append(key)

    return {
        "invalidated": invalidated,
        "count": len(invalidated),
        "remaining": len(cache),
        "namespace": namespace,
    }


# ---------------------------------------------------------------------------
# 3. restart-only settings -> explicit hint
# ---------------------------------------------------------------------------

RESTART_HINT = (
    "This setting only takes effect after you restart the app. "
    "Your change has been saved."
)


def sha_restart_hint(*args):
    """Split changed keys into hot-applied and restart-required ones.

    Payload / positional: ``keys`` / ``settings`` / ``changes``.
    Returns ``{"hot", "restart", "hints", "required", "message"}``; every
    restart key gets an explicit message instead of silently pretending to
    have applied.
    """
    p = _bind(args, ("keys",))
    keys = p.get("keys")
    if keys is None:
        keys = p.get("changes", p.get("settings"))
    names = _key_list(keys)

    hot: list[str] = []
    restart: list[str] = []
    hints: dict[str, dict[str, Any]] = {}
    for name in names:
        if _apply_mode(name) == RESTART_APPLY:
            restart.append(name)
            hints[name] = {
                "key": name,
                "restart_required": True,
                "message": RESTART_HINT,
                "action": "restart",
            }
        else:
            hot.append(name)

    return {
        "hot": hot,
        "restart": restart,
        "hints": hints,
        "required": bool(restart),
        "message": RESTART_HINT if restart else None,
    }


# ---------------------------------------------------------------------------
# 4. concurrent saves -> version-aware merge
# ---------------------------------------------------------------------------

def sha_version_merge(*args):
    """Three-way merge that never silently reverts another window's save.

    Payload / positional: ``base`` (what this window loaded), ``local`` (this
    window's values), ``remote`` (current stored values), with optional
    ``base_version`` / ``local_version`` / ``remote_version`` and ``policy``
    (``"remote"`` (default), ``"local"`` or ``"newer"`` for conflicts).

    Keys this window did not touch keep the remote value, so a stale window
    saving the theme cannot roll back a theme changed in the other window.
    Returns ``{"merged", "conflicts", "sources", "stale", "version",
    "accepted_local", "accepted_remote"}``.
    """
    p = _bind(args, ("base", "local", "remote"))
    base, base_version = _unwrap_state(p.get("base"), p.get("base_version", 0))
    local, local_version = _unwrap_state(p.get("local"), p.get("local_version", base_version))
    remote, remote_version = _unwrap_state(p.get("remote"), p.get("remote_version", local_version))
    policy = str(p.get("policy", "remote"))

    base_version = base_version if isinstance(base_version, int) else 0
    local_version = local_version if isinstance(local_version, int) else base_version
    remote_version = remote_version if isinstance(remote_version, int) else local_version
    stale = local_version < remote_version

    merged: dict[str, Any] = {}
    conflicts: list[dict[str, Any]] = []
    sources: dict[str, str] = {}
    accepted_local: list[str] = []
    accepted_remote: list[str] = []

    for key in sorted(set(base) | set(local) | set(remote), key=str):
        b = base.get(key, _MISSING)
        l = local.get(key, _MISSING)
        r = remote.get(key, _MISSING)

        if l is _MISSING and b is _MISSING:
            value, source = r, "remote"
        elif r is _MISSING and b is _MISSING:
            value, source = l, "local"
        elif l == b:
            value, source = r, "remote"
        elif r == b:
            value, source = l, "local"
        elif l == r:
            value, source = l, "same"
        else:
            if policy == "local":
                value, source = l, "local"
            elif policy == "newer":
                value, source = (local_version >= remote_version and l or r), (
                    "local" if local_version >= remote_version else "remote"
                )
            else:
                value, source = r, "conflict_remote"
            conflicts.append(
                {
                    "key": str(key),
                    "base": None if b is _MISSING else b,
                    "local": None if l is _MISSING else l,
                    "remote": None if r is _MISSING else r,
                    "resolved": source,
                }
            )

        if value is not _MISSING:
            merged[key] = value
        sources[str(key)] = source
        if source in ("local", "conflict_remote") and l is not _MISSING and l != b:
            accepted_local.append(str(key))
        if source == "remote" and r is not _MISSING and r != b:
            accepted_remote.append(str(key))

    changed = conflicts or accepted_local
    version = max(local_version, remote_version) + (1 if changed else 0)

    return {
        "merged": merged,
        "conflicts": conflicts,
        "sources": sources,
        "stale": stale,
        "base_version": base_version,
        "local_version": local_version,
        "remote_version": remote_version,
        "version": version,
        "accepted_local": accepted_local,
        "accepted_remote": accepted_remote,
    }


# ---------------------------------------------------------------------------
# 5. optimistic switches -> roll back on a failed save
# ---------------------------------------------------------------------------

def sha_rollback(*args):
    """Restore the switch when the save did not succeed.

    Payload / positional: ``key``, ``current`` (value before the click),
    ``pending`` (optimistically shown value), ``result`` (bool or a save
    result mapping such as ``{"ok": False, "error": ...}``).

    Returns ``{"key", "value", "rolled_back", "committed", "reason", "state"}``.
    """
    p = _bind(args, ("key", "current", "pending", "result"))
    result = p.get("result", p.get("saved", p.get("ok")))
    error = p.get("error")

    if isinstance(result, Mapping):
        success = bool(result.get("ok", result.get("saved", False)))
        error = result.get("error", error)
    elif result is None:
        success = False  # unknown outcome: never claim a write happened
    else:
        success = bool(result)

    if success:
        return {
            "key": p.get("key"),
            "value": p.get("pending"),
            "rolled_back": False,
            "committed": True,
            "reason": None,
            "state": "saved",
        }

    reason = error if isinstance(error, str) else ("save failed" if error is None else str(error))
    return {
        "key": p.get("key"),
        "value": p.get("current"),
        "rolled_back": True,
        "committed": False,
        "reason": reason,
        "state": "rolled_back",
    }


# ---------------------------------------------------------------------------
# 6. failures -> classified as retryable (with backoff)
# ---------------------------------------------------------------------------

_TRANSIENT_MARKERS = (
    "timeout",
    "timed out",
    "network",
    "connection",
    "temporar",
    "unavailable",
    "rate limit",
    "too many requests",
    "lock",
    "busy",
    "conflict",
    "try again",
    "reset by peer",
    "eof",
    "overloaded",
)
_PERMANENT_MARKERS = (
    "permission",
    "forbidden",
    "unauthorized",
    "not found",
    "validation",
    "invalid",
    "unsupported",
    "malformed",
    "schema",
    "bad request",
)
_TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


def _classify_error(error: Any) -> dict[str, Any]:
    status: Any = None
    kind = ""
    text = ""
    if isinstance(error, Mapping):
        status = error.get("status", error.get("code"))
        kind = str(error.get("type", error.get("name", "")))
        text = " ".join(
            str(error.get(part, "")) for part in ("message", "error", "detail", "reason")
        )
    elif isinstance(error, BaseException):
        kind = type(error).__name__
        text = str(error)
    else:
        text = "" if error is None else str(error)

    blob = f"{kind} {text} {status if status is not None else ''}".lower()
    conflict = "conflict" in blob or (isinstance(status, int) and status == 409)

    try:
        code = int(status) if status is not None and not isinstance(status, bool) else None
    except (TypeError, ValueError):
        code = None

    permanent = False
    transient = False
    if code is not None:
        if code in _TRANSIENT_STATUS:
            transient = True
        elif 400 <= code < 500:
            permanent = True
    if any(marker in blob for marker in _PERMANENT_MARKERS):
        permanent = True
    if any(marker in blob for marker in _TRANSIENT_MARKERS):
        transient = True
    if conflict:
        transient = True

    if permanent:
        retryable = False
        reason = "the request cannot succeed until the input or permission changes"
    elif transient:
        retryable = True
        reason = "temporary failure; retrying with backoff is safe"
    else:
        retryable = True
        reason = "unclassified failure; retrying is safe"
        transient = True

    return {
        "status": code,
        "kind": kind,
        "conflict": conflict,
        "permanent": permanent,
        "transient": transient,
        "retryable": retryable,
        "reason": reason,
    }


def sha_retryable(*args):
    """Classify a save failure and give the UI a retry plan.

    Payload / positional: ``error`` (exception, string, or mapping with
    ``status`` / ``message``), optional ``attempt`` and ``max_attempts``.

    Returns ``{"retryable", "action", "attempt", "max_attempts",
    "delay_ms", "exhausted", "conflict", "reason"}``.  Version conflicts are
    retryable through reload-and-merge rather than a blind overwrite.
    """
    p = _bind(args, ("error",))
    attempt = p.get("attempt", 1)
    max_attempts = p.get("max_attempts", 5)
    attempt = attempt if isinstance(attempt, int) and attempt >= 1 else 1
    max_attempts = max_attempts if isinstance(max_attempts, int) and max_attempts >= 1 else 5

    info = _classify_error(p.get("error"))
    exhausted = info["retryable"] and attempt >= max_attempts
    if info["permanent"]:
        action = "surface"
    elif info["conflict"]:
        action = "reload_merge"
    elif exhausted:
        action = "surface"
    else:
        action = "retry"

    delay_ms = 0 if exhausted or not info["retryable"] else min(
        30000, 250 * (2 ** (attempt - 1))
    )

    return {
        "retryable": bool(info["retryable"] and not info["permanent"]),
        "action": action,
        "attempt": attempt,
        "max_attempts": max_attempts,
        "delay_ms": delay_ms,
        "exhausted": exhausted,
        "conflict": info["conflict"],
        "status": info["status"],
        "reason": info["reason"],
    }


# ---------------------------------------------------------------------------
# supporting pipeline helpers
# ---------------------------------------------------------------------------

def load_settingsapply(*args):
    """Load a settings snapshot and its version.

    Payload / positional: ``source`` (settings map or ``{"settings",
    "version"}``), ``defaults``, optional ``version``.
    Returns ``{"settings", "version", "loaded", "source"}``.
    """
    p = _bind(args, ("source", "defaults", "version"))
    source = p.get("source")
    defaults = _mapping(p.get("defaults", DEFAULT_SETTINGS))
    loaded = isinstance(source, Mapping)
    settings, version = _unwrap_state(source, p.get("version", 0))
    settings = {**_mapping(defaults), **settings}
    version = version if isinstance(version, int) else 0
    return {
        "settings": settings,
        "version": version,
        "loaded": loaded,
        "source": "store" if loaded else "defaults",
    }


def build_settingsapply(*args):
    """Turn a UI submission into a validated, classified change set.

    Payload / positional: ``changes``, optional ``schema``
    (``{key: type}``), ``allow_unknown`` (defaults to true only without a
    schema).  Returns ``{"changes", "rejected", "hot", "restart_required",
    "keys"}``.
    """
    p = _bind(args, ("changes", "schema"))
    changes = p.get("changes")
    if changes is None and set(p) - {"schema", "allow_unknown"}:
        changes = {k: v for k, v in p.items() if k not in {"schema", "allow_unknown"}}
    changes = _mapping(changes)
    schema = p.get("schema")
    schema = schema if isinstance(schema, Mapping) else None
    allow_unknown = p.get("allow_unknown", schema is None)

    built: dict[str, Any] = {}
    rejected: list[dict[str, Any]] = []
    hot: list[str] = []
    restart: list[str] = []

    for key, value in changes.items():
        name = str(key)
        if schema is not None and name not in schema:
            if not allow_unknown:
                rejected.append({"key": name, "reason": "unknown setting"})
                continue
        elif schema is not None:
            ok, coerced = _coerce(value, schema[name])
            if not ok:
                rejected.append({"key": name, "reason": "invalid value"})
                continue
            value = coerced
        built[name] = value
        if _apply_mode(name) == RESTART_APPLY:
            restart.append(name)
        else:
            hot.append(name)

    return {
        "changes": built,
        "rejected": rejected,
        "hot": hot,
        "restart_required": restart,
        "keys": list(built),
    }


def render_settingsapply(*args):
    """Render controls, the restart banner, and a retry banner on failure.

    Payload / positional: ``settings``, ``pending`` (unsaved UI values),
    ``last_result`` (save result), optional ``hints`` and ``locale``.
    Returns ``{"controls", "banners", "dirty", "restart_required", "locale"}``.
    """
    p = _bind(args, ("settings", "pending", "last_result"))
    settings = _mapping(p.get("settings"))
    pending = _mapping(p.get("pending"))
    last_result = p.get("last_result")
    locale = p.get("locale", settings.get("locale", "en"))

    controls = []
    restart_required: list[str] = []
    for key in sorted(set(settings) | set(pending), key=str):
        name = str(key)
        mode = _apply_mode(name)
        if mode == RESTART_APPLY:
            restart_required.append(name)
        controls.append(
            {
                "key": name,
                "value": pending.get(name, settings.get(name)),
                "committed": settings.get(name),
                "pending": name in pending,
                "mode": mode,
                "restart_required": mode == RESTART_APPLY,
            }
        )

    banners: list[dict[str, Any]] = []
    if restart_required:
        banners.append(
            {
                "type": "restart",
                "keys": restart_required,
                "message": RESTART_HINT,
                "action": "restart",
            }
        )

    if last_result is not None:
        success = bool(last_result) if not isinstance(last_result, Mapping) else bool(
            last_result.get("ok", last_result.get("saved", False))
        )
        if not success:
            error = last_result.get("error") if isinstance(last_result, Mapping) else last_result
            retry = sha_retryable({"error": error})
            banners.append(
                {
                    "type": "save_failed",
                    "message": "Your change was not saved. The switch has been restored.",
                    "retryable": retry["retryable"],
                    "action": retry["action"],
                    "delay_ms": retry["delay_ms"],
                    "reason": retry["reason"],
                }
            )

    return {
        "controls": controls,
        "banners": banners,
        "dirty": bool(pending),
        "restart_required": restart_required,
        "locale": locale,
    }


def validate_settingsapply(*args):
    """Validate a settings snapshot or change set.

    Payload / positional: ``settings`` or ``changes``, optional ``schema``.
    Returns ``{"valid", "errors", "warnings"}``; errors identify the key.
    """
    p = _bind(args, ("settings", "changes", "schema"))
    payload = p.get("settings", p.get("changes"))
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        return {
            "valid": False,
            "errors": [{"key": None, "message": "settings must be a mapping"}],
            "warnings": [],
        }

    schema = p.get("schema")
    schema = schema if isinstance(schema, Mapping) else None
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    for key, value in payload.items():
        name = str(key)
        if schema is not None and name in schema:
            ok, _ = _coerce(value, schema[name])
            if not ok:
                errors.append({"key": name, "message": "invalid type"})
        if name == "font_size":
            if not isinstance(value, int) or isinstance(value, bool):
                errors.append({"key": name, "message": "font_size must be an integer"})
            elif not 8 <= value <= 96:
                errors.append({"key": name, "message": "font_size out of range"})
        elif name == "locale":
            if not isinstance(value, str) or not value.strip():
                errors.append({"key": name, "message": "locale must be a non-empty string"})
        elif name in ("autoplay", "gpu_acceleration", "hardware_acceleration"):
            if not isinstance(value, bool):
                warnings.append({"key": name, "message": "expected a boolean"})

    return {"valid": not errors, "errors": errors, "warnings": warnings}


_EVENT_ALIASES = {
    "apply": "applied",
    "applied": "applied",
    "broadcast": "applied",
    "published": "applied",
    "save": "saved",
    "saved": "saved",
    "commit": "saved",
    "committed": "saved",
    "fail": "failed",
    "failed": "failed",
    "failure": "failed",
    "error": "failed",
    "rollback": "rolled_back",
    "rolled-back": "rolled_back",
    "rolled_back": "rolled_back",
    "reverted": "rolled_back",
    "retry": "retried",
    "retried": "retried",
    "invalidate": "cache_invalidated",
    "invalidated": "cache_invalidated",
    "cache-invalidated": "cache_invalidated",
    "restart-hint": "restart_hinted",
    "restart_required": "restart_hinted",
}


def _event_type(event: Any) -> str:
    if isinstance(event, Mapping):
        raw = event.get("type", event.get("event", event.get("name")))
    else:
        raw = event
    name = str(raw or "other").strip().lower().replace("_", "-")
    return _EVENT_ALIASES.get(name, name.replace("-", "_"))


def metrics_settingsapply(*args):
    """Count what happened in the settings pipeline.

    Payload / positional: ``events``.  Returns ``{"counts", "total",
    "success_rate", "rollbacks", "retries", "failures"}``.
    """
    p = _bind(args, ("events",))
    events = p.get("events")
    if isinstance(events, Mapping) and "events" in events:
        events = events["events"]
    events = events if isinstance(events, (list, tuple)) else []

    counts = {
        "applied": 0,
        "saved": 0,
        "failed": 0,
        "rolled_back": 0,
        "retried": 0,
        "cache_invalidated": 0,
        "restart_hinted": 0,
        "other": 0,
    }
    for event in events:
        kind = _event_type(event)
        counts[kind] = counts.get(kind, 0) + 1

    total = len(events)
    attempts = counts["saved"] + counts["failed"]
    return {
        "counts": counts,
        "total": total,
        "success_rate": (counts["saved"] / attempts) if attempts else 1.0,
        "rollbacks": counts["rolled_back"],
        "retries": counts["retried"],
        "failures": counts["failed"],
    }


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: ("***" if any(marker in str(key).lower() for marker in _SECRET_KEYS) else _redact(val))
            for key, val in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def audit_settingsapply(*args):
    """Build an ordered audit trail with secrets redacted.

    Payload / positional: ``events``.  Returns ``{"entries", "count",
    "redacted"}``.
    """
    p = _bind(args, ("events",))
    events = p.get("events")
    if isinstance(events, Mapping) and "events" in events:
        events = events["events"]
    events = events if isinstance(events, (list, tuple)) else []

    entries = []
    redacted = 0
    for index, event in enumerate(events):
        event_map = _mapping(event)
        entry_key = event_map.get("key")
        secret_key = entry_key is not None and any(
            marker in str(entry_key).lower() for marker in _SECRET_KEYS
        )
        entry: dict[str, Any] = {
            "index": index,
            "type": _event_type(event),
            "actor": event_map.get("actor", "system"),
            "key": entry_key,
            "timestamp": event_map.get("timestamp"),
        }
        for field in ("old", "new", "value", "settings"):
            if field in event_map:
                if secret_key:
                    entry[field] = "***"
                    redacted += 1
                else:
                    cleaned = _redact(event_map[field])
                    if cleaned != event_map[field]:
                        redacted += 1
                    entry[field] = cleaned
        for field in ("ok", "saved", "error", "retryable", "reason", "version"):
            if field in event_map:
                entry[field] = event_map[field]
        entries.append(entry)

    return {"entries": entries, "count": len(entries), "redacted": redacted}


def fallback_settingsapply(*args):
    """Return safe defaults when loading or saving failed.

    Payload / positional: ``error``, optional ``defaults`` and ``settings``.
    Returns ``{"settings", "degraded", "reason", "retryable", "action",
    "delay_ms"}``.
    """
    p = _bind(args, ("error", "defaults", "settings"))
    error = p.get("error")
    defaults = p.get("defaults")
    defaults = dict(DEFAULT_SETTINGS) if defaults is None else _mapping(defaults)
    settings = _mapping(p.get("settings"))
    merged = {**defaults, **settings}
    retry = sha_retryable({"error": error})
    return {
        "settings": merged,
        "degraded": bool(error),
        "reason": None if not error else str(error),
        "retryable": retry["retryable"],
        "action": "fallback" if error else "none",
        "delay_ms": retry["delay_ms"],
    }


def determinism_settingsapply(*args):
    """Canonicalize state so two windows / replays compare byte-for-byte.

    Payload / positional: ``value`` or ``settings``.  Returns
    ``{"canonical", "digest", "stable", "type"}``.
    """
    p = _bind(args, ("value", "settings"))
    value = p["value"] if "value" in p else p.get("settings")
    if isinstance(value, Mapping) and "settings" in value and isinstance(value["settings"], Mapping):
        value = {"settings": value["settings"], "version": value.get("version", 0)}
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "canonical": canonical,
        "digest": digest,
        "stable": True,
        "type": type(value).__name__,
    }


def replay_settingsapply(*args):
    """Replay a recorded event log and produce the resulting state.

    Payload / positional: ``events``, optional ``initial`` state.  Handles
    ``set`` / ``save`` (rolled back when ``ok`` is false), ``merge``,
    ``invalidate`` and ``rollback`` events.  Returns ``{"state", "version",
    "revision", "applied", "rolled_back", "retries", "processed"}``.
    """
    p = _bind(args, ("events", "initial"))
    events = p.get("events")
    if isinstance(events, Mapping) and "events" in events:
        events = events["events"]
    events = events if isinstance(events, (list, tuple)) else []
    initial, version = _unwrap_state(p.get("initial"), p.get("version", 0))
    state = copy.deepcopy(initial)
    version = version if isinstance(version, int) else 0
    revision = 0
    applied: list[str] = []
    rolled_back: list[str] = []
    retries: list[str] = []
    processed = 0

    for event in events:
        event_map = _mapping(event)
        kind = _event_type(event)
        processed += 1
        if kind in ("applied", "saved", "set"):
            ok = event_map.get("ok", True)
            changes = event_map.get("changes", event_map.get("merge"))
            if changes is None and "key" in event_map:
                changes = {event_map.get("key"): event_map.get("value")}
            changes = _mapping(changes)
            if ok:
                state.update(changes)
                applied.extend(str(k) for k in changes)
                revision += 1
            else:
                rolled_back.extend(str(k) for k in changes)
        elif kind in ("rolled_back", "rollback"):
            key = event_map.get("key")
            if key is not None and "current" in event_map:
                state[str(key)] = event_map["current"]
            if key is not None:
                rolled_back.append(str(key))
        elif kind in ("merge", "merged"):
            merged, _ = _unwrap_state(event_map.get("merged", event_map.get("changes")))
            state.update(merged)
            applied.extend(str(k) for k in merged)
            version = max(version, event_map.get("version", version) or 0)
        elif kind == "retried":
            key = event_map.get("key")
            if key is not None:
                retries.append(str(key))
        elif kind == "cache_invalidated":
            pass

    return {
        "state": state,
        "version": version,
        "revision": revision,
        "applied": applied,
        "rolled_back": rolled_back,
        "retries": retries,
        "processed": processed,
    }
