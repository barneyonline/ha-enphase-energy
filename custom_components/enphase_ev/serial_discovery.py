"""Authoritative active serial discovery helpers for registry cleanup."""

from __future__ import annotations

from .device_types import normalize_type_key
from .state_models import BatteryStorageDiscoverySnapshot


def inventory_type_available_for_cleanup(coord: object, type_key: str) -> bool | None:
    """Return inventory type availability, or None when the inventory view is unknown."""

    inventory_view = getattr(coord, "inventory_view", None)
    has_type_for_entities = getattr(inventory_view, "has_type_for_entities", None)
    if not callable(has_type_for_entities):
        return None
    try:
        return bool(has_type_for_entities(type_key))
    except Exception:  # noqa: BLE001
        return None


def inventory_type_selected_for_cleanup(coord: object, type_key: str) -> bool:
    """Return whether a device type is selected for this entry."""

    normalized = normalize_type_key(type_key)
    if not normalized:
        return False
    selected = getattr(coord, "_selected_type_keys", None)
    if selected is None:
        return True
    try:
        return normalized in {normalize_type_key(key) for key in selected}
    except Exception:  # noqa: BLE001
        return True


def inventory_type_bucket_for_cleanup(
    coord: object, type_key: str
) -> dict[str, object] | None:
    """Return the inventory bucket when the devices inventory exposed it."""

    normalized = normalize_type_key(type_key)
    if not normalized:
        return None
    inventory_view = getattr(coord, "inventory_view", None)
    type_bucket = getattr(inventory_view, "type_bucket", None)
    if callable(type_bucket):
        try:
            bucket = type_bucket(normalized)
        except Exception:  # noqa: BLE001
            bucket = None
        if isinstance(bucket, dict):
            return bucket
    buckets = getattr(coord, "_type_device_buckets", None)
    if not isinstance(buckets, dict):
        return None
    bucket = buckets.get(normalized)
    return bucket if isinstance(bucket, dict) else None


def inventory_type_bucket_empty_for_cleanup(coord: object, type_key: str) -> bool:
    """Return True when inventory explicitly exposed an empty bucket."""

    bucket = inventory_type_bucket_for_cleanup(coord, type_key)
    if not isinstance(bucket, dict):
        return False
    members = bucket.get("devices")
    if not isinstance(members, list) or members:
        return False
    if "count" not in bucket:
        return False
    try:
        count = int(str(bucket.get("count")))
    except (TypeError, ValueError):
        return False
    return count == 0


def inventory_type_known_absent_for_cleanup(coord: object, type_key: str) -> bool:
    """Return True when non-status discovery can safely prove absence."""

    return not inventory_type_selected_for_cleanup(
        coord, type_key
    ) or inventory_type_bucket_empty_for_cleanup(coord, type_key)


def serials_from_getter(getter: object) -> set[str] | None:
    """Return cleaned serials from a callable getter, or None on failure."""

    if not callable(getter):
        return None
    try:
        return {serial for sn in getter() if sn and (serial := str(sn).strip())}
    except Exception:  # noqa: BLE001
        return None


def active_charger_serials_for_cleanup(coord: object) -> set[str] | None:
    """Return active EVSE serials when EVSE inventory is authoritative."""

    active_inventory = getattr(coord, "active_evse_serials", None)
    if not callable(active_inventory):
        if not bool(getattr(coord, "_devices_inventory_ready", False)):
            return None
        active_inventory = getattr(coord, "_active_inventory_evse_serials", None)
    if callable(active_inventory):
        try:
            serials = active_inventory()
        except Exception:  # noqa: BLE001
            return None
        if serials is None:
            return None
        return {serial for sn in serials if sn and (serial := str(sn).strip())}
    return serials_from_getter(getattr(coord, "iter_serials", None))


def battery_storage_discovery(coord: object) -> BatteryStorageDiscoverySnapshot:
    """Read the coordinator's battery discovery snapshot."""
    snapshot = getattr(coord, "battery_storage_discovery", None)
    if isinstance(snapshot, BatteryStorageDiscoverySnapshot):
        return snapshot
    return BatteryStorageDiscoverySnapshot()


def active_battery_serials_for_cleanup(coord: object) -> set[str] | None:
    """Return active storage battery serials when battery status is authoritative."""

    if not bool(getattr(coord, "_devices_inventory_ready", False)):
        return None
    battery_type_available = inventory_type_available_for_cleanup(coord, "encharge")
    if getattr(coord, "_battery_has_encharge", None) is False:
        return set()
    if battery_type_available is False and inventory_type_known_absent_for_cleanup(
        coord, "encharge"
    ):
        return set()
    discovery = battery_storage_discovery(coord)
    if not discovery.roster_authoritative or discovery.confirmed_serials is None:
        return None
    return set(discovery.confirmed_serials)


def inverter_inventory_authority(coord: object) -> bool | None:
    """Distinguish a usable inverter roster, known absence and missing inventory."""
    if not bool(getattr(coord, "_devices_inventory_ready", False)):
        return None
    if not bool(getattr(coord, "include_inverters", True)):
        return False
    available = inventory_type_available_for_cleanup(coord, "microinverter")
    if available is False and inventory_type_known_absent_for_cleanup(
        coord, "microinverter"
    ):
        return False
    if available is not None and not isinstance(
        getattr(coord, "_inverters_inventory_payload", None), dict
    ):
        return None
    return True


def active_inverter_serials_for_cleanup(coord: object) -> set[str] | None:
    """Return active inverter serials when inverter inventory is authoritative."""
    authority = inverter_inventory_authority(coord)
    if authority is True:
        return serials_from_getter(getattr(coord, "iter_inverter_serials", None))
    return set() if authority is False else None


def active_serial_registry_identifiers(
    coord: object,
) -> dict[str, set[str] | None]:
    """Return active serial identifiers by serial-backed device family."""

    return {
        "charger": active_charger_serials_for_cleanup(coord),
        "battery": active_battery_serials_for_cleanup(coord),
        "inverter": active_inverter_serials_for_cleanup(coord),
    }


def all_active_serial_registry_identifiers(coord: object) -> set[str]:
    """Return active serial identifiers across supported serial device families."""

    active: set[str] = set()
    for serials in active_serial_registry_identifiers(coord).values():
        if serials is None:
            continue
        active.update(serials)
    return active
