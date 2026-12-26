from __future__ import annotations

from datetime import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from homeassistant.config_entries import ConfigEntryState
import voluptuous as vol
import yaml
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.const import ATTR_ENTITY_ID, EntityCategory
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr

from custom_components.enphase_ev.api import (
    OCPP_TRIGGER_MESSAGES,
    OCPP_TRIGGER_MESSAGES_REQUIRING_CONFIRMATION,
)
from custom_components.enphase_ev.const import CONF_SITE_ID, CONF_SITE_ONLY, DOMAIN
from custom_components.enphase_ev.grid_profile_runtime import (
    SUPPORT_DENIED,
    SUPPORT_READ_ONLY,
    SUPPORT_SESSION_EXPIRED,
)
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.services import async_setup_services

SERVICES_YAML = Path(__file__).parents[3] / "custom_components/enphase_ev/services.yaml"
GRID_MODE_BLUEPRINT = (
    Path(__file__).parents[3]
    / "blueprints"
    / "script"
    / "enphase_ev"
    / "grid_mode_otp.yaml"
)
GRID_MODE_AUTOMATION_BLUEPRINT = (
    Path(__file__).parents[3]
    / "blueprints"
    / "automation"
    / "enphase_ev"
    / "grid_mode_otp_helper.yaml"
)


class _BlueprintLoader(yaml.SafeLoader):
    """Load blueprint input tags as their input names for structural tests."""


_BlueprintLoader.add_constructor(
    "!input", lambda loader, node: loader.construct_scalar(node)
)


@pytest.mark.asyncio
async def test_grid_mode_services_require_admin(hass: HomeAssistant) -> None:
    async_setup_services(hass)
    await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    user = await hass.auth.async_create_user(
        "Grid Mode user", group_ids=[GROUP_ID_USER]
    )
    assert not user.is_admin
    context = Context(user_id=user.id)

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "request_grid_toggle_otp",
            {"config_entry_id": "entry-id"},
            blocking=True,
            context=context,
        )
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "set_grid_mode",
            {
                "config_entry_id": "entry-id",
                "mode": "off_grid",
                "otp": "1234",
            },
            blocking=True,
            context=context,
        )


@pytest.mark.parametrize(
    ("service", "data"),
    (
        ("set_grid_profile", {"profile_id": "agf:test", "confirm": True}),
        ("start_charging", {}),
        ("stop_charging", {}),
        ("trigger_message", {"requested_message": "Heartbeat"}),
        ("try_reauth_now", {}),
        ("clear_hems_auth_backoff", {}),
        ("start_live_stream", {}),
        ("stop_live_stream", {}),
        (
            "add_schedule",
            {
                "schedule_type": "cfg",
                "start_time": "01:00",
                "end_time": "02:00",
                "limit": 50,
                "days": [1],
            },
        ),
        (
            "update_schedule",
            {
                "schedule_id": "schedule-1",
                "schedule_type": "cfg",
                "start_time": "01:00",
                "end_time": "02:00",
                "limit": 50,
                "days": [1],
                "confirm": True,
            },
        ),
        ("delete_schedule", {"schedule_id": "schedule-1", "confirm": True}),
        ("update_cfg_schedule", {"limit": 50}),
        (
            "update_tariff",
            {
                "billing_start_date": "2026-01-01",
                "billing_frequency": "MONTH",
                "billing_interval_value": 1,
            },
        ),
    ),
)
@pytest.mark.asyncio
async def test_credentialed_control_services_require_admin(
    hass: HomeAssistant, service: str, data: dict[str, object]
) -> None:
    """Non-admin users must not invoke services backed by stored credentials."""

    async_setup_services(hass)
    await hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    user = await hass.auth.async_create_user(
        "Control service user", group_ids=[GROUP_ID_USER]
    )

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            service,
            data,
            blocking=True,
            context=Context(user_id=user.id),
        )


@pytest.mark.asyncio
async def test_admin_reaches_credentialed_control_handler(hass: HomeAssistant) -> None:
    """Admin callers must continue through authorization to service validation."""

    async_setup_services(hass)
    admin = await hass.auth.async_create_user(
        "Control service owner", group_ids=[GROUP_ID_ADMIN]
    )

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "start_charging",
            {},
            blocking=True,
            context=Context(user_id=admin.id),
        )

    assert err.value.translation_key == "grid_site_required"


@pytest.mark.asyncio
async def test_admin_live_stream_services_resolve_supported_site_targets(
    hass: HomeAssistant,
) -> None:
    """Live-stream services accept UI targets and explicit site IDs."""

    coord = _fake_service_coordinator(site_id="stream-site", serials=set())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "stream-site", CONF_SITE_ONLY: True},
        title="Stream Site",
        unique_id="stream-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    area = ar.async_get(hass).async_create("Garage")
    device_registry = dr.async_get(hass)
    site_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "site:stream-site")},
        manufacturer="Enphase",
        name="Stream Site Device",
    )
    device_registry.async_update_device(site_device.id, area_id=area.id)
    site_entity = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "stream-site-available-power",
        config_entry=entry,
        device_id=site_device.id,
    )
    entry_entity = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "stream-site-without-device",
        config_entry=entry,
    )
    foreign_entity = er.async_get(hass).async_get_or_create(
        "sensor", "test", "foreign-stream-target"
    )

    async_setup_services(hass)
    admin = await hass.auth.async_create_user(
        "Live-stream owner", group_ids=[GROUP_ID_ADMIN]
    )
    context = Context(user_id=admin.id)

    await hass.services.async_call(
        DOMAIN,
        "start_live_stream",
        {"entity_id": site_entity.entity_id},
        blocking=True,
        context=context,
    )
    await hass.services.async_call(
        DOMAIN,
        "stop_live_stream",
        {"device_id": site_device.id},
        blocking=True,
        context=context,
    )
    await hass.services.async_call(
        DOMAIN,
        "start_live_stream",
        {"area_id": area.id},
        blocking=True,
        context=context,
    )
    await hass.services.async_call(
        DOMAIN,
        "stop_live_stream",
        {"site_id": "stream-site"},
        blocking=True,
        context=context,
    )
    await hass.services.async_call(
        DOMAIN,
        "start_live_stream",
        {"entity_id": entry_entity.entity_id},
        blocking=True,
        context=context,
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "start_live_stream",
            {"entity_id": foreign_entity.entity_id},
            blocking=True,
            context=context,
        )

    assert coord.async_start_streaming.await_count == 3
    assert coord.async_stop_streaming.await_count == 2
    assert coord.async_request_refresh.await_count == 5


