"""Helpers for immutable runtime snapshots."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from types import MappingProxyType


def freeze_snapshot_value(value: object) -> object:
    """Recursively detach mutable containers for a public snapshot."""

    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: freeze_snapshot_value(item) for key, item in value.items()}
        )
    if isinstance(value, (list, tuple)):
        return tuple(freeze_snapshot_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze_snapshot_value(item) for item in value)
    return value


def freeze_snapshot_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    """Return a recursively read-only, detached mapping."""

    return MappingProxyType(
        {key: freeze_snapshot_value(item) for key, item in value.items()}
    )


def matches_frozen_snapshot(value: object, frozen: object) -> bool:
    """Compare mutable source content with its detached normalized snapshot."""

    if value is None or type(value) in (bool, int, float, str):
        return type(value) is type(frozen) and bool(value == frozen)
    if is_dataclass(value) and not isinstance(value, type):
        names = tuple(item.name for item in fields(value))
        return (
            isinstance(frozen, Mapping)
            and frozen.keys() == set(names)
            and all(
                matches_frozen_snapshot(getattr(value, name), frozen[name])
                for name in names
            )
        )
    if isinstance(value, Mapping):
        return (
            isinstance(frozen, Mapping)
            and value.keys() == frozen.keys()
            and all(
                matches_frozen_snapshot(item, frozen[key])
                for key, item in value.items()
            )
        )
    if isinstance(value, (list, tuple)):
        return (
            isinstance(frozen, tuple)
            and len(value) == len(frozen)
            and all(
                matches_frozen_snapshot(item, old)
                for item, old in zip(value, frozen, strict=True)
            )
        )
    return bool(value == frozen)
