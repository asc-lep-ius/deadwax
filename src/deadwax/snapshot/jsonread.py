"""Typed readers for the untyped JSON Spotify hands back.

Every field below is external input, so nothing is assumed about it: a reader
returns the type it promises or ``None``, and never raises on a payload that is
merely shaped differently than expected. Callers decide what a missing field
means — for a snapshot, "missing" is usually a value worth recording rather than
an error worth aborting for.
"""

from __future__ import annotations

from typing import Any, cast

#: A decoded JSON object, untyped until one of the readers below narrows it.
JsonObject = dict[str, Any]


def as_object(value: Any) -> JsonObject:
    """The value as a JSON object, or an empty one if it is anything else."""
    return cast("JsonObject", value) if isinstance(value, dict) else {}


def read_object(payload: JsonObject, key: str) -> JsonObject:
    return as_object(payload.get(key))


def read_objects(payload: JsonObject, key: str) -> list[JsonObject]:
    """The array at ``key``, keeping only its object members."""
    value: Any = payload.get(key)
    if not isinstance(value, list):
        return []
    return [as_object(item) for item in cast("list[Any]", value)]


def read_str(payload: JsonObject, key: str) -> str | None:
    value: Any = payload.get(key)
    return value if isinstance(value, str) else None


def read_strs(payload: JsonObject, key: str) -> tuple[str, ...]:
    """The array at ``key``, keeping only its string members."""
    value: Any = payload.get(key)
    if not isinstance(value, list):
        return ()
    return tuple(item for item in cast("list[Any]", value) if isinstance(item, str))


def read_int(payload: JsonObject, key: str) -> int | None:
    value: Any = payload.get(key)
    # bool is an int in Python and never a duration or a count in this payload.
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def read_bool(payload: JsonObject, key: str) -> bool | None:
    """A true/false field, or ``None`` when it is absent or is anything else.

    ``None`` is a third state and a meaningful one: "nobody said" is not the
    same answer as "no", and a caller deciding whether to act on a flag has to
    be able to tell them apart.
    """
    value: Any = payload.get(key)
    return value if isinstance(value, bool) else None