def _register_service_handlers(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> dict[tuple[str, str], object]:
    registered: dict[tuple[str, str], object] = {}

    def fake_register(self, domain, service, handler, schema=None, *args, **kwargs):
        registered[(domain, service)] = handler

    def fake_register_admin(
        hass_, domain, service, handler, schema=None, supports_response=None, **kwargs
    ):
        hass_.services.async_register(
            domain,
            service,
            handler,
            schema,
            supports_response,
            **kwargs,
        )

    monkeypatch.setattr(hass.services.__class__, "async_register", fake_register)
    monkeypatch.setattr(
        "custom_components.enphase_ev.services.async_register_admin_service",
        fake_register_admin,
    )
    async_setup_services(hass)
    return registered


def _register_service_metadata(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> dict[tuple[str, str], dict[str, object]]:
    registered: dict[tuple[str, str], dict[str, object]] = {}

    def fake_register(self, domain, service, handler, schema=None, *args, **kwargs):
        registered[(domain, service)] = {
            "handler": handler,
            "schema": schema,
            "kwargs": kwargs,
        }

    def fake_register_admin(
        hass_, domain, service, handler, schema=None, supports_response=None, **kwargs
    ):
        hass_.services.async_register(
            domain,
            service,
            handler,
            schema,
            supports_response,
            **kwargs,
        )

    monkeypatch.setattr(hass.services.__class__, "async_register", fake_register)
    monkeypatch.setattr(
        "custom_components.enphase_ev.services.async_register_admin_service",
        fake_register_admin,
    )
    async_setup_services(hass)
    return registered


def _fake_service_coordinator(*, site_id: str, serials: set[str]):
    return SimpleNamespace(
        grid_profile_controls_enabled=True,
        site_id=site_id,
        serials=serials,
        data={serial: {"sn": serial} for serial in serials},
        async_start_charging=AsyncMock(return_value={"status": "ok"}),
        async_stop_charging=AsyncMock(return_value=None),
        async_trigger_ocpp_message=AsyncMock(return_value={"status": "accepted"}),
        async_start_streaming=AsyncMock(return_value=None),
        async_stop_streaming=AsyncMock(return_value=None),
        async_request_refresh=AsyncMock(return_value=None),
        async_request_background_refresh=AsyncMock(return_value=None),
        async_try_reauth_now=AsyncMock(
            return_value=SimpleNamespace(
                success=True, reason=None, retry_after_seconds=None
            )
        ),
        async_clear_hems_auth_backoff=AsyncMock(
            return_value={
                "site_id": site_id,
                "success": True,
                "reason": "cleared",
                "hems_backoff_until": "2026-05-08T00:00:00+00:00",
            }
        ),
        schedule_sync=SimpleNamespace(
            async_refresh=AsyncMock(return_value=None),
            async_stop=AsyncMock(return_value=None),
        ),
        _email="user@example.com",
        _remember_password=True,
        _stored_password="secret",
    )


def test_trigger_message_schema_restricts_requested_message(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trigger message service accepts only known OCPP message names."""

    registered = _register_service_metadata(hass, monkeypatch)
    schema = registered[(DOMAIN, "trigger_message")]["schema"]

    assert schema({"requested_message": "MeterValues"}) == {
        "requested_message": "MeterValues",
        "confirm_advanced": False,
    }
    assert schema(
        {"requested_message": "BootNotification", "confirm_advanced": True}
    ) == {
        "requested_message": "BootNotification",
        "confirm_advanced": True,
    }

    for requested_message in (
        "status",
        "Status",
        "MeterValues ",
        "DataTransfer",
        "MeterValues;rm",
        "M" * 65,
    ):
        with pytest.raises(vol.Invalid):
            schema({"requested_message": requested_message})


def test_live_stream_schema_accepts_targets_and_explicit_site(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live-stream schemas accept every target selector field and site routing."""

    registered = _register_service_metadata(hass, monkeypatch)
    for service in ("start_live_stream", "stop_live_stream"):
        schema = registered[(DOMAIN, service)]["schema"]
        for data in (
            {"entity_id": "sensor.available_power"},
            {"device_id": "device-id"},
            {"area_id": "area-id"},
            {"floor_id": "floor-id"},
            {"label_id": "label-id"},
            {"site_id": "1234567"},
            {"config_entry_id": "entry-id"},
        ):
            assert schema(data)
        assert schema({"site_id": "1234567", "metadata": {}}) == {"site_id": "1234567"}
        with pytest.raises(vol.Invalid):
            schema({"unknown_target": "value"})


def test_trigger_message_service_options_match_allowlist() -> None:
    """Service selector options must stay aligned with backend validation."""

    services = yaml.safe_load(SERVICES_YAML.read_text())
    options = services["trigger_message"]["fields"]["requested_message"]["selector"][
        "select"
    ]["options"]

    assert set(options) == OCPP_TRIGGER_MESSAGES
    assert OCPP_TRIGGER_MESSAGES_REQUIRING_CONFIRMATION < OCPP_TRIGGER_MESSAGES


def test_grid_mode_blueprint_requests_otp_and_applies_mode() -> None:
    """The script blueprint must support both halves of the OTP workflow."""

    blueprint = yaml.load(GRID_MODE_BLUEPRINT.read_text(), Loader=_BlueprintLoader)
    operation = blueprint["fields"]["operation"]
    assert operation["default"] == "request_otp"
    assert operation["required"] is True
    assert blueprint["fields"]["otp"]["required"] is False

    branches = blueprint["sequence"][1]["choose"]
    assert [branch["sequence"][0]["service"] for branch in branches] == [
        "enphase_ev.request_grid_toggle_otp",
        "enphase_ev.set_grid_mode",
    ]
    assert branches[0]["sequence"][0]["data"] == {"config_entry_id": "config_entry_id"}
    assert branches[1]["sequence"][0]["data"] == {
        "config_entry_id": "config_entry_id",
        "mode": "{{ input_mode }}",
        "otp": "{{ runtime_otp }}",
    }


def test_grid_mode_automation_blueprint_uses_config_entry_routing() -> None:
    """The automation blueprint must not use retired site or device routing."""

    blueprint = yaml.load(
        GRID_MODE_AUTOMATION_BLUEPRINT.read_text(), Loader=_BlueprintLoader
    )
    inputs = blueprint["blueprint"]["input"]
    assert "config_entry_id" in inputs
    assert "site_id" not in inputs
    assert "target" not in inputs

    actions = blueprint["action"]
    request = actions[1]
    assert request == {
        "action": "enphase_ev.request_grid_toggle_otp",
        "data": {"config_entry_id": "config_entry_id"},
    }
    apply_action = actions[5]["choose"][3]["sequence"][0]
    assert apply_action == {
        "action": "enphase_ev.set_grid_mode",
        "data": {
            "config_entry_id": "config_entry_id",
            "mode": "{{ input_mode }}",
            "otp": "{{ runtime_otp }}",
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("support_state", [SUPPORT_DENIED, SUPPORT_READ_ONLY])
async def test_grid_profile_browse_services_use_catalog_despite_legacy_role(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, support_state: str
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    runtime = SimpleNamespace(
        installer_access_confirmed=False,
        support_state=support_state,
        async_refresh=AsyncMock(),
        async_load_profiles=AsyncMock(),
        browse_dict=MagicMock(return_value={"profiles": []}),
    )
    coord = _fake_service_coordinator(site_id="grid-site", serials=set())
    coord.grid_profile_runtime = runtime
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "grid-site", CONF_SITE_ONLY: True},
        title="Grid Site",
        unique_id="grid-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    for service in ("browse_grid_profiles", "refresh_grid_profiles"):
        result = await handlers[(DOMAIN, service)](
            SimpleNamespace(data={"site_id": "grid-site"})
        )
        assert result == {"profiles": []}

    assert runtime.async_refresh.await_count == 2
    assert [awaited.kwargs for awaited in runtime.async_refresh.await_args_list] == [
        {"force": False, "load_profiles": False},
        {"force": True, "load_profiles": False},
    ]
    assert runtime.async_load_profiles.await_count == 2


@pytest.mark.asyncio
async def test_grid_profile_services_require_enabled_option(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    runtime = SimpleNamespace(
        installer_access_confirmed=True,
        async_refresh=AsyncMock(),
        async_load_profiles=AsyncMock(),
    )
    coord = _fake_service_coordinator(site_id="grid-site", serials=set())
    coord.grid_profile_controls_enabled = False
    coord.grid_profile_runtime = runtime
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "grid-site", CONF_SITE_ONLY: True},
        title="Grid Site",
        unique_id="grid-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "browse_grid_profiles")](
            SimpleNamespace(data={"site_id": "grid-site"})
        )

    assert err.value.translation_key == "grid_profile_controls_disabled"
    runtime.async_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_grid_profile_browse_services_recheck_session_after_catalog_load(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    runtime = SimpleNamespace(
        installer_access_confirmed=True,
        support_state=SUPPORT_DENIED,
        async_refresh=AsyncMock(),
    )

    async def expire_catalog_session(**_kwargs: object) -> list[object]:
        runtime.support_state = SUPPORT_SESSION_EXPIRED
        return []

    runtime.async_load_profiles = AsyncMock(side_effect=expire_catalog_session)
    coord = _fake_service_coordinator(site_id="grid-site", serials=set())
    coord.grid_profile_runtime = runtime
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "grid-site", CONF_SITE_ONLY: True},
        title="Grid Site",
        unique_id="grid-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    for service in ("browse_grid_profiles", "refresh_grid_profiles"):
        runtime.support_state = SUPPORT_DENIED
        with pytest.raises(ServiceValidationError) as err:
            await handlers[(DOMAIN, service)](
                SimpleNamespace(data={"site_id": "grid-site"})
            )
        assert err.value.translation_key == "grid_profile_session_expired"

    assert runtime.async_load_profiles.await_count == 2


@pytest.mark.asyncio
async def test_grid_profile_services_report_expired_session(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    runtime = SimpleNamespace(
        installer_access_confirmed=False,
        support_state=SUPPORT_SESSION_EXPIRED,
        async_refresh=AsyncMock(),
        async_load_profiles=AsyncMock(),
    )
    coord = _fake_service_coordinator(site_id="grid-site", serials=set())
    coord.grid_profile_runtime = runtime
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "grid-site", CONF_SITE_ONLY: True},
        title="Grid Site",
        unique_id="grid-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    for service in (
        "browse_grid_profiles",
        "refresh_grid_profiles",
        "set_grid_profile",
    ):
        data = {"site_id": "grid-site"}
        if service == "set_grid_profile":
            data.update({"profile_id": "agf:test", "confirm": True})
        with pytest.raises(ServiceValidationError) as err:
            await handlers[(DOMAIN, service)](SimpleNamespace(data=data))
        assert err.value.translation_key == "grid_profile_session_expired"
    runtime.async_load_profiles.assert_not_awaited()


@pytest.mark.asyncio
async def test_grid_profile_browse_services_return_requested_catalog(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    runtime = SimpleNamespace(
        installer_access_confirmed=True,
        async_refresh=AsyncMock(),
        async_load_profiles=AsyncMock(),
        browse_dict=MagicMock(side_effect=[{"kind": "browse"}, {"kind": "refresh"}]),
    )
    coord = _fake_service_coordinator(site_id="grid-site", serials=set())
    coord.grid_profile_runtime = runtime
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "grid-site", CONF_SITE_ONLY: True},
        title="Grid Site",
        unique_id="grid-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    browse = await handlers[(DOMAIN, "browse_grid_profiles")](
        SimpleNamespace(
            data={
                "site_id": "grid-site",
                "region_code": "VIC",
                "query": "Australia",
                "commonly_used": False,
            }
        )
    )
    refresh = await handlers[(DOMAIN, "refresh_grid_profiles")](
        SimpleNamespace(
            data={
                "site_id": "grid-site",
                "region_code": "VIC",
                "commonly_used": True,
            }
        )
    )

    assert browse == {"kind": "browse"}
    assert refresh == {"kind": "refresh"}
    assert [awaited.kwargs for awaited in runtime.async_refresh.await_args_list] == [
        {"force": False, "load_profiles": False},
        {"force": True, "load_profiles": False},
    ]
    assert [
        awaited.kwargs for awaited in runtime.async_load_profiles.await_args_list
    ] == [
        {"region_code": "VIC", "commonly_used": False, "force": False},
        {"region_code": "VIC", "commonly_used": True, "force": True},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "region_code,known_profile", [("VIC", False), ("VIC", True), (None, False)]
)
async def test_set_grid_profile_service_uses_metadata_only_preflight(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, region_code, known_profile
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    runtime = SimpleNamespace(
        installer_access_confirmed=False,
        support_state=SUPPORT_READ_ONLY,
        async_refresh=AsyncMock(),
        async_load_profiles=AsyncMock(),
        profile_for_id=MagicMock(return_value=object() if known_profile else None),
        async_apply_grid_profile=AsyncMock(return_value={"success": True}),
    )
    coord = _fake_service_coordinator(site_id="grid-site", serials=set())
    coord.grid_profile_runtime = runtime
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "grid-site", CONF_SITE_ONLY: True},
        title="Grid Site",
        unique_id="grid-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "set_grid_profile")](
            SimpleNamespace(
                data={
                    "site_id": "grid-site",
                    "profile_id": "agf:test",
                    "confirm": False,
                }
            )
        )
    assert err.value.translation_key == "grid_profile_confirmation_required"

    result = await handlers[(DOMAIN, "set_grid_profile")](
        SimpleNamespace(
            data={
                "site_id": "grid-site",
                "profile_id": "agf:test",
                "region_code": region_code,
                "confirm": True,
            }
        )
    )

    assert result == {"success": True}
    runtime.async_refresh.assert_awaited_once_with(
        force=False,
        load_profiles=False,
    )
    expected_loads = []
    if region_code:
        expected_loads.append(
            {"region_code": region_code, "commonly_used": True, "force": False}
        )
        if not known_profile:
            expected_loads.append(
                {"region_code": region_code, "commonly_used": False, "force": False}
            )
    assert [
        awaited.kwargs for awaited in runtime.async_load_profiles.await_args_list
    ] == expected_loads
    runtime.async_apply_grid_profile.assert_awaited_once_with(
        "agf:test",
        region_code=region_code,
        gateway_serial=None,
    )


def test_update_tariff_schema_validates_billing_and_rates(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered = _register_service_metadata(hass, monkeypatch)
    schema = registered[(DOMAIN, "update_tariff")]["schema"]

    assert (DOMAIN, "set_tariff_rate") not in registered
    assert schema(
        {
            "billing_start_date": "2026-04-01",
            "billing_frequency": "MONTH",
            "billing_interval_value": 24,
            "rates": [{"entity_id": "number.import_peak", "rate": 0.25}],
        }
    ) == {
        "billing_start_date": "2026-04-01",
        "billing_frequency": "MONTH",
        "billing_interval_value": 24,
        "rates": [{"entity_id": "number.import_peak", "rate": 0.25}],
    }
    assert schema({"entity_id": ["number.import_peak"], "rate": "0.27"}) == {
        "entity_id": ["number.import_peak"],
        "rate": 0.27,
    }
    assert schema({"rate_entity": "number.import_peak", "rate": "0.28"}) == {
        "rate_entity": "number.import_peak",
        "rate": 0.28,
    }
    assert schema(
        {
            "import_rate_entity": "number.import_peak",
            "import_rate": "0.29",
            "export_rate_entity": "number.export_peak",
            "export_rate": "0.08",
        }
    ) == {
        "import_rate_entity": "number.import_peak",
        "import_rate": 0.29,
        "export_rate_entity": "number.export_peak",
        "export_rate": 0.08,
    }
    assert schema(
        {
            "site_id": "tariff-site",
            "purchase_tariff": {
                "typeKind": "single",
                "typeId": "flat",
                "seasons": [],
            },
        }
    ) == {
        "site_id": "tariff-site",
        "purchase_tariff": {
            "typeKind": "single",
            "typeId": "flat",
            "seasons": [],
        },
    }
    assert schema(
        {
            "site_id": "tariff-site",
            "configure_import_tariff": True,
            "import_tariff_type": "flat",
            "import_flat_rate": "0.24",
            "configure_export_tariff": True,
            "export_tariff_type": "tou",
            "export_variation": "weekends",
            "export_plan": "grossFit",
            "export_periods": [
                {
                    "day_group_id": "weekend",
                    "period_type": "peak",
                    "start_time": "10:00",
                    "end_time": "15:00",
                    "rate": 0.1,
                }
            ],
        }
    ) == {
        "site_id": "tariff-site",
        "configure_import_tariff": True,
        "import_tariff_type": "flat",
        "import_flat_rate": 0.24,
        "configure_export_tariff": True,
        "export_tariff_type": "tou",
        "export_variation": "weekends",
        "export_plan": "grossFit",
        "export_periods": [
            {
                "day_group_id": "weekend",
                "period_type": "peak",
                "start_time": "10:00",
                "end_time": "15:00",
                "rate": 0.1,
            }
        ],
    }

    for data in (
        {},
        {"billing_start_date": "not-a-date"},
        {"billing_start_date": "2026-04-01"},
        {"rate_entity": "number.import_peak"},
        {"import_rate": 0.29},
        {"import_rate_entity": "number.import_peak"},
        {"export_rate": 0.08},
        {"export_rate_entity": "number.export_peak"},
        {
            "billing_start_date": "2026-04-01",
            "billing_frequency": "MONTH",
            "billing_interval_value": 1.9,
        },
        {
            "billing_start_date": "2026-04-01",
            "billing_frequency": "DAY",
            "billing_interval_value": "1.0000000000000001",
        },
        {
            "billing_start_date": "2026-04-01",
            "billing_frequency": "MONTH",
            "billing_interval_value": "_1",
        },
        {
            "billing_start_date": "2026-04-01",
            "billing_frequency": "MONTH",
            "billing_interval_value": 25,
        },
        {
            "billing_start_date": "2026-04-01",
            "billing_frequency": "DAY",
            "billing_interval_value": 101,
        },
    ):
        with pytest.raises(vol.Invalid):
            schema(data)


@pytest.mark.asyncio
async def test_trigger_message_handler_restricts_requested_message_without_schema(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct handler calls still reject unsupported OCPP message names."""

    registered = _register_service_handlers(hass, monkeypatch)

    with pytest.raises(ServiceValidationError):
        await registered[(DOMAIN, "trigger_message")](
            SimpleNamespace(data={"requested_message": "DataTransfer"})
        )


@pytest.mark.asyncio
async def test_trigger_message_handler_requires_confirmation_for_advanced_messages(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct handler calls require confirmation for advanced OCPP triggers."""

    registered = _register_service_handlers(hass, monkeypatch)

    with pytest.raises(ServiceValidationError) as err:
        await registered[(DOMAIN, "trigger_message")](
            SimpleNamespace(data={"requested_message": "BootNotification"})
        )

    assert err.value.translation_key == "trigger_message_confirmation_required"

    with pytest.raises(ServiceValidationError) as err:
        await registered[(DOMAIN, "trigger_message")](
            SimpleNamespace(
                data={
                    "requested_message": "BootNotification",
                    "confirm_advanced": "true",
                }
            )
        )

    assert err.value.translation_key == "trigger_message_confirmation_required"


@pytest.mark.asyncio
async def test_services_route_evse_targets_to_owning_entry_with_site_only_entry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Service calls must not route EVSE work to a site-only config entry."""

    handlers = _register_service_handlers(hass, monkeypatch)

    site_only_coord = _fake_service_coordinator(site_id="site-only", serials=set())
    evse_coord = _fake_service_coordinator(site_id="evse-site", serials={"EVSE123"})

    site_only_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "site-only", CONF_SITE_ONLY: True},
        title="Site Only",
        unique_id="site-only",
    )
    site_only_entry.add_to_hass(hass)
    site_only_entry.runtime_data = EnphaseRuntimeData(coordinator=site_only_coord)
    object.__setattr__(site_only_entry, "state", ConfigEntryState.LOADED)

    evse_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "evse-site", CONF_SITE_ONLY: False},
        title="EVSE Site",
        unique_id="evse-site",
    )
    evse_entry.add_to_hass(hass)
    evse_entry.runtime_data = EnphaseRuntimeData(coordinator=evse_coord)
    object.__setattr__(evse_entry, "state", ConfigEntryState.LOADED)

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=site_only_entry.entry_id,
        identifiers={(DOMAIN, "site:site-only")},
        manufacturer="Enphase",
        name="Site Only Device",
    )
    evse_site_device = device_registry.async_get_or_create(
        config_entry_id=evse_entry.entry_id,
        identifiers={(DOMAIN, "site:evse-site")},
        manufacturer="Enphase",
        name="EVSE Site Device",
    )
    charger = device_registry.async_get_or_create(
        config_entry_id=evse_entry.entry_id,
        identifiers={(DOMAIN, "EVSE123")},
        manufacturer="Enphase",
        name="Garage Charger",
        via_device_id=evse_site_device.id,
    )

    await handlers[(DOMAIN, "start_charging")](
        SimpleNamespace(
            data={
                "device_id": [charger.id],
                "charging_level": 24,
                "connector_id": 2,
            }
        )
    )
    evse_coord.async_start_charging.assert_awaited_once_with(
        "EVSE123", requested_amps=24, connector_id=2
    )
    site_only_coord.async_start_charging.assert_not_awaited()

    await handlers[(DOMAIN, "stop_charging")](
        SimpleNamespace(data={"device_id": [charger.id]})
    )
    evse_coord.async_stop_charging.assert_awaited_once_with("EVSE123")
    site_only_coord.async_stop_charging.assert_not_awaited()

    trigger_result = await handlers[(DOMAIN, "trigger_message")](
        SimpleNamespace(
            data={"device_id": [charger.id], "requested_message": "MeterValues"}
        )
    )
    assert trigger_result == {
        "results": [
            {
                "device_id": charger.id,
                "serial": "EVSE123",
                "site_id": "evse-site",
                "response": {"status": "accepted"},
            }
        ]
    }
    evse_coord.async_trigger_ocpp_message.assert_awaited_once_with(
        "EVSE123", "MeterValues"
    )
    site_only_coord.async_trigger_ocpp_message.assert_not_awaited()

    evse_coord.async_trigger_ocpp_message.reset_mock()
    trigger_result = await handlers[(DOMAIN, "trigger_message")](
        SimpleNamespace(
            data={
                "device_id": [charger.id],
                "requested_message": "BootNotification",
                "confirm_advanced": True,
            }
        )
    )
    assert trigger_result["results"][0]["response"] == {"status": "accepted"}
    evse_coord.async_trigger_ocpp_message.assert_awaited_once_with(
        "EVSE123", "BootNotification"
    )

    await handlers[(DOMAIN, "start_live_stream")](
        SimpleNamespace(data={"device_id": [charger.id]})
    )
    evse_coord.async_start_streaming.assert_awaited_once_with(manual=True)
    site_only_coord.async_start_streaming.assert_not_awaited()

    await handlers[(DOMAIN, "stop_live_stream")](
        SimpleNamespace(data={"device_id": [charger.id]})
    )
    evse_coord.async_stop_streaming.assert_awaited_once_with(manual=True)
    site_only_coord.async_stop_streaming.assert_not_awaited()

    await handlers[(DOMAIN, "sync_schedules")](
        SimpleNamespace(data={"device_id": [charger.id]})
    )
    evse_coord.schedule_sync.async_refresh.assert_awaited_once_with(
        reason="service", serials=["EVSE123"]
    )
    site_only_coord.schedule_sync.async_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_services_route_duplicate_serial_to_device_config_entry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device owner disambiguates a serial exposed by multiple entries."""

    handlers = _register_service_handlers(hass, monkeypatch)
    serial = "SHARED-EVSE"
    first_coord = _fake_service_coordinator(site_id="shared-site", serials={serial})
    second_coord = _fake_service_coordinator(site_id="shared-site", serials={serial})
    first_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "shared-site"},
        title="First shared site",
        unique_id="first-shared-site",
    )
    second_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "shared-site"},
        title="Second shared site",
        unique_id="second-shared-site",
    )
    for entry, coord in (
        (first_entry, first_coord),
        (second_entry, second_coord),
    ):
        entry.add_to_hass(hass)
        entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=second_entry.entry_id,
        identifiers={(DOMAIN, serial)},
    )

    await handlers[(DOMAIN, "start_charging")](
        SimpleNamespace(
            data={
                "device_id": [device.id],
                "charging_level": 24,
                "connector_id": 1,
            }
        )
    )

    second_coord.async_start_charging.assert_awaited_once_with(
        serial, requested_amps=24, connector_id=1
    )
    first_coord.async_start_charging.assert_not_awaited()


