"""Normalize inventory response wrappers shared by onboarding and runtime."""

from __future__ import annotations

from .scalar_helpers import snapshot_compatible_value


def hems_devices_groups(
    payload: object, *, strict: bool = False
) -> list[dict[str, object]]:
    """Return grouped HEMS members from the dedicated HEMS inventory payload."""

    if not isinstance(payload, dict):
        return []
    result = payload.get("result")
    if isinstance(result, dict):
        devices = result.get("devices")
        if isinstance(devices, list):
            groups = [grouped for grouped in devices if isinstance(grouped, dict)]
            return [] if strict and len(groups) != len(devices) else groups
        if isinstance(devices, dict):
            return [devices]
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    hems_devices = (
        data.get("hems-devices")
        if data.get("hems-devices") is not None
        else data.get("hems_devices")
    )
    if not isinstance(hems_devices, dict):
        return []
    return [hems_devices]


_DISCOVERY_RECORD_KEYS = frozenset(
    {
        "array_name",
        "battery_id",
        "channel_type",
        "channelType",
        "application-version",
        "applicationVersion",
        "application_version",
        "ap_mode",
        "device-id",
        "device-type",
        "device-uid",
        "device_id",
        "device_sn",
        "device_type",
        "device_uid",
        "fw1",
        "fw2",
        "firmware-version",
        "firmwareVersion",
        "firmware_version",
        "hardware_sku",
        "hardware-version",
        "hardwareVersion",
        "hardware_version",
        "hems_device_facet_id",
        "hems_device_id",
        "id",
        "identity",
        "inverter_id",
        "inverter_type",
        "ip",
        "ip_address",
        "iqer_uid",
        "manufacturer",
        "model",
        "model_name",
        "modelId",
        "model_id",
        "name",
        "part_num",
        "part_number",
        "parent",
        "parentDeviceUid",
        "parentId",
        "parentUid",
        "parent_device_uid",
        "parent_id",
        "parent_uid",
        "phase",
        "serial",
        "serialNumber",
        "serial_number",
        "sku",
        "sku_id",
        "sn",
        "software-version",
        "softwareVersion",
        "software_version",
        "supportsEntrez",
        "sw_version",
        "system_version",
        "type",
        "type_label",
        "uid",
    }
)


def _is_discovery_record_key(key: object) -> bool:
    key_text = str(key)
    if key_text in _DISCOVERY_RECORD_KEYS:
        return True
    normalized = key_text.strip().lower().replace("-", "_")
    return bool(
        normalized.endswith(("_id", "_uid", "_version"))
        or normalized.startswith(("has_", "supports_"))
        or any(
            token in normalized
            for token in (
                "capability",
                "device_type",
                "firmware",
                "hardware_sku",
                "model",
                "parent",
                "serial",
            )
        )
    )


def compact_discovery_record(record: object) -> dict[str, object]:
    """Return only stable identity and capability fields used for discovery."""

    if not isinstance(record, dict):
        return {}
    return {
        str(key): snapshot_compatible_value(value)
        for key, value in record.items()
        if _is_discovery_record_key(key) and value is not None
    }