@pytest.mark.asyncio
async def test_services_route_composite_device_through_split_owners(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-migration composite target checks each real split owner."""

    handlers = _register_service_handlers(hass, monkeypatch)
    serial = "COMPOSITE-EVSE"
    first_coord = _fake_service_coordinator(site_id="first-site", serials={serial})
    second_coord = _fake_service_coordinator(site_id="second-site", serials={serial})
    first_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "first-site"},
        title="First composite owner",
        unique_id="first-composite-owner",
    )
    second_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "second-site"},
        title="Second composite owner",
        unique_id="second-composite-owner",
    )
    for entry, coord in (
        (first_entry, first_coord),
        (second_entry, second_coord),
    ):
        entry.add_to_hass(hass)
        entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    registry = dr.async_get(hass)
    composite_id = "old-composite-device-id"
    for entry in (first_entry, second_entry):
        device = dr.DeviceEntry(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, serial)},
            composite_device_id=composite_id,
            composite_primary_config_entry=first_entry.entry_id,
        )
        registry._devices[device.id] = device

    await handlers[(DOMAIN, "start_charging")](
        SimpleNamespace(
            data={
                "device_id": [composite_id],
                "charging_level": 18,
                "connector_id": 2,
            }
        )
    )

    second_coord.async_start_charging.assert_awaited_once_with(
        serial, requested_amps=18, connector_id=2
    )
    first_coord.async_start_charging.assert_awaited_once_with(
        serial, requested_amps=18, connector_id=2
    )


@pytest.mark.asyncio
async def test_targeted_services_raise_without_target_or_owner(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted services should fail instead of silently doing nothing."""

    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="evse-site", serials={"EVSE123"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "evse-site", CONF_SITE_ONLY: False},
        title="EVSE Site",
        unique_id="evse-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    device_registry = dr.async_get(hass)
    site_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "site:evse-site")},
        manufacturer="Enphase",
        name="EVSE Site Device",
    )
    orphan_charger = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "ORPHAN123")},
        manufacturer="Enphase",
        name="Orphan Charger",
    )

    no_target_calls = (
        ("start_charging", {}),
        ("stop_charging", {}),
        ("trigger_message", {"requested_message": "MeterValues"}),
        ("start_live_stream", {}),
        ("stop_live_stream", {}),
        ("sync_schedules", {}),
    )
    for service, data in no_target_calls:
        with pytest.raises(ServiceValidationError):
            await handlers[(DOMAIN, service)](SimpleNamespace(data=data))

    charger_target_calls = (
        ("start_charging", {"device_id": [site_device.id]}),
        ("stop_charging", {"device_id": [site_device.id]}),
        (
            "trigger_message",
            {"device_id": [site_device.id], "requested_message": "MeterValues"},
        ),
        ("sync_schedules", {"device_id": [site_device.id]}),
    )
    for service, data in charger_target_calls:
        with pytest.raises(ServiceValidationError):
            await handlers[(DOMAIN, service)](SimpleNamespace(data=data))

    owner_required_calls = (
        ("start_charging", {"device_id": [orphan_charger.id]}),
        ("stop_charging", {"device_id": [orphan_charger.id]}),
        (
            "trigger_message",
            {"device_id": [orphan_charger.id], "requested_message": "MeterValues"},
        ),
        ("sync_schedules", {"device_id": [orphan_charger.id]}),
    )
    for service, data in owner_required_calls:
        with pytest.raises(ServiceValidationError):
            await handlers[(DOMAIN, service)](SimpleNamespace(data=data))


@pytest.mark.asyncio
async def test_targeted_services_reject_mixed_valid_and_unknown_devices(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted services should fail when any requested device cannot be resolved."""

    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="evse-site", serials={"EVSE123"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "evse-site", CONF_SITE_ONLY: False},
        title="EVSE Site",
        unique_id="evse-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    device_registry = dr.async_get(hass)
    site_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "site:evse-site")},
        manufacturer="Enphase",
        name="EVSE Site Device",
    )
    charger = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "EVSE123")},
        manufacturer="Enphase",
        name="Garage Charger",
        via_device_id=site_device.id,
    )
    unknown_device_id = "missing-device-id"

    for service, data in (
        (
            "start_charging",
            {"device_id": [charger.id, unknown_device_id], "charging_level": 24},
        ),
        ("stop_charging", {"device_id": [charger.id, unknown_device_id]}),
        (
            "trigger_message",
            {
                "device_id": [charger.id, unknown_device_id],
                "requested_message": "MeterValues",
            },
        ),
        ("sync_schedules", {"device_id": [charger.id, unknown_device_id]}),
    ):
        with pytest.raises(ServiceValidationError):
            await handlers[(DOMAIN, service)](SimpleNamespace(data=data))

    coord.async_start_charging.assert_not_awaited()
    coord.async_stop_charging.assert_not_awaited()
    coord.async_trigger_ocpp_message.assert_not_awaited()
    coord.schedule_sync.async_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_try_reauth_now_uses_stored_credentials_for_selected_site(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual reauth should run once for the targeted stored-credential site."""

    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="evse-site", serials={"EVSE123"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "evse-site", CONF_SITE_ONLY: False},
        title="EVSE Site",
        unique_id="evse-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    result = await handlers[(DOMAIN, "try_reauth_now")](
        SimpleNamespace(data={"site_id": "evse-site"})
    )

    assert result == {"site_id": "evse-site", "success": True, "reason": None}
    coord.async_try_reauth_now.assert_awaited_once_with()
    coord.async_request_refresh.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_try_reauth_now_reused_success_does_not_force_refresh(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual reauth should not refresh all data when auth was only reused."""

    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="evse-site", serials={"EVSE123"})
    coord.async_try_reauth_now.return_value = SimpleNamespace(
        success=True,
        reason=None,
        retry_after_seconds=None,
        performed_refresh=False,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "evse-site", CONF_SITE_ONLY: False},
        title="EVSE Site",
        unique_id="evse-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    result = await handlers[(DOMAIN, "try_reauth_now")](
        SimpleNamespace(data={"site_id": "evse-site"})
    )

    assert result == {"site_id": "evse-site", "success": True, "reason": None}
    coord.async_try_reauth_now.assert_awaited_once_with()
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_try_reauth_now_reports_missing_stored_credentials(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual reauth should not prompt or retry when no stored password exists."""

    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="evse-site", serials={"EVSE123"})
    coord._stored_password = None
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "evse-site", CONF_SITE_ONLY: False},
        title="EVSE Site",
        unique_id="evse-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    result = await handlers[(DOMAIN, "try_reauth_now")](
        SimpleNamespace(data={"site_id": "evse-site"})
    )

    assert result == {
        "site_id": "evse-site",
        "success": False,
        "reason": "stored_credentials_unavailable",
    }
    coord.async_try_reauth_now.assert_not_awaited()
    coord.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_try_reauth_now_reports_manual_retry_cooldown(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Manual reauth should report when the retry cooldown prevents a new login."""

    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="evse-site", serials={"EVSE123"})
    coord.async_try_reauth_now.return_value = SimpleNamespace(
        success=False,
        reason="manual_retry_cooldown_active",
        retry_after_seconds=42,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "evse-site", CONF_SITE_ONLY: False},
        title="EVSE Site",
        unique_id="evse-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    result = await handlers[(DOMAIN, "try_reauth_now")](
        SimpleNamespace(data={"site_id": "evse-site"})
    )

    assert result == {
        "site_id": "evse-site",
        "success": False,
        "reason": "manual_retry_cooldown_active",
        "retry_after_seconds": 42,
    }
    coord.async_try_reauth_now.assert_awaited_once_with()
    coord.async_request_refresh.assert_not_awaited()

    coord.async_start_charging.assert_not_awaited()
    coord.async_stop_charging.assert_not_awaited()
    coord.async_trigger_ocpp_message.assert_not_awaited()
    coord.async_start_streaming.assert_not_awaited()
    coord.async_stop_streaming.assert_not_awaited()
    coord.schedule_sync.async_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_clear_hems_auth_backoff_targets_selected_site(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HEMS backoff clear should call the coordinator safe retry control."""

    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="evse-site", serials={"EVSE123"})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "evse-site", CONF_SITE_ONLY: False},
        title="EVSE Site",
        unique_id="evse-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    result = await handlers[(DOMAIN, "clear_hems_auth_backoff")](
        SimpleNamespace(data={"site_id": "evse-site"})
    )

    assert result == {
        "site_id": "evse-site",
        "success": True,
        "reason": "cleared",
        "hems_backoff_until": "2026-05-08T00:00:00+00:00",
    }
    coord.async_clear_hems_auth_backoff.assert_awaited_once_with()
    coord.async_try_reauth_now.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_tariff_accepts_rate_entities(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="tariff-site", serials=set())
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "tariff-site", CONF_SITE_ONLY: True},
        title="Tariff Site",
        unique_id="tariff-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    locator = {
        "branch": "purchase",
        "kind": "period",
        "season_index": 1,
        "day_index": 1,
        "period_index": 1,
    }
    reg_entry = er.async_get(hass).async_get_or_create(
        "number",
        DOMAIN,
        f"{DOMAIN}_site_tariff-site_tariff_import_rate_default_week_peak_number",
        config_entry=entry,
    )
    hass.states.async_set(reg_entry.entity_id, 0.18, {"tariff_locator": locator})

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={"rates": [{"entity_id": reg_entry.entity_id, "rate": 0.25}]}
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[{"locator": locator, "rate": 0.25}],
    )


async def test_tariff_area_target_honors_exclusions_before_writing(
    hass: HomeAssistant,
) -> None:
    site_id = "tariff-site"
    coord = _fake_service_coordinator(site_id=site_id, serials=set())
    update_tariff = AsyncMock()
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=update_tariff)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: site_id})
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    area = ar.async_get(hass).async_create("Tariff Site")
    entities = er.async_get(hass)
    rates = []
    for index, period in enumerate(("peak", "off_peak"), 1):
        entity = entities.async_get_or_create(
            "number",
            DOMAIN,
            f"{DOMAIN}_site_{site_id}_tariff_import_rate_{period}_number",
            config_entry=entry,
            entity_category=EntityCategory.CONFIG,
        )
        entities.async_update_entity(entity.entity_id, area_id=area.id)
        locator = {
            "branch": "purchase",
            "kind": "period",
            "season_index": 1,
            "day_index": 1,
            "period_index": index,
        }
        hass.states.async_set(entity.entity_id, 0.18, {"tariff_locator": locator})
        rates.append((entity.entity_id, locator))
    sensor = entities.async_get_or_create(
        "sensor", DOMAIN, "site-power", config_entry=entry
    )
    entities.async_update_entity(sensor.entity_id, area_id=area.id)
    for label in ("absent", "without_locator"):
        sensor = entities.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_site_{site_id}_tariff_import_rate_{label}",
            config_entry=entry,
        )
        entities.async_update_entity(sensor.entity_id, area_id=area.id)
        if label == "without_locator":
            hass.states.async_set(sensor.entity_id, 0.18)
    (peak, peak_locator), (off_peak, _) = rates
    async_setup_services(hass)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "update_tariff",
            {"rate": 0.25},
            target={"area_id": area.id},
            blocking=True,
        )
    assert err.value.translation_key == "tariff_rate_entity_required"
    update_tariff.assert_not_awaited()

    await hass.services.async_call(
        DOMAIN,
        "update_tariff",
        {"rate": 0.25},
        target={"area_id": area.id, "entity_id": peak},
        blocking=True,
    )
    update_tariff.assert_awaited_once_with(
        billing=None, rate_updates=[{"locator": peak_locator, "rate": 0.25}]
    )
    update_tariff.reset_mock()

    hass.states.async_set(peak, 0.18)
    for selector in ({}, {"site_id": site_id}):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "update_tariff",
                {"rate": 0.25, **selector},
                target={"area_id": area.id, "entity_id": peak},
                blocking=True,
            )
        assert err.value.translation_key == "tariff_rate_target_invalid"
    update_tariff.assert_not_awaited()
    hass.states.async_set(peak, 0.18, {"tariff_locator": peak_locator})

    target = {"area_id": area.id, "exclude": {"entity_id": off_peak}}
    await hass.services.async_call(
        DOMAIN, "update_tariff", {"rate": 0.25}, target=target, blocking=True
    )
    update_tariff.assert_awaited_once_with(
        billing=None, rate_updates=[{"locator": peak_locator, "rate": 0.25}]
    )
    update_tariff.reset_mock()

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "update_tariff",
            {
                "rates": [
                    {"entity_id": peak, "rate": 0.26},
                    {"entity_id": off_peak, "rate": 0.1},
                ]
            },
            target=target,
            blocking=True,
        )
    assert err.value.translation_key == "tariff_rate_target_invalid"
    update_tariff.assert_not_awaited()

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "update_tariff",
            {"rate_entity": peak, "rate": 0.25, "config_entry_id": entry.entry_id},
            target={"entity_id": off_peak, "exclude": {"entity_id": off_peak}},
            blocking=True,
        )
    assert err.value.translation_key == "grid_site_required"
    update_tariff.assert_not_awaited()

    other_site_id = "other-tariff-site"
    other_coord = _fake_service_coordinator(site_id=other_site_id, serials=set())
    other_entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: other_site_id})
    other_entry.add_to_hass(hass)
    other_entry.runtime_data = EnphaseRuntimeData(coordinator=other_coord)
    object.__setattr__(other_entry, "state", ConfigEntryState.LOADED)
    other_sensor = entities.async_get_or_create(
        "sensor", DOMAIN, "other-site-power", config_entry=other_entry
    )
    entities.async_update_entity(other_sensor.entity_id, area_id=area.id)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "update_tariff",
            {"rate_entity": peak, "rate": 0.25},
            target=target,
            blocking=True,
        )
    assert err.value.translation_key == "grid_site_ambiguous"
    update_tariff.assert_not_awaited()

    await hass.services.async_call(
        DOMAIN,
        "update_tariff",
        {"rate_entity": peak, "rate": 0.25, "config_entry_id": entry.entry_id},
        target=target,
        blocking=True,
    )
    update_tariff.assert_awaited_once_with(
        billing=None, rate_updates=[{"locator": peak_locator, "rate": 0.25}]
    )


async def test_tariff_positive_targets_bound_explicit_rate_writes(
    hass: HomeAssistant,
) -> None:
    areas = ar.async_get(hass)
    entities = er.async_get(hass)
    sites = []
    locator = {
        "branch": "purchase",
        "kind": "period",
        "season_index": 1,
        "day_index": 1,
        "period_index": 1,
    }
    for site_id in ("north", "south"):
        coord = _fake_service_coordinator(site_id=site_id, serials=set())
        update = AsyncMock()
        coord.tariff_runtime = SimpleNamespace(async_update_tariff=update)
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: site_id})
        entry.add_to_hass(hass)
        entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        object.__setattr__(entry, "state", ConfigEntryState.LOADED)
        area = areas.async_create(site_id.capitalize())
        entity = entities.async_get_or_create(
            "number",
            DOMAIN,
            f"{DOMAIN}_site_{site_id}_tariff_import_rate_peak_number",
            config_entry=entry,
            entity_category=EntityCategory.CONFIG,
        )
        entities.async_update_entity(entity.entity_id, area_id=area.id)
        hass.states.async_set(entity.entity_id, 0.18, {"tariff_locator": locator})
        sites.append((entry, area.id, entity.entity_id, update))
    _, north_area, north_rate, north_update = sites[0]
    south, south_area, south_rate, south_update = sites[1]
    async_setup_services(hass)

    for data in (
        {"rate_entity": south_rate, "rate": 0.25},
        {"rates": [{"entity_id": south_rate, "rate": 0.25}]},
        {"import_rate_entity": south_rate, "import_rate": 0.25},
    ):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "update_tariff",
                data,
                target={"area_id": north_area},
                blocking=True,
            )
        assert err.value.translation_key == "tariff_site_mismatch"
    north_update.assert_not_awaited()
    south_update.assert_not_awaited()

    data = {"rate_entity": south_rate, "rate": 0.25}
    for direct_selector in ({"config_entry_id": south.entry_id}, {"site_id": "south"}):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "update_tariff",
                {**data, **direct_selector},
                target={"area_id": north_area},
                blocking=True,
            )
        assert err.value.translation_key == "grid_site_required"
    south_update.assert_not_awaited()

    await hass.services.async_call(
        DOMAIN, "update_tariff", data, target={"area_id": south_area}, blocking=True
    )
    south_update.assert_awaited_once_with(
        billing=None, rate_updates=[{"locator": locator, "rate": 0.25}]
    )

    alternate = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "north"})
    alternate.add_to_hass(hass)
    alternate_coord = _fake_service_coordinator(site_id="north", serials=set())
    alternate_update = AsyncMock()
    alternate_coord.tariff_runtime = SimpleNamespace(
        async_update_tariff=alternate_update
    )
    alternate.runtime_data = EnphaseRuntimeData(coordinator=alternate_coord)
    object.__setattr__(alternate, "state", ConfigEntryState.LOADED)

    await hass.services.async_call(
        DOMAIN,
        "update_tariff",
        {
            "rate_entity": north_rate,
            "rate": 0.25,
            "config_entry_id": alternate.entry_id,
        },
        target={"area_id": [north_area, south_area]},
        blocking=True,
    )
    north_update.assert_awaited_once_with(
        billing=None, rate_updates=[{"locator": locator, "rate": 0.25}]
    )
    alternate_update.assert_not_awaited()
    assert south_update.await_count == 1

    south_update.reset_mock()
    batch = {"rates": [{"entity_id": south_rate, "rate": 0.25}]}
    for selector in ("entity_id", "device_id", "area_id"):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "update_tariff",
                batch.copy(),
                target={selector: "none"},
                blocking=True,
            )
        assert err.value.translation_key == "grid_site_required"
    south_update.assert_not_awaited()

    await hass.services.async_call(
        DOMAIN,
        "update_tariff",
        batch,
        blocking=True,
    )
    south_update.assert_awaited_once_with(
        billing=None, rate_updates=[{"locator": locator, "rate": 0.25}]
    )


@pytest.mark.parametrize("target_kind", ["area", "group"])
@pytest.mark.parametrize("selector", ["site_id", "config_entry_id", None])
async def test_tariff_shorthand_narrows_native_target_before_counting_rates(
    hass: HomeAssistant, target_kind: str, selector: str | None
) -> None:
    area = ar.async_get(hass).async_create("Shared Tariff Area")
    entities = er.async_get(hass)
    rates = []
    updates = {}
    for period_index, site_id in enumerate(("north", "south"), 1):
        coord = _fake_service_coordinator(site_id=site_id, serials=set())
        update_tariff = AsyncMock()
        updates[site_id] = update_tariff
        coord.tariff_runtime = SimpleNamespace(async_update_tariff=update_tariff)
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: site_id})
        entry.add_to_hass(hass)
        entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        object.__setattr__(entry, "state", ConfigEntryState.LOADED)
        rate = entities.async_get_or_create(
            "number",
            DOMAIN,
            f"{DOMAIN}_site_{site_id}_tariff_import_rate_peak_number",
            config_entry=entry,
            entity_category=EntityCategory.CONFIG,
        )
        locator = {
            "branch": "purchase",
            "kind": "period",
            "season_index": 1,
            "day_index": 1,
            "period_index": period_index,
        }
        entities.async_update_entity(rate.entity_id, area_id=area.id)
        hass.states.async_set(rate.entity_id, 0.18, {"tariff_locator": locator})
        rates.append((rate.entity_id, locator, entry))

    alternate = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "north"})
    alternate.add_to_hass(hass)
    alternate_coord = _fake_service_coordinator(site_id="north", serials=set())
    alternate_update = AsyncMock()
    alternate_coord.tariff_runtime = SimpleNamespace(
        async_update_tariff=alternate_update
    )
    alternate.runtime_data = EnphaseRuntimeData(coordinator=alternate_coord)
    object.__setattr__(alternate, "state", ConfigEntryState.LOADED)
    north_rate, north_locator, north_entry = rates[0]
    south_rate, _, south_entry = rates[1]
    power = entities.async_get_or_create(
        "sensor", DOMAIN, "south-site-power", config_entry=south_entry
    )
    entities.async_update_entity(power.entity_id, area_id=area.id)
    hass.states.async_set(power.entity_id, 1200)
    if selector is None:
        hass.states.async_remove(south_rate)

    target = {"area_id": area.id}
    if target_kind == "group":
        group_id = "group.enphase_rates"
        members = [north_rate, power.entity_id]
        if selector is not None:
            members.append(south_rate)
        hass.states.async_set(group_id, "on", {ATTR_ENTITY_ID: members})
        target = {"entity_id": group_id}
    async_setup_services(hass)

    if target_kind == "group" and selector == "site_id":
        north_group = "group.north_enphase_rates"
        hass.states.async_set(north_group, "on", {ATTR_ENTITY_ID: [north_rate]})
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "update_tariff",
                {"rate": 0.25},
                target={"entity_id": north_group, "area_id": area.id},
                blocking=True,
            )
        assert err.value.translation_key == "tariff_rate_entity_required"

    if selector is None:
        extra_rate = entities.async_get_or_create(
            "number",
            DOMAIN,
            f"{DOMAIN}_site_north_tariff_import_rate_off_peak_number",
            config_entry=north_entry,
        )
        hass.states.async_set(
            extra_rate.entity_id,
            0.18,
            {"tariff_locator": {**north_locator, "period_index": 3}},
        )
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "update_tariff",
                {
                    "rate": 0.25,
                    "rates": [{"entity_id": extra_rate.entity_id, "rate": 0.30}],
                },
                target=target,
                blocking=True,
            )
        assert err.value.translation_key == "grid_site_ambiguous"

    data = {"rate": 0.25}
    if selector is not None:
        data[selector] = "north" if selector == "site_id" else alternate.entry_id
    await hass.services.async_call(
        DOMAIN,
        "update_tariff",
        data,
        target=target,
        blocking=True,
    )

    updates["north"].assert_awaited_once_with(
        billing=None, rate_updates=[{"locator": north_locator, "rate": 0.25}]
    )
    updates["south"].assert_not_awaited()
    alternate_update.assert_not_awaited()

    if selector is not None and target_kind == "area":
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "update_tariff",
                data,
                target={**target, "entity_id": south_rate},
                blocking=True,
            )
        assert err.value.translation_key == "tariff_rate_entity_required"
        assert updates["north"].await_count == 1
        updates["south"].assert_not_awaited()
        alternate_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_tariff_accepts_friendly_rate_fields(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="tariff-site", serials=set())
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "tariff-site", CONF_SITE_ONLY: True},
        title="Tariff Site",
        unique_id="tariff-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    site_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "site:tariff-site")},
        manufacturer="Enphase",
        name="Tariff Site Device",
    )
    import_locator = {
        "branch": "purchase",
        "kind": "period",
        "season_index": 1,
        "day_index": 1,
        "period_index": 1,
    }
    export_locator = {
        "branch": "buyback",
        "kind": "period",
        "season_index": 1,
        "day_index": 1,
        "period_index": 1,
    }
    ent_reg = er.async_get(hass)
    import_entity = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        f"{DOMAIN}_site_tariff-site_tariff_import_rate_default_week_peak_number",
        config_entry=entry,
        device_id=site_device.id,
    )
    export_entity = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        f"{DOMAIN}_site_tariff-site_tariff_export_rate_default_week_peak_number",
        config_entry=entry,
        device_id=site_device.id,
    )
    hass.states.async_set(
        import_entity.entity_id, 0.18, {"tariff_locator": import_locator}
    )
    hass.states.async_set(
        export_entity.entity_id, 0.04, {"tariff_locator": export_locator}
    )

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(data={"entity_id": [import_entity.entity_id], "rate": 0.25})
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[{"locator": import_locator, "rate": 0.25}],
    )
    coord.tariff_runtime.async_update_tariff.reset_mock()

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "entity_id": import_entity.entity_id,
                "device_id": site_device.id,
                "rate": 0.255,
            }
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[{"locator": import_locator, "rate": 0.255}],
    )
    coord.tariff_runtime.async_update_tariff.reset_mock()

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(data={"rate_entity": import_entity.entity_id, "rate": 0.26})
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[{"locator": import_locator, "rate": 0.26}],
    )
    coord.tariff_runtime.async_update_tariff.reset_mock()

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "import_rate_entity": import_entity.entity_id,
                "import_rate": 0.27,
                "export_rate_entity": export_entity.entity_id,
                "export_rate": 0.08,
            }
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[
            {"locator": import_locator, "rate": 0.27},
            {"locator": export_locator, "rate": 0.08},
        ],
    )
    coord.tariff_runtime.async_update_tariff.reset_mock()

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(data={"entity_id": import_entity.entity_id, "rate": 0.28})
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[{"locator": import_locator, "rate": 0.28}],
    )


@pytest.mark.asyncio
async def test_update_tariff_rejects_invalid_rate_entity_targets(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="tariff-site", serials=set())
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "tariff-site", CONF_SITE_ONLY: True},
        title="Tariff Site",
        unique_id="tariff-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    ent_reg = er.async_get(hass)
    other_platform = ent_reg.async_get_or_create(
        "number",
        "other_platform",
        "tariff_import_rate_other_platform",
    )
    wrong_unique_id = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        f"{DOMAIN}_site_tariff-site_other_number",
        config_entry=entry,
    )
    missing_locator = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        f"{DOMAIN}_site_tariff-site_tariff_import_rate_missing_locator_number",
        config_entry=entry,
    )
    fallback_entity = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        f"{DOMAIN}_site_tariff-site_tariff_import_rate_no_config_entry_number",
    )
    unknown_site_entity = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        f"{DOMAIN}_site_unknown-site_tariff_import_rate_no_config_entry_number",
    )
    locator = {
        "branch": "purchase",
        "kind": "period",
        "season_index": 1,
        "day_index": 1,
        "period_index": 1,
    }
    hass.states.async_set(fallback_entity.entity_id, 0.18, {"tariff_locator": locator})
    hass.states.async_set(
        unknown_site_entity.entity_id, 0.18, {"tariff_locator": locator}
    )

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(data={"rate_entity": fallback_entity.entity_id, "rate": 0.25})
    )
    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[{"locator": locator, "rate": 0.25}],
    )

    for entity_id, translation_key in (
        ("number.missing", "tariff_rate_entity_invalid"),
        (other_platform.entity_id, "tariff_rate_entity_invalid"),
        (wrong_unique_id.entity_id, "tariff_rate_entity_invalid"),
        (unknown_site_entity.entity_id, "tariff_rate_entity_invalid"),
        (missing_locator.entity_id, "tariff_rate_target_invalid"),
    ):
        with pytest.raises(ServiceValidationError) as err:
            await handlers[(DOMAIN, "update_tariff")](
                SimpleNamespace(data={"rate_entity": entity_id, "rate": 0.2})
            )
        assert err.value.translation_key == translation_key


@pytest.mark.asyncio
async def test_update_tariff_rejects_missing_and_incomplete_updates(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "update_tariff")](SimpleNamespace(data={}))
    assert err.value.translation_key == "tariff_update_required"

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "update_tariff")](
            SimpleNamespace(data={"billing_start_date": "2026-04-01"})
        )
    assert err.value.translation_key == "tariff_billing_incomplete"

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "update_tariff")](SimpleNamespace(data={"rate": 0.2}))
    assert err.value.translation_key == "tariff_rate_entity_required"


@pytest.mark.asyncio
async def test_update_tariff_billing_only_resolves_site_targets(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="tariff-site", serials=set())
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "tariff-site", CONF_SITE_ONLY: True},
        title="Tariff Site",
        unique_id="tariff-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "site_id": "tariff-site",
                "billing_start_date": "2026-04-01",
                "billing_frequency": "MONTH",
                "billing_interval_value": 1,
            }
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing={
            "billing_start_date": "2026-04-01",
            "billing_frequency": "MONTH",
            "billing_interval_value": 1,
        },
        rate_updates=[],
    )
    coord.tariff_runtime.async_update_tariff.reset_mock()

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "config_entry_id": entry.entry_id,
                "billing_start_date": "2026-04-02",
                "billing_frequency": "DAY",
                "billing_interval_value": 30,
            }
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once()
    coord.tariff_runtime.async_update_tariff.reset_mock()

    site_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "site:tariff-site")},
        manufacturer="Enphase",
        name="Tariff Site",
    )
    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "device_id": [site_device.id],
                "billing_start_date": "2026-04-03",
                "billing_frequency": "MONTH",
                "billing_interval_value": 2,
            }
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_tariff_structural_updates_resolve_site_targets(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="tariff-site", serials=set())
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "tariff-site", CONF_SITE_ONLY: True},
        title="Tariff Site",
        unique_id="tariff-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    purchase = {
        "typeKind": "single",
        "typeId": "flat",
        "source": "manual",
        "seasons": [
            {
                "id": "default",
                "days": [
                    {
                        "id": "week",
                        "periods": [
                            {
                                "id": "off-peak",
                                "type": "off-peak",
                                "rate": "0.25",
                                "startTime": "",
                                "endTime": "",
                            }
                        ],
                    }
                ],
            }
        ],
    }
    buyback = {
        "typeKind": "single",
        "typeId": "flat",
        "source": "manual",
        "exportPlan": "netFit",
        "seasons": [
            {
                "id": "default",
                "days": [
                    {
                        "id": "week",
                        "periods": [
                            {
                                "id": "off-peak",
                                "type": "off-peak",
                                "rate": "0.08",
                                "startTime": "",
                                "endTime": "",
                            }
                        ],
                    }
                ],
            }
        ],
    }

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "site_id": "tariff-site",
                "purchase_tariff": purchase,
                "buyback_tariff": buyback,
            }
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[],
        purchase_tariff=purchase,
        buyback_tariff=buyback,
    )
    coord.tariff_runtime.async_update_tariff.reset_mock()

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "config_entry_id": entry.entry_id,
                "tariff_payload": {"purchase": purchase, "buyback": buyback},
            }
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once_with(
        billing=None,
        rate_updates=[],
        tariff_payload={"purchase": purchase, "buyback": buyback},
    )


@pytest.mark.asyncio
async def test_update_tariff_guided_structural_fields_build_tariffs(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="tariff-site", serials=set())
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "tariff-site", CONF_SITE_ONLY: True},
        title="Tariff Site",
        unique_id="tariff-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "site_id": "tariff-site",
                "configure_import_tariff": True,
                "import_tariff_type": "flat",
                "import_flat_rate": 0.24,
                "configure_export_tariff": True,
                "export_tariff_type": "tou",
                "export_variation": "weekends",
                "export_plan": "grossFit",
                "export_periods": [
                    {
                        "season_id": "summer",
                        "start_month": 1,
                        "end_month": 3,
                        "day_group_id": "weekday",
                        "period_id": "solar-peak",
                        "period_type": "peak",
                        "start_time": "10:00",
                        "end_time": "15:00",
                        "rate": 0.11,
                    },
                    {
                        "season_id": "summer",
                        "start_month": 1,
                        "end_month": 3,
                        "day_group_id": "weekend",
                        "id": "off-peak",
                        "type": "off-peak",
                        "rate": 0.04,
                    },
                ],
            }
        )
    )

    coord.tariff_runtime.async_update_tariff.assert_awaited_once()
    kwargs = coord.tariff_runtime.async_update_tariff.await_args.kwargs
    assert kwargs["billing"] is None
    assert kwargs["rate_updates"] == []
    assert kwargs["purchase_tariff"] == {
        "typeKind": "single",
        "typeId": "flat",
        "source": "manual",
        "seasons": [
            {
                "id": "default",
                "startMonth": "1",
                "endMonth": "12",
                "days": [
                    {
                        "id": "week",
                        "days": [1, 2, 3, 4, 5, 6, 7],
                        "periods": [
                            {
                                "id": "off-peak",
                                "type": "off-peak",
                                "rate": "0.24",
                                "startTime": "",
                                "endTime": "",
                                "rateComponents": [],
                            }
                        ],
                        "updatedValue": "",
                    }
                ],
            }
        ],
    }
    assert kwargs["buyback_tariff"]["typeKind"] == "weekends"
    assert kwargs["buyback_tariff"]["typeId"] == "tou"
    assert kwargs["buyback_tariff"]["exportPlan"] == "grossFit"
    day_groups = kwargs["buyback_tariff"]["seasons"][0]["days"]
    assert day_groups[0]["days"] == [1, 2, 3, 4, 5]
    assert day_groups[0]["periods"][0]["startTime"] == 600
    assert day_groups[0]["periods"][0]["endTime"] == 900
    assert day_groups[1]["days"] == [6, 7]

    coord.tariff_runtime.async_update_tariff.reset_mock()
    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "site_id": "tariff-site",
                "configure_import_tariff": True,
                "import_tariff_type": "tiered",
                "import_variation": "seasonal",
                "import_off_peak_rate": 0.04,
                "import_tiers": [
                    {
                        "season": "winter",
                        "start_month": 4,
                        "end_month": 9,
                        "tier_id": "tier-1",
                        "start_value": 0,
                        "end_value": 10,
                        "rate": 0.18,
                    },
                    {
                        "season": "winter",
                        "start_month": 4,
                        "end_month": 9,
                        "id": "tier-2",
                        "startValue": 10,
                        "endValue": "",
                        "rate": 0.27,
                    },
                ],
            }
        )
    )

    tiered = coord.tariff_runtime.async_update_tariff.await_args.kwargs[
        "purchase_tariff"
    ]
    assert tiered["typeKind"] == "seasonal"
    assert tiered["typeId"] == "tiered"
    assert tiered["seasons"][0]["offPeak"] == "0.04"
    assert tiered["seasons"][0]["tiers"][1]["endValue"] == -1


@pytest.mark.asyncio
async def test_update_tariff_guided_structural_fields_validate_inputs(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="tariff-site", serials=set())
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "tariff-site", CONF_SITE_ONLY: True},
        title="Tariff Site",
        unique_id="tariff-site",
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)

    invalid_inputs = (
        {"configure_import_tariff": True},
        {"configure_import_tariff": True, "import_tariff_type": "flat"},
        {"configure_import_tariff": True, "import_tariff_type": "tou"},
        {"configure_import_tariff": True, "import_tariff_type": "tiered"},
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": ["bad"],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": "bad"}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": -0.2}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "start_month": "bad"}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "start_month": 13}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "start_time": "bad"}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "start_time": "bad:time"}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "start_time": 1500}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "days": ["bad"]}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "days": [0]}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "days": []}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "days": [1.9]}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": 0.2, "start_month": 3.5}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [{"rate": "nan"}],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [
                {"rate": 0.2, "day_group_id": 0, "days": [1]},
                {"rate": 0.3, "day_group_id": 0, "days": [2]},
            ],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [
                {"rate": 0.2, "day_group_id": "group", "days": [1]},
                {"rate": 0.3, "day_group_id": "group", "days": [2]},
            ],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [
                {"rate": 0.2, "day_group_id": "week", "days": [1, 2, 3, 4, 5]},
                {"rate": 0.3},
            ],
        },
        {
            "configure_import_tariff": True,
            "import_tariff_type": "tiered",
            "import_tiers": ["bad"],
        },
    )
    for data in invalid_inputs:
        with pytest.raises(ServiceValidationError) as err:
            await handlers[(DOMAIN, "update_tariff")](
                SimpleNamespace(data={"site_id": "tariff-site", **data})
            )
        assert err.value.translation_key in {
            "tariff_structure_invalid",
            "tariff_rate_invalid",
        }
    coord.tariff_runtime.async_update_tariff.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_tariff_rejects_duplicate_and_cross_site_rates(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    handlers = _register_service_handlers(hass, monkeypatch)
    first = _fake_service_coordinator(site_id="first-site", serials=set())
    first.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    second = _fake_service_coordinator(site_id="second-site", serials=set())
    second.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    first_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "first-site", CONF_SITE_ONLY: True},
        title="First Site",
        unique_id="first-site",
    )
    second_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SITE_ID: "second-site", CONF_SITE_ONLY: True},
        title="Second Site",
        unique_id="second-site",
    )
    first_entry.add_to_hass(hass)
    second_entry.add_to_hass(hass)
    first_entry.runtime_data = EnphaseRuntimeData(coordinator=first)
    object.__setattr__(first_entry, "state", ConfigEntryState.LOADED)
    second_entry.runtime_data = EnphaseRuntimeData(coordinator=second)
    object.__setattr__(second_entry, "state", ConfigEntryState.LOADED)
    ent_reg = er.async_get(hass)
    first_entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_first-site_tariff_import_rate_default_week_peak",
        config_entry=first_entry,
    )
    second_entity = ent_reg.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{DOMAIN}_site_second-site_tariff_import_rate_default_week_peak",
        config_entry=second_entry,
    )
    locator = {
        "branch": "purchase",
        "kind": "period",
        "season_index": 1,
        "day_index": 1,
        "period_index": 1,
    }
    hass.states.async_set(first_entity.entity_id, 0.18, {"tariff_locator": locator})
    hass.states.async_set(second_entity.entity_id, 0.19, {"tariff_locator": locator})

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "update_tariff")](
            SimpleNamespace(
                data={
                    "rates": [
                        {"entity_id": first_entity.entity_id, "rate": 0.25},
                        {"entity_id": first_entity.entity_id, "rate": 0.26},
                    ]
                }
            )
        )
    assert err.value.translation_key == "tariff_rate_entity_duplicate"

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "update_tariff")](
            SimpleNamespace(
                data={
                    "rates": [
                        {"entity_id": first_entity.entity_id, "rate": 0.25},
                        {"entity_id": second_entity.entity_id, "rate": 0.26},
                    ]
                }
            )
        )
    assert err.value.translation_key == "tariff_site_mismatch"

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "update_tariff")](
            SimpleNamespace(
                data={
                    "site_id": "second-site",
                    "billing_start_date": "2026-04-01",
                    "billing_frequency": "MONTH",
                    "billing_interval_value": 1,
                    "rates": [{"entity_id": first_entity.entity_id, "rate": 0.25}],
                }
            )
        )
    assert err.value.translation_key == "tariff_site_mismatch"

    with pytest.raises(ServiceValidationError) as err:
        await handlers[(DOMAIN, "update_tariff")](
            SimpleNamespace(
                data={
                    "export_rate_entity": first_entity.entity_id,
                    "export_rate": 0.08,
                }
            )
        )
    assert err.value.translation_key == "tariff_rate_entity_invalid"


def test_advertised_entity_targets_pass_registered_schemas(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every entity picker must produce a payload its registered schema accepts."""
    registered = _register_service_metadata(hass, monkeypatch)
    descriptions = yaml.safe_load(SERVICES_YAML.read_text())
    fields = {
        "requested_message": "Heartbeat",
        "profile_id": "agf:test",
        "limit_watts": 5000,
        "confirm": True,
        "schedule_type": "dtg",
        "schedule_id": "schedule-1",
        "start_time": "01:00",
        "end_time": "02:00",
        "limit": 50,
        "days": [1],
    }
    for service, description in descriptions.items():
        if "entity" not in description.get("target", {}):
            continue
        data = {
            name: fields[name]
            for name, field in description.get("fields", {}).items()
            if field.get("required")
        }
        if service == "update_cfg_schedule":
            data["limit"] = 50
        if service == "update_tariff":
            data["rate"] = 0.25
        schema = registered[(DOMAIN, service)]["schema"]
        for target in ("sensor.enphase_target", ["sensor.enphase_target"]):
            assert schema({**data, "entity_id": target})["entity_id"] == [
                "sensor.enphase_target"
            ], service
        with pytest.raises(vol.Invalid):
            schema({**data, "entity_id": "invalid entity"})
        with pytest.raises(vol.Invalid):
            schema({**data, "entity_id": "sensor.enphase_target", "unknown": True})


def test_charger_actions_target_the_charging_switch() -> None:
    descriptions = yaml.safe_load(SERVICES_YAML.read_text())
    for action in (
        "start_charging",
        "stop_charging",
        "trigger_message",
        "sync_schedules",
    ):
        assert descriptions[action]["target"]["entity"] == {
            "integration": DOMAIN,
            "domain": "switch",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target_kind", ["entity_id", "device_id", "area_id", "floor_id", "label_id"]
)
async def test_charging_service_routes_ui_targets(
    hass: HomeAssistant, target_kind: str
) -> None:
    """A selected charger entity or area reaches only its owning charger."""
    coord = _fake_service_coordinator(site_id="target-site", serials={"charger-1"})
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "target-site"})
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    area = ar.async_get(hass).async_create("Target Garage")
    floor = fr.async_get(hass).async_create("Target Floor", level=0)
    ar.async_get(hass).async_update(area.id, floor_id=floor.floor_id)
    label = lr.async_get(hass).async_create("Target Chargers")
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "charger-1")}
    )
    registry.async_update_device(device.id, area_id=area.id, labels={label.label_id})
    unrelated_entry = MockConfigEntry(domain="hue", data={})
    unrelated_entry.add_to_hass(hass)
    unrelated_devices = [
        registry.async_get_or_create(
            config_entry_id=unrelated_entry.entry_id,
            identifiers={("hue", "garage-light")},
        ),
        registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, "site:target-site")}
        ),
        registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, "not-a-charger")}
        ),
    ]
    for unrelated in unrelated_devices:
        registry.async_update_device(
            unrelated.id, area_id=area.id, labels={label.label_id}
        )
    entity = er.async_get(hass).async_get_or_create(
        "switch",
        DOMAIN,
        f"{DOMAIN}_charger-1_charging_switch",
        config_entry=entry,
        device_id=device.id,
    )
    targets = {
        "entity_id": entity.entity_id,
        "device_id": device.id,
        "area_id": area.id,
        "floor_id": floor.floor_id,
        "label_id": label.label_id,
    }
    async_setup_services(hass)
    for service in ("start_charging", "stop_charging"):
        await hass.services.async_call(
            DOMAIN,
            service,
            {},
            target={target_kind: targets[target_kind]},
            blocking=True,
        )
    coord.async_start_charging.assert_awaited_once_with(
        "charger-1", requested_amps=None, connector_id=1
    )
    coord.async_stop_charging.assert_awaited_once_with("charger-1")

    if target_kind in {"area_id", "floor_id", "label_id"}:
        for service in ("start_charging", "stop_charging"):
            for invalid_device_id in [
                "missing-device",
                *(d.id for d in unrelated_devices),
            ]:
                with pytest.raises(ServiceValidationError):
                    await hass.services.async_call(
                        DOMAIN,
                        service,
                        {},
                        target={
                            target_kind: targets[target_kind],
                            "device_id": invalid_device_id,
                        },
                        blocking=True,
                    )
        # A group containing only unrelated devices must not silently succeed.
        registry.async_update_device(device.id, area_id=None, labels=set())
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "start_charging",
                {},
                target={target_kind: targets[target_kind]},
                blocking=True,
            )
        assert coord.async_start_charging.await_count == 1
        assert coord.async_stop_charging.await_count == 1


@pytest.mark.parametrize("action", ["stop_charging", "sync_schedules"])
async def test_charger_actions_skip_non_chargers_reached_through_a_group(
    hass: HomeAssistant, action: str
) -> None:
    site_id = "group-site"
    serial = "garage-charger"
    coord = _fake_service_coordinator(site_id=site_id, serials={serial})
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: site_id})
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    devices = dr.async_get(hass)
    charger = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, serial)}
    )
    gateway = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"type:{site_id}:envoy")}
    )
    entities = er.async_get(hass)
    charging = entities.async_get_or_create(
        "switch",
        DOMAIN,
        f"{DOMAIN}_{serial}_charging_switch",
        config_entry=entry,
        device_id=charger.id,
    )
    storm_guard = entities.async_get_or_create(
        "switch",
        DOMAIN,
        f"{DOMAIN}_site_{site_id}_storm_guard",
        config_entry=entry,
        device_id=gateway.id,
    )
    group_id = "group.garage_switches"
    hass.states.async_set(
        group_id, "off", {ATTR_ENTITY_ID: [charging.entity_id, storm_guard.entity_id]}
    )
    async_setup_services(hass)

    if action == "sync_schedules":
        handler = coord.schedule_sync.async_refresh
        expected = call(reason="service", serials=[serial])
    else:
        handler = coord.async_stop_charging
        expected = call(serial)

    await hass.services.async_call(
        DOMAIN, action, target={"entity_id": group_id}, blocking=True
    )
    assert handler.await_args_list == [expected]
    handler.reset_mock()

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            action,
            target={"entity_id": group_id, "device_id": gateway.id},
            blocking=True,
        )
    assert err.value.translation_key == "grid_site_required"
    handler.assert_not_awaited()


@pytest.mark.parametrize("action", ["stop_charging", "sync_schedules"])
async def test_charger_actions_honor_device_exclusions(
    hass: HomeAssistant, action: str
) -> None:
    """Exclude whole chargers from an area target before dispatching a command."""
    serials = ("driveway", "garage")
    coord = _fake_service_coordinator(site_id="target-site", serials=set(serials))
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "target-site"})
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    area = ar.async_get(hass).async_create("Charging")
    registry = dr.async_get(hass)
    devices = [
        registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, serial)}
        )
        for serial in serials
    ]
    for device in devices:
        registry.async_update_device(device.id, area_id=area.id)
    async_setup_services(hass)

    if action == "sync_schedules":
        handler = coord.schedule_sync.async_refresh
        expected = call(reason="service", serials=["garage"])
        await hass.services.async_call(
            DOMAIN, action, {"device_id": devices[1].id}, blocking=True
        )
        assert handler.await_args_list == [expected]
        handler.reset_mock()
    else:
        handler = coord.async_stop_charging
        expected = call("garage")

    await hass.services.async_call(
        DOMAIN,
        action,
        target={"area_id": area.id, "exclude": {"device_id": devices[0].id}},
        blocking=True,
    )
    assert handler.await_args_list == [expected]
    handler.reset_mock()

    exclude_all = {"device_id": [device.id for device in devices]}
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            action,
            target={"area_id": area.id, "exclude": exclude_all},
            blocking=True,
        )
    handler.assert_not_awaited()


async def test_charger_exclusions_preserve_device_and_entity_scope(
    hass: HomeAssistant,
) -> None:
    """An entity exclusion cannot replace a positive device selection."""
    site_id = "charging-site"
    serial = "charger-1"
    coord = _fake_service_coordinator(site_id=site_id, serials={serial})
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: site_id})
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    areas = ar.async_get(hass)
    device_area = areas.async_create("Garage")
    entity_area = areas.async_create("Driveway")
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, serial)}
    )
    registry.async_update_device(device.id, area_id=device_area.id)
    entities = er.async_get(hass)
    switch = entities.async_get_or_create(
        "switch",
        DOMAIN,
        "charger-switch",
        config_entry=entry,
        device_id=device.id,
        original_name="Charging",
    )
    entities.async_update_entity(switch.entity_id, area_id=entity_area.id)
    async_setup_services(hass)

    exclude_entity = {"entity_id": switch.entity_id}
    await hass.services.async_call(
        DOMAIN,
        "stop_charging",
        target={"device_id": device.id, "exclude": exclude_entity},
        blocking=True,
    )
    coord.async_stop_charging.assert_awaited_once_with(serial)
    coord.async_stop_charging.reset_mock()

    for exclude in (exclude_entity, {"area_id": device_area.id}):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "stop_charging",
                target={"entity_id": switch.entity_id, "exclude": exclude},
                blocking=True,
            )
        assert err.value.translation_key == "grid_site_required"
    coord.async_stop_charging.assert_not_awaited()


@pytest.mark.parametrize("selector", ["site_id", "config_entry_id"])
async def test_site_actions_keep_explicit_routing_within_the_remaining_target(
    hass: HomeAssistant, selector: str
) -> None:
    areas = ar.async_get(hass)
    area = areas.async_create("Sites")
    registry = dr.async_get(hass)
    site_routes = []
    for site_id in ("north", "south"):
        coord = _fake_service_coordinator(site_id=site_id, serials=set())
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: site_id})
        entry.add_to_hass(hass)
        entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        object.__setattr__(entry, "state", ConfigEntryState.LOADED)
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"site:{site_id}")}
        )
        registry.async_update_device(device.id, area_id=area.id)
        site_routes.append((coord, entry, device))
    (north, north_entry, north_device), (south, south_entry, south_device) = site_routes
    north_selector = (
        north_entry.entry_id if selector == "config_entry_id" else north.site_id
    )
    south_selector = (
        south_entry.entry_id if selector == "config_entry_id" else south.site_id
    )
    async_setup_services(hass)

    target = {"area_id": area.id, "exclude": {"device_id": south_device.id}}
    await hass.services.async_call(
        DOMAIN,
        "force_refresh",
        {selector: north_selector},
        target=target,
        blocking=True,
    )
    north.async_request_refresh.assert_awaited_once_with()
    south.async_request_refresh.assert_not_awaited()
    north.async_request_refresh.reset_mock()

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "force_refresh",
            {selector: south_selector},
            target=target,
            blocking=True,
        )
    assert err.value.translation_key == "grid_site_required"

    entities = er.async_get(hass)
    sensor = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        "north-power",
        config_entry=north_entry,
        device_id=north_device.id,
        original_name="Power",
    )
    entities.async_update_entity(
        sensor.entity_id, area_id=areas.async_create("Other area").id
    )
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "force_refresh",
            {selector: north_selector},
            target={"entity_id": sensor.entity_id, "exclude": {"area_id": area.id}},
            blocking=True,
        )
    assert err.value.translation_key == "grid_site_required"
    north.async_request_refresh.assert_not_awaited()
    south.async_request_refresh.assert_not_awaited()


def test_targeted_service_rejects_exclude_without_positive_target(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exclusion alone cannot be combined with direct routing data."""
    registered = _register_service_metadata(hass, monkeypatch)
    schema = registered[(DOMAIN, "force_refresh")]["schema"]
    with pytest.raises(vol.Invalid):
        schema({"site_id": "target-site", "exclude": {"device_id": "excluded"}})


async def test_site_action_uses_loaded_owner_of_a_standalone_charger(
    hass: HomeAssistant,
) -> None:
    site_id = "charger-site"
    serial = "standalone-charger"
    coord = _fake_service_coordinator(site_id=site_id, serials={serial})
    owner = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: site_id})
    owner.add_to_hass(hass)
    owner.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(owner, "state", ConfigEntryState.LOADED)
    unloaded = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: "unloaded"})
    unloaded.add_to_hass(hass)
    registry = dr.async_get(hass)
    charger = registry.async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={(DOMAIN, serial)}
    )
    # A registry association alone cannot turn a foreign device into a charger.
    unrelated = registry.async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("hue", "light")}
    )
    offline_charger = registry.async_get_or_create(
        config_entry_id=unloaded.entry_id, identifiers={(DOMAIN, "offline-charger")}
    )
    async_setup_services(hass)

    target = {
        "device_id": [charger.id, unrelated.id],
        "exclude": {"device_id": unrelated.id},
    }
    for selector in ({"site_id": site_id}, {"config_entry_id": owner.entry_id}):
        await hass.services.async_call(
            DOMAIN, "force_refresh", selector, target=target, blocking=True
        )
    assert coord.async_request_refresh.await_count == 2
    coord.async_request_refresh.reset_mock()

    for device in (unrelated, offline_charger):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                DOMAIN,
                "force_refresh",
                {"site_id": site_id},
                target={"device_id": device.id, "exclude": {"device_id": charger.id}},
                blocking=True,
            )
        assert err.value.translation_key == "grid_site_required"
    coord.async_request_refresh.assert_not_awaited()


async def test_clear_reauth_issue_rejects_a_fully_excluded_target(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_delete = MagicMock()
    monkeypatch.setattr(
        "custom_components.enphase_ev.services.ir.async_delete_issue", issue_delete
    )
    async_setup_services(hass)

    selected = {"entity_id": "sensor.enphase_excluded"}
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "clear_reauth_issue",
            target={**selected, "exclude": selected},
            blocking=True,
        )
    assert err.value.translation_key == "grid_site_required"
    issue_delete.assert_not_called()


@pytest.mark.asyncio
async def test_validate_schedule_entity_target_routes_selected_site(
    hass: HomeAssistant,
) -> None:
    """The issue's DTG payload passes validation and calls the selected site's API."""
    coords = []
    entities = []
    for site_id in ("selected-site", "other-site"):
        coord = _fake_service_coordinator(site_id=site_id, serials=set())
        coord.battery_write_access_confirmed = True
        coord.client = SimpleNamespace(
            validate_battery_schedule=AsyncMock(return_value={"valid": True})
        )
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_SITE_ID: site_id})
        entry.add_to_hass(hass)
        entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        object.__setattr__(entry, "state", ConfigEntryState.LOADED)
        entities.append(
            er.async_get(hass).async_get_or_create(
                "switch", DOMAIN, f"{site_id}-dtg", config_entry=entry
            )
        )
        coords.append(coord)
    async_setup_services(hass)
    result = await hass.services.async_call(
        DOMAIN,
        "validate_schedule",
        {"schedule_type": "dtg"},
        target={"entity_id": entities[0].entity_id},
        blocking=True,
        return_response=True,
    )
    assert result == {"valid": True}
    coords[0].client.validate_battery_schedule.assert_awaited_once_with("dtg")
    coords[1].client.validate_battery_schedule.assert_not_awaited()
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "validate_schedule",
            {"schedule_type": "dtg"},
            target={"entity_id": [entity.entity_id for entity in entities]},
            blocking=True,
        )


@pytest.mark.asyncio
async def test_export_limit_actions_route_to_selected_site(hass, monkeypatch):
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="export-site", serials=set())
    coord.export_limit_runtime = SimpleNamespace(
        async_apply=AsyncMock(return_value={"request_status": "pending"}),
        async_refresh=AsyncMock(return_value={"request_status": "confirmed"}),
    )
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_SITE_ID: "export-site", CONF_SITE_ONLY: True}
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    runtime = coord.export_limit_runtime
    for action, data in (
        ("set_export_limit", {"limit_watts": 0}),
        ("disable_export_limit", {}),
        ("refresh_export_limit", {}),
    ):
        result = await handlers[(DOMAIN, action)](
            SimpleNamespace(data={"site_id": "export-site", **data})
        )
        assert "request_status" in result
        with pytest.raises(ServiceValidationError):
            await handlers[(DOMAIN, action)](
                SimpleNamespace(data={"site_id": "missing", **data})
            )
    assert runtime.async_apply.await_args_list[0].args == (0,)
    assert runtime.async_apply.await_args_list[1].args == (None,)
    assert all(
        c.kwargs == {"confirm": True, "slew_rate": None}
        for c in runtime.async_apply.await_args_list
    )
    runtime.async_refresh.assert_awaited_once()


def test_export_limit_action_schema_and_selector(hass, monkeypatch):
    registered = _register_service_metadata(hass, monkeypatch)
    schema = registered[(DOMAIN, "set_export_limit")]["schema"]
    for watts in (0, 1, 100000):
        assert schema({"site_id": "123", "limit_watts": watts})["limit_watts"] == watts
    for watts in (-1, 100001, 0.5, True, "5"):
        with pytest.raises((ServiceValidationError, vol.Invalid)):
            schema({"limit_watts": watts})
    with pytest.raises(vol.Invalid):
        schema({"limit_watts": 0, "confirm": True})
    description = yaml.safe_load(SERVICES_YAML.read_text())
    assert description["set_export_limit"]["fields"]["limit_watts"]["selector"][
        "number"
    ] == {"min": 0, "max": 100000, "step": 1, "unit_of_measurement": "W", "mode": "box"}

    for action in ("set_export_limit", "disable_export_limit", "refresh_export_limit"):
        assert "confirm" not in description[action]["fields"]
    assert registered[(DOMAIN, "disable_export_limit")]["schema"](
        {"site_id": "123"}
    ) == {"site_id": "123"}


async def test_export_limit_actions_optional_slew(hass, monkeypatch):
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="export-site", serials=set())
    coord.export_limit_runtime = SimpleNamespace(async_apply=AsyncMock(return_value={}))
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_SITE_ID: "export-site", CONF_SITE_ONLY: True}
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    for action, watts in (("set_export_limit", 3000), ("disable_export_limit", None)):
        data = {"site_id": "export-site", "slew_rate": 12.25}
        if watts is not None:
            data["limit_watts"] = watts
        await handlers[(DOMAIN, action)](SimpleNamespace(data=data))
        coord.export_limit_runtime.async_apply.assert_awaited_with(
            watts, confirm=True, slew_rate=12.25
        )


@pytest.mark.parametrize(
    "start_time", ["15:90", "01:-1", "24:01", "-1:60", "9:3", 45.5, "inf"]
)
async def test_guided_tariff_rejects_invalid_clock_before_cloud_read(
    hass,
    monkeypatch,
    coordinator_factory,
    config_entry,
    bind_loaded_enphase_entry,
    start_time,
):
    coord = coordinator_factory()
    coord.client.site_tariff = AsyncMock()
    coord.client.site_tariff_update = AsyncMock()
    bind_loaded_enphase_entry(coord)
    service = _register_service_metadata(hass, monkeypatch)[(DOMAIN, "update_tariff")]
    data = service["schema"](
        {
            "config_entry_id": config_entry.entry_id,
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_periods": [
                {"start_time": start_time, "end_time": "24:00", "rate": 0.42}
            ],
        }
    )
    with pytest.raises(ServiceValidationError) as err:
        await service["handler"](SimpleNamespace(data=data))
    assert err.value.translation_key == "tariff_structure_invalid"
    coord.client.site_tariff.assert_not_awaited()
    coord.client.site_tariff_update.assert_not_awaited()


@pytest.mark.parametrize(
    ("workdays", "other_days", "expected_ids"),
    [
        ([1, 2, 3, 4, 5], [6, 7], ["weekday", "weekend"]),
        ([1, 3, 5], [2, 4, 6, 7], ["days-1-3-5", "days-2-4-6-7"]),
    ],
)
async def test_guided_tariff_writes_distinct_unnamed_day_groups(
    hass,
    monkeypatch,
    coordinator_factory,
    config_entry,
    bind_loaded_enphase_entry,
    workdays,
    other_days,
    expected_ids,
):
    coord = coordinator_factory()
    coord.client.site_tariff = AsyncMock(return_value={})
    coord.client.site_tariff_update = AsyncMock(return_value={})
    coord.tariff_runtime._async_finish_write = AsyncMock()
    bind_loaded_enphase_entry(coord)
    service = _register_service_metadata(hass, monkeypatch)[(DOMAIN, "update_tariff")]
    data = service["schema"](
        {
            "config_entry_id": config_entry.entry_id,
            "configure_import_tariff": True,
            "import_tariff_type": "tou",
            "import_variation": "weekends",
            "import_periods": [
                {
                    "days": workdays,
                    "period_type": "peak",
                    "start_time": "15:00",
                    "end_time": 1260,
                    "rate": 0.42,
                },
                {"days": other_days, "period_type": "off-peak", "rate": 0.24},
                {
                    "days": workdays[::-1],
                    "period_type": "off-peak",
                    "start_time": 1260,
                    "end_time": "24:00",
                    "rate": 0.19,
                },
            ],
        }
    )
    await service["handler"](SimpleNamespace(data=data))
    coord.client.site_tariff_update.assert_awaited_once()
    groups = coord.client.site_tariff_update.await_args.args[0]["purchase"]["seasons"][
        0
    ]["days"]
    assert [g["id"] for g in groups] == expected_ids
    assert [g["days"] for g in groups] == [workdays, other_days]
    assert [
        [(p["startTime"], p["endTime"], p["rate"]) for p in g["periods"]]
        for g in groups
    ] == [
        [(900, 1260, "0.42"), (1260, 1440, "0.19")],
        [("", "", "0.24")],
    ]


async def test_guided_tariff_combines_periods_in_same_day_group(hass, monkeypatch):
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="tariff-site", serials=set())
    coord.tariff_runtime = SimpleNamespace(async_update_tariff=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_SITE_ID: "tariff-site", CONF_SITE_ONLY: True}
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    await handlers[(DOMAIN, "update_tariff")](
        SimpleNamespace(
            data={
                "site_id": "tariff-site",
                "configure_import_tariff": True,
                "import_tariff_type": "tou",
                "import_periods": [
                    {"start_time": "00:00", "end_time": "12:00", "rate": 0.2},
                    {"start_time": "12:00", "end_time": "23:59", "rate": 0.3},
                ],
            }
        )
    )
    tariff = coord.tariff_runtime.async_update_tariff.await_args.kwargs[
        "purchase_tariff"
    ]
    assert len(tariff["seasons"][0]["days"][0]["periods"]) == 2


@pytest.mark.parametrize("payload_timezone", [None, "America/Denver"])
@pytest.mark.parametrize("create", [False, True])
async def test_schedule_uses_report_then_site_timezone(
    hass,
    monkeypatch,
    coordinator_factory,
    config_entry,
    bind_loaded_enphase_entry,
    payload_timezone,
    create,
):
    coord = coordinator_factory()
    coord._battery_user_is_owner = True
    coord._battery_timezone = None
    coord.inventory_state.cloud_metadata["timezone"] = "Australia/Melbourne"
    coord._battery_schedules_payload = {
        "timezone": None if create else payload_timezone,
        "cfg": {
            "timezone": payload_timezone if create else None,
            "details": (
                []
                if create
                else [
                    {"scheduleId": "abc123", "startTime": "02:00", "endTime": "05:00"}
                ]
            ),
        },
    }
    coord.note_endpoint_family_success("battery_schedules")
    coord._endpoint_family_state("battery_schedules").last_success_mono -= 90
    coord.client.battery_schedules = AsyncMock(
        return_value=coord._battery_schedules_payload
    )
    coord._battery_schedules_payload = {}
    coord.client.validate_battery_schedule = AsyncMock(return_value={"valid": True})
    write = AsyncMock()
    if create:
        coord.client.create_battery_schedule = write
    else:
        coord.client.update_battery_schedule = write
    coord.battery_runtime.async_commit_cfg_schedule_write = AsyncMock()
    coord.async_request_background_refresh = AsyncMock()
    bind_loaded_enphase_entry(coord)
    service = _register_service_handlers(hass, monkeypatch)[
        (DOMAIN, "add_schedule" if create else "update_schedule")
    ]
    await service(
        SimpleNamespace(
            data={
                "config_entry_id": config_entry.entry_id,
                **({} if create else {"schedule_id": "abc123"}),
                "schedule_type": "cfg",
                "start_time": time(2),
                "end_time": time(5),
                "days": [1, 2, 3, 4, 5, 6, 7],
                "limit": 95,
                "confirm": True,
            }
        )
    )
    coord.async_request_background_refresh.assert_awaited_once_with()
    assert write.await_args.kwargs["timezone"] == (
        payload_timezone or "Australia/Melbourne"
    )


async def test_delete_schedule_without_cached_inventory(hass, monkeypatch):
    handlers = _register_service_handlers(hass, monkeypatch)
    coord = _fake_service_coordinator(site_id="battery-site", serials=set())
    coord.battery_runtime = SimpleNamespace(
        async_prepare_schedule_edit=AsyncMock(),
        async_delete_battery_schedule_batch=AsyncMock(),
    )
    coord._battery_schedules_payload = {}
    coord.battery_write_access_confirmed = True
    coord.client = SimpleNamespace(delete_battery_schedule=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_SITE_ID: "battery-site", CONF_SITE_ONLY: True}
    )
    entry.add_to_hass(hass)
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    await handlers[(DOMAIN, "delete_schedule")](
        SimpleNamespace(
            data={
                "site_id": "battery-site",
                "schedule_id": "schedule-1",
                "confirm": True,
            }
        )
    )
    coord.battery_runtime.async_prepare_schedule_edit.assert_awaited_once_with()
    coord.battery_runtime.async_delete_battery_schedule_batch.assert_awaited_once()
