"""Export Limit boundaries, durable verification and native options UI."""

from __future__ import annotations

import asyncio
from copy import copy
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, call, patch

import aiohttp
import pytest
from homeassistant import data_entry_flow
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.enphase_ev.api import EnphaseEVClient, Unauthorized
from custom_components.enphase_ev import async_remove_entry
from custom_components.enphase_ev.api_client.export_limit_surface import (
    export_limit_write_trace,
    InvalidExportLimitForm,
    parse_form,
    read_form,
    read_settings,
    write_settings,
)
from custom_components.enphase_ev.cloud_retry import retry_after_delay
from custom_components.enphase_ev.const import (
    DOMAIN,
    OPT_EXPORT_LIMIT_CONTROLS_ENABLED,
    OPT_EXPORT_LIMIT_DEFAULT_WATTS,
    OPT_EXPORT_LIMIT_SLEW_RATE,
)
from custom_components.enphase_ev.export_limit_runtime import (
    ExportLimitRuntime,
    parse_settings,
    validate_watts,
)
from custom_components.enphase_ev.options_flow import OptionsFlowHandler
from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData
from custom_components.enphase_ev.sensor import EnphaseExportLimitSensor


def payload(**changes):
    settings = dict(
        enable=True,
        export_limit=True,
        enable_dynamic_limiting=False,
        reference_value=3,
        free_limit_value=5000,
        slew_rate=6000,
    )
    settings.update(changes)
    return {
        "data": {
            "gateway_settings": [
                {
                    "device_id": "200",
                    "site_id": "123",
                    "device_type": "ENVOY",
                    "pel_settings_infos": settings,
                }
            ]
        },
        "errors": None,
    }


def form(extra=""):
    return (
        '<form action="/site_pel_settings/123" method="post"><input name="authenticity_token" value="secret"><input name="info_pel_settings_info[settings_view]" value="true">'
        + "".join(
            f'<input name="info_pel_settings_info[{name}]" value="{value}">'
            for name, value in (
                ("enable_dynamic_limiting", "false"),
                ("export_limit", "true"),
                ("reference_value", "3"),
                ("free_limit_value", "5000"),
                ("slew_rate", "6000"),
            )
        )
        + extra
        + "</form>"
    )


@pytest.mark.parametrize(
    "value", [-1, 100001, 0.5, True, False, None, "5", float("nan"), float("inf")]
)
def test_invalid_watts(value):
    with pytest.raises(ServiceValidationError):
        validate_watts(value)


@pytest.mark.parametrize("value", [0, 1, 100000, 5000.0])
def test_valid_watts(value):
    assert validate_watts(value) == value


def test_settings_semantics_and_identity():
    snapshot = parse_settings(payload(), "123")
    assert snapshot.state == "limited"
    assert replace(snapshot, watts=0.0).state == "zero_export"
    assert replace(snapshot, enabled=False).state == "disabled"
    for changes in [
        dict(export=False),
        dict(dynamic=True),
        dict(reference=1),
        dict(watts=0.5),
        dict(watts=-1),
        dict(slew=0),
    ]:
        assert replace(snapshot, **changes).state == "unsupported"
    for data in [
        None,
        {},
        {"errors": ["denied"]},
        {"data": {}},
        {"data": {"gateway_settings": []}},
        {"data": {"gateway_settings": [None]}},
        {"data": {"gateway_settings": [{}, {}]}},
    ]:
        assert parse_settings(data, "123") is None
    assert parse_settings(payload(), "456") is None
    for key, value in [
        ("device_id", None),
        ("device_id", ""),
        ("device_type", "other"),
        ("pel_settings_infos", None),
    ]:
        data = payload()
        data["data"]["gateway_settings"][0][key] = value
        assert parse_settings(data, "123") is None
    for changes in [
        dict(enable="false"),
        dict(free_limit_value=None),
        dict(slew_rate=float("nan")),
        dict(reference_value=True),
    ]:
        assert parse_settings(payload(**changes), "123") is None


def test_form_successful_controls():
    html = """<input name="dup" value="a"><input name="dup" value="b">
      <input name="disabled" disabled value="x"><input type="radio" name="r" value="no">
      <input type="radio" name="r" value="yes" checked><input type="checkbox" name="c" checked>
      <input type="submit" name="submit" value="no"><input name="blank">
      <textarea name="notes">a&amp;amp;b<input name="markup"></textarea><select name="s"><option>first</option><option value="second" selected>Second</option></select>
      <select name="default"><option value="first">First</option></select>
      <select name="multi" multiple><option selected value="a">A</option><option selected value="b">B</option><option disabled value="c">C</option></select>
      <fieldset><input name="last" value="ok"></fieldset>"""
    fields = parse_form(form(html), "123")
    assert ("dup", "a") in fields and ("dup", "b") in fields
    assert ("r", "yes") in fields and ("r", "no") not in fields
    assert ("c", "on") in fields and ("blank", "") in fields
    assert ("notes", 'a&amp;b<input name="markup">') in fields
    assert ("s", "second") in fields
    assert ("default", "first") in fields
    assert ("multi", "a") in fields and ("multi", "b") in fields
    assert not any(k in ("submit", "disabled", "markup") for k, _ in fields)


@pytest.mark.parametrize(
    "html",
    [
        "",
        '<form action="/login"></form>',
        form().replace("secret", ""),
        form() + form(),
        form().replace("</form>", ""),
        form('<input type="password" name="password">'),
        form('<input type="file" name="file">'),
        form("<fieldset disabled></fieldset>"),
        form('<select name="x"><optgroup disabled></optgroup></select>'),
        form().replace(
            "/site_pel_settings/123", "https://evil.invalid/site_pel_settings/123"
        ),
        form().replace("/site_pel_settings/123", "https://["),
        form().replace("info_pel_settings_info[slew_rate]", "other"),
    ],
)
def test_invalid_forms(html):
    with pytest.raises(InvalidExportLimitForm):
        parse_form(html, "123")


@pytest.mark.parametrize(
    "tag", ["template", "iframe", "textarea", "noscript", "plaintext", "svg", "math"]
)
def test_form_markup_in_inactive_document_content_is_unavailable(tag):
    with pytest.raises(InvalidExportLimitForm):
        parse_form(f"<{tag}>Preview: {form()}</{tag}>", "123")


def test_active_pel_form_ignores_inactive_controls_and_duplicates():
    duplicate = f"<svg/><template><template>{form()}</template></template>"
    inert_fields = (
        '<template><input name="authenticity_token" value="wrong"></template>'
    )
    assert parse_form(duplicate + form(inert_fields), "123") == parse_form(
        form(), "123"
    )


@pytest.mark.parametrize(
    "html",
    [
        f"<template>{form()}</template>",
        f"<template/>{form()}</template>",
        f"<textarea/>{form()}</textarea>",
        f"<iframe/>{form()}</iframe>",
        f"<template><plaintext></template>{form()}",
        f"<svg><foreignObject><plaintext></foreignObject></svg>{form()}",
        f'<form action="/other">{form()}</form>',
        f"<select>{form()}</select>",
        f"<svg>{form()}</svg>",
        form(
            '<svg><foreignObject><input name="authenticity_token" value="duplicate"></foreignObject></svg>'
        ),
        form().replace("<form ", '<form id="pel" ')
        + '<input name="authenticity_token" value="duplicate" form="pel">',
        form().replace("<form ", '<form id="pel" ')
        + '<svg><foreignObject><input name="authenticity_token" value="duplicate" form="pel"></foreignObject></svg>',
        form().replace("<form ", '<form id="pel" ')
        + '<select name="authenticity_token" form="pel"><option value="duplicate">Duplicate</option></select>',
    ],
)
async def test_export_limit_does_not_submit_an_inactive_form(runtime, html):
    client = runtime.coordinator.client
    client.async_get_export_limit_form.side_effect = lambda: parse_form(html, "123")
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_apply(0, confirm=True)
    assert caught.value.translation_key == "export_limit_unavailable"
    assert runtime.pending is None
    client.async_set_export_limit.assert_not_awaited()


async def test_api_surface_and_facade():
    client = EnphaseEVClient(
        SimpleNamespace(cookie_jar=SimpleNamespace(filter_cookies=lambda _: {})),
        "123",
        "token",
        "cookie",
    )
    client._json = AsyncMock(return_value=payload())
    client._text_response = AsyncMock(
        return_value=SimpleNamespace(status=200, text=form(), location=None)
    )
    assert await client.async_get_export_limit_settings() == payload()
    fields = await client.async_get_export_limit_form()
    assert client._text_response.call_args.kwargs["headers"] == {
        "Accept": "text/html,application/xhtml+xml",
        "X-Requested-With": None,
    }
    assert client._text_response.call_args.kwargs["use_cookie_header_only"] is True
    await client.async_set_export_limit(
        fields + [("_method", "put"), ("dup", "a"), ("dup", "b")], 0, 6000
    )
    call = client._text_response.call_args
    assert call.args[0] == "PUT"
    assert call.kwargs["allow_replay"] is False
    assert call.kwargs["allow_reauth"] is False
    assert call.kwargs["allow_redirects"] is False
    assert call.kwargs["use_cookie_header_only"] is True
    assert call.kwargs["headers"] == {
        "Accept": "text/html,application/xhtml+xml",
        "X-Requested-With": None,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    assert "dup=a&dup=b" in call.kwargs["data"]
    assert "_method" not in call.kwargs["data"]
    assert "free_limit_value%5D=0" in call.kwargs["data"]
    await write_settings(client, fields, None, 6000)
    assert "disable_settings" in client._text_response.call_args.kwargs["data"]
    client._text_response.return_value.location = "/login"
    await write_settings(client, fields, 5, 6000)
    client._text_response.return_value.status = 302
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    with pytest.raises(ActivationSessionExpired):
        await read_form(client)
    with pytest.raises(ActivationSessionExpired):
        await write_settings(client, fields, 5, 6000)
    client._text_response.return_value.location = "https://other.example/login"
    await write_settings(client, fields, 5, 6000)
    client._text_response.return_value.location = None
    client._text_response.return_value.status = 302
    with pytest.raises(InvalidExportLimitForm):
        await read_form(client)
    assert await read_settings(client) == payload()


def _export_write_failure(error):
    """Simulate an error received after request headers are admitted."""

    async def write(*_args, before_write):
        before_write()
        raise error

    return write


@pytest.fixture
def runtime(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"site_id": "123"},
        options={OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True},
    )
    entry.add_to_hass(hass)
    coord = SimpleNamespace(
        hass=hass,
        config_entry=entry,
        site_id="123",
        async_update_listeners=MagicMock(),
        client=SimpleNamespace(
            async_get_export_limit_settings=AsyncMock(return_value=payload()),
            async_get_export_limit_gateway=AsyncMock(
                side_effect=aiohttp.ClientResponseError(None, (), status=500)
            ),
            activation_auth_revision=0,
            credential_revision=0,
            async_prepare_activation_auth=AsyncMock(return_value=True),
            async_get_export_limit_summary=AsyncMock(return_value={}),
            async_get_activation_device_list=AsyncMock(return_value={"devices": []}),
            devices_details=AsyncMock(
                return_value={"envoys": [{"id": 200, "serial_number": "test-envoy"}]}
            ),
            async_get_export_limit_form=AsyncMock(
                return_value=parse_form(form(), "123")
            ),
            async_set_export_limit=AsyncMock(),
        ),
    )
    coord.client.credential_digest = lambda: str(
        coord.client.credential_revision
    ).encode()

    async def set_export_limit(_fields, _watts, _slew, *, before_write):
        before_write()

    coord.client.async_set_export_limit.side_effect = set_export_limit
    runtime = ExportLimitRuntime(coord)
    coord.export_limit_runtime = runtime
    entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
    runtime._store = SimpleNamespace(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock()
    )
    with patch.object(runtime, "_schedule"):
        yield runtime
    runtime.stop()


async def test_default_off_and_opt_in(runtime, hass):
    entry = runtime.coordinator.config_entry
    hass.config_entries.async_update_entry(entry, options={})
    await runtime.async_start()
    runtime.coordinator.client.async_get_export_limit_settings.assert_not_called()
    with pytest.raises(ServiceValidationError) as err:
        await runtime.async_refresh()
    assert err.value.translation_key == "export_limit_disabled"
    flow = OptionsFlowHandler(entry)
    flow.hass = hass
    result = await flow.async_step_export_limit()
    assert result["data_schema"]({}) == {}
    assert result["errors"]["base"] == "export_limit_disabled"
    features = flow._build_features_schema()(
        {"device_features": {}, "advanced_features": {}}
    )
    assert features["advanced_features"][OPT_EXPORT_LIMIT_CONTROLS_ENABLED] is False
    with patch.object(flow, "_settings_type_keys", return_value=[]):
        result = await flow.async_step_features(
            {"device_features": {OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True}}
        )
    assert result["data"][OPT_EXPORT_LIMIT_CONTROLS_ENABLED] is True
    runtime.coordinator.client.async_set_export_limit.assert_not_called()


async def test_delayed_cleanup_does_not_redisplay_old_rejection(runtime, hass):
    runtime._store.async_save.side_effect = [OSError(), None]
    await runtime._handle_failed_submission_best_effort()
    assert runtime._unsent_cleanup_pending
    hass.data[runtime._cleanup_display_deadline_key] = hass.loop.time() - 1
    await runtime._clear_unsent_intent()
    assert runtime.request_status == "rejected"
    assert not runtime.rejection_visible
    assert not runtime._unsent_cleanup_pending


async def test_export_retry_replaces_rejection_timer(runtime):
    await runtime._clear_unsent_intent()
    assert runtime.rejection_visible
    await runtime.async_apply(0, confirm=True)
    assert not runtime.rejection_visible
    assert runtime.request_status == "pending"


async def test_apply_and_readback(runtime):
    client = runtime.coordinator.client
    snapshot = await runtime.async_prepare()
    result = await runtime.async_apply(0, confirm=True, expected=snapshot)
    assert result["confirmed_watts"] == 5000
    assert result["requested_watts"] == 0
    assert result["request_status"] == "pending"
    client.async_set_export_limit.assert_awaited_once_with(
        parse_form(form(), "123"), 0, 6000, before_write=ANY
    )
    with pytest.raises(ServiceValidationError) as err:
        await runtime.async_apply(3000, confirm=True)
    assert err.value.translation_key == "export_limit_pending"
    client.async_get_export_limit_settings.return_value = payload(free_limit_value=0)
    result = await runtime.async_refresh()
    assert result["confirmed_watts"] == 0 and result["request_status"] == "confirmed"
    assert runtime.pending is None
    client.async_get_export_limit_settings.return_value = payload(enable=False)
    await runtime.async_apply(None, confirm=True)
    assert client.async_set_export_limit.await_count == 1  # Already disabled.
    assert runtime.attributes()["confirmed_watts"] is None


async def test_disable_slew_and_gateway_verification(runtime):
    await runtime.async_apply(None, confirm=True)
    assert runtime.attributes()["requested_action"] == "disable"
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.return_value = payload(
        enable=False, slew_rate=5
    )
    await runtime.async_refresh()
    assert runtime.pending is not None
    client.async_get_export_limit_settings.return_value = payload(enable=False)
    await runtime.async_refresh()
    assert runtime.request_status == "confirmed"


async def test_gates_and_noop(runtime):
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(5, confirm=False)
    snapshot = await runtime.async_prepare()
    await runtime.async_apply(5000, confirm=True)
    runtime.coordinator.client.async_set_export_limit.assert_not_called()
    with pytest.raises(ServiceValidationError) as err:
        await runtime.async_apply(
            5, confirm=True, expected=replace(snapshot, watts=4000.0)
        )
    assert err.value.translation_key == "export_limit_changed"
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        enable_dynamic_limiting=True
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(5, confirm=True)
    runtime.coordinator.client.async_get_export_limit_settings.return_value = {}
    with pytest.raises(ServiceValidationError):
        await runtime.async_prepare()


@pytest.mark.parametrize(
    "failure",
    [
        Unauthorized(),
        aiohttp.ClientResponseError(None, (), status=403),
        aiohttp.ClientResponseError(None, (), status=500),
        TimeoutError(),
    ],
)
async def test_write_failure_never_replays(runtime, failure):
    runtime.coordinator.client.async_set_export_limit.side_effect = (
        _export_write_failure(failure)
    )
    if isinstance(failure, Unauthorized) or getattr(failure, "status", None) == 403:
        with pytest.raises(ServiceValidationError):
            await runtime.async_apply(0, confirm=True)
        assert runtime.pending is None and runtime.request_status == "rejected"
    else:
        await runtime.async_apply(0, confirm=True)
        assert runtime.pending is not None and runtime.request_status == "unconfirmed"
    assert runtime.coordinator.client.async_set_export_limit.await_count == 1


async def test_preflight_failure_and_read_failure(runtime):
    client = runtime.coordinator.client
    client.async_get_export_limit_form.side_effect = Unauthorized()
    with pytest.raises(ServiceValidationError):
        await runtime.async_prepare()
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    client.async_set_export_limit.assert_not_called()
    client.async_get_export_limit_settings.side_effect = TimeoutError()
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh()
    assert runtime.snapshot is None
    await runtime.async_start()
    runtime._schedule.assert_called()


async def test_timeout_resume_and_corrupt_storage(runtime):
    await runtime.async_apply(0, confirm=True)
    runtime.pending["started"] -= 601
    saved = {"pending": dict(runtime.pending)}
    runtime._loaded = False
    runtime._store.async_load.return_value = saved
    await runtime.async_refresh()
    assert runtime.request_status == "unconfirmed"
    assert runtime.coordinator.client.async_set_export_limit.await_count == 1
    runtime._loaded = False
    runtime.pending = None
    runtime._store.async_load.return_value = {"pending": {"gateway": "x"}}
    await runtime.async_refresh()
    assert runtime.pending is None


async def test_immediate_read_failure(runtime):
    runtime.coordinator.client.async_get_export_limit_settings.side_effect = [
        payload(),
        TimeoutError(),
    ]
    await runtime.async_apply(0, confirm=True)
    assert runtime.request_status == "unconfirmed" and runtime.snapshot is None


@pytest.mark.parametrize(
    "status", ["idle", "pending", "confirmed", "unconfirmed", "rejected"]
)
@pytest.mark.parametrize(
    "pending", [None, {"watts": 0}, {"watts": 3000}, {"watts": None}]
)
async def test_options_menu_shows_pending_setting(runtime, hass, status, pending):
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = hass
    runtime.request_status = status
    runtime.pending = pending
    result = await flow.async_step_export_limit_action()
    expected = (
        "None"
        if pending is None
        else "Disabled" if pending["watts"] is None else f"{pending['watts']} W"
    )
    assert result["description_placeholders"]["pending"] == expected


async def test_options_menu_clears_pending_setting_after_readback(runtime, hass):
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = hass
    await runtime.async_apply(0, confirm=True)
    result = await flow.async_step_export_limit_action()
    assert result["description_placeholders"]["pending"] == "0 W"
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        free_limit_value=0
    )
    await runtime.async_refresh()
    assert runtime.request_status == "confirmed"
    assert runtime.pending is None
    result = await flow.async_step_export_limit_action()
    assert result["description_placeholders"]["pending"] == "None"


async def test_options_flow(runtime, hass):
    entry = runtime.coordinator.config_entry
    flow = OptionsFlowHandler(entry)
    flow.hass = hass
    menu = await flow.async_step_export_limit()
    assert menu["menu_options"] == [
        "export_limit_defaults",
        "export_limit_set",
        "export_limit_disable",
    ]
    result = await flow.async_step_export_limit_set()
    assert result["step_id"] == "export_limit_set"
    assert result["last_step"] is False
    result = await flow.async_step_export_limit_set({"limit_watts": 0.5})
    assert result["errors"]["base"] == "export_limit_invalid"
    result = await flow.async_step_export_limit_set({"limit_watts": 3000})
    assert result["description_placeholders"]["requested"] == "3000 W"
    result = await flow.async_step_export_limit_confirm({"confirm": False})
    assert result["errors"]["base"] == "export_limit_confirmation"
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    assert result["step_id"] == "export_limit_submitted"
    assert (await flow.async_step_export_limit_submitted({}))["type"] == "create_entry"
    result = await flow.async_step_export_limit_set({"limit_watts": 0})
    assert result["step_id"] == "export_limit_confirm"
    assert result["description_placeholders"]["requested"] == "0 W"
    assert flow._export_watts == 0
    await flow.async_step_export_limit_disable()
    assert flow._export_watts is None
    flow._export_snapshot = None
    assert (await flow.async_step_export_limit_confirm())[
        "step_id"
    ] == "export_limit_action"


async def test_options_errors_and_disable(runtime, hass):
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = hass
    await flow.async_step_export_limit()
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        free_limit_value=4000
    )
    await flow.async_step_export_limit_set({"limit_watts": 1000})
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    assert result["errors"]["base"] == "export_limit_changed"
    assert flow._export_snapshot.watts == 4000
    runtime.coordinator.client.async_get_export_limit_form.side_effect = Unauthorized()
    result = await flow.async_step_export_limit()
    assert result["errors"]["base"] == "export_limit_unavailable"
    with patch.object(flow, "_settings_type_keys", return_value=[]):
        result = await flow.async_step_features(
            {"device_features": {OPT_EXPORT_LIMIT_CONTROLS_ENABLED: False}}
        )
    assert result["data"][OPT_EXPORT_LIMIT_CONTROLS_ENABLED] is False
    runtime.coordinator.client.async_set_export_limit.assert_not_called()


async def test_poll_and_stop(runtime):
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.ExportLimitRuntime._wait_for_poll",
        new_callable=AsyncMock,
    ) as sleep:

        async def stop_after_sleep(_):
            runtime._stopped = True

        sleep.side_effect = stop_after_sleep
        await runtime._poll()
        assert sleep.call_args.args == (60,)
    runtime._stopped = False
    task = asyncio.create_task(asyncio.sleep(10))
    runtime._task = task
    assert runtime.stop() is task
    await asyncio.gather(task, return_exceptions=True)


async def test_sensor_readback_and_availability(runtime):
    coord = runtime.coordinator
    coord.last_update_success = True
    coord.last_success_utc = None
    coord.config_entry = runtime.coordinator.config_entry
    with patch(
        "custom_components.enphase_ev.sensor_base.inventory_type_available",
        return_value=True,
    ):
        sensor = EnphaseExportLimitSensor(coord)
        assert sensor.native_value is None
        assert not sensor.available
        await runtime.async_refresh()
        assert sensor.native_value == "limited"
        assert sensor.available
        assert sensor.extra_state_attributes["confirmed_watts"] == 5000
        assert (
            sensor.extra_state_attributes["gateway_identity"]
            == runtime.snapshot.gateway_identity
        )
        assert runtime.snapshot.gateway not in sensor.extra_state_attributes.values()


async def test_options_readonly_labels_and_default_save(runtime, hass):
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = hass
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        enable_dynamic_limiting=True
    )
    result = await flow.async_step_export_limit()
    assert result["step_id"] == "export_limit_readonly"
    assert result["description_placeholders"]["current"] == "Unsupported"
    assert (await flow.async_step_export_limit_readonly({}))["type"] == "create_entry"
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        enable=False
    )
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_disable()
    assert result["description_placeholders"] == {
        "current": "Disabled",
        "requested": "Disabled",
        "current_slew": "6000.0",
        "requested_slew": "6000.0",
    }
    flow._export_snapshot = None
    assert await flow._export_current_label() == "Unsupported"
    hass.config_entries.async_update_entry(runtime.coordinator.config_entry, options={})
    assert (await flow.async_step_export_limit())["errors"][
        "base"
    ] == "export_limit_disabled"


async def test_background_verification_survives_dialog_and_stops(runtime):
    # Start the actual entry-owned background task rather than a flow-owned task.
    ExportLimitRuntime._schedule(runtime)
    task = runtime._task
    assert task is not None
    ExportLimitRuntime._schedule(runtime)
    assert runtime._task is task
    await asyncio.sleep(0)
    assert runtime.stop() is task
    await asyncio.gather(task, return_exceptions=True)
    assert runtime._task is None
    runtime.coordinator.client.async_set_export_limit.assert_not_called()


async def test_poll_pending_interval(runtime):
    await runtime.async_apply(0, confirm=True)
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.ExportLimitRuntime._wait_for_poll",
        new_callable=AsyncMock,
    ) as sleep:

        async def stop_after_sleep(_):
            runtime._stopped = True

        sleep.side_effect = stop_after_sleep
        await runtime._poll()
        assert sleep.call_args.args == (30,)


@pytest.mark.parametrize("status", [403, 404, 429, 503])
async def test_direct_read_errors_preserve_http_cause_and_clear_old_state(
    runtime, status
):
    await runtime.async_refresh()
    client = runtime.coordinator.client
    failure = aiohttp.ClientResponseError(
        None, (), status=status, headers={"Retry-After": "600"}
    )
    client.async_get_export_limit_settings.side_effect = failure
    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_refresh()
    assert error.value.__cause__ is failure
    assert retry_after_delay(error.value) == 600
    assert runtime.write_access_available
    assert runtime.snapshot is None
    client.async_get_activation_device_list.assert_not_awaited()


async def _wait_for_portal_summary(runtime):
    if (summary := runtime._portal_summary_task) is not None:
        await summary


async def test_unreachable_activation_does_not_block_read_prepare_or_write(runtime):
    settings, fields = _zero_slew_form(runtime)
    client = runtime.coordinator.client
    client.async_prepare_activation_auth.side_effect = TimeoutError()
    client.async_get_export_limit_summary.return_value = {
        "pel_type": "Not Configured",
        "export_limit": None,
    }
    assert (await runtime.async_refresh())["gateway_identity_verified"] is True
    await _wait_for_portal_summary(runtime)
    assert runtime.snapshot.state == "disabled"
    assert runtime.diagnostics() == {
        "gateway_identity_verified": True,
        "portal_summary": "not_configured",
    }
    snapshot = await runtime.async_prepare()
    assert runtime.write_access_available
    client.async_set_export_limit.assert_not_awaited()
    response = await runtime.async_apply(1000, confirm=True, expected=snapshot)
    assert response["request_status"] == "pending"
    assert response["confirmed_watts"] is None
    client.async_set_export_limit.assert_awaited_once_with(
        fields, 1000, 6980.0, before_write=ANY
    )
    settings["data"]["gateway_settings"][0]["pel_settings_infos"].update(
        enable=True, export_limit=True, reference_value=3, free_limit_value=1000
    )
    response = await runtime.async_refresh()
    assert response["request_status"] == "confirmed"
    assert response["confirmed_watts"] == 1000
    client.async_set_export_limit.assert_awaited_once()
    client.async_get_export_limit_summary.assert_awaited_once()
    client.async_prepare_activation_auth.assert_not_awaited()
    client.async_get_activation_device_list.assert_not_awaited()


@pytest.mark.parametrize("write", [False, True])
async def test_explicit_form_or_submit_denial_updates_current_session_access(
    runtime, write
):
    client = runtime.coordinator.client
    rejection = aiohttp.ClientResponseError(None, (), status=403)
    successful_write = client.async_set_export_limit.side_effect
    if write:
        client.async_set_export_limit.side_effect = _export_write_failure(rejection)
    else:
        client.async_get_export_limit_form.side_effect = rejection
    entry = runtime.coordinator.config_entry
    with patch.object(type(entry), "async_start_reauth") as reauth:
        with pytest.raises(ServiceValidationError) as error:
            if write:
                await runtime.async_apply(0, confirm=True)
            else:
                await runtime.async_prepare()
        assert error.value.translation_key == "export_limit_unavailable"
        assert error.value.__cause__ is rejection
        reauth.assert_not_called()
    assert runtime.pending is None
    assert runtime.snapshot is not None
    assert not runtime.write_access_available
    assert client.async_set_export_limit.await_count == int(write)

    # A later session can recheck access. A form denial can also be rechecked
    # under unchanged credentials without dispatching a write.
    client.activation_auth_revision += 1
    assert not runtime.write_access_available
    client.credential_revision += 1
    assert runtime.write_access_available
    client.credential_revision -= 1
    assert not runtime.write_access_available
    client.async_get_export_limit_form.side_effect = None
    if write:
        with pytest.raises(ServiceValidationError):
            await runtime.async_prepare()
        with pytest.raises(ServiceValidationError):
            await runtime.async_apply(0, confirm=True)
        client.async_set_export_limit.assert_awaited_once()
        client.credential_revision += 1
        client.async_set_export_limit.side_effect = successful_write
        await runtime.async_apply(0, confirm=True)
    else:
        await runtime.async_prepare()
    assert runtime.write_access_available


@pytest.mark.parametrize("change_at", ["first_form", "each_form", "inventory", "send"])
async def test_export_form_cannot_cross_enlighten_credential_revisions(
    runtime, change_at
):
    client = runtime.coordinator.client
    form = client.async_get_export_limit_form.return_value

    def read_form():
        if change_at == "each_form" or (
            change_at == "first_form" and client.credential_revision == 0
        ):
            client.credential_revision += 1
        return form

    def read_inventory(_type):
        if change_at == "inventory" and client.devices_details.await_count == 2:
            client.credential_revision += 1
        return client.devices_details.return_value

    def send(*_args, before_write):
        if change_at == "send":
            client.credential_revision += 1
        before_write()

    client.async_get_export_limit_form.side_effect = read_form
    client.devices_details.side_effect = read_inventory
    client.async_set_export_limit.side_effect = send
    if change_at == "first_form":
        result = await runtime.async_apply(0, confirm=True)
        assert result["request_status"] == "pending"
        client.async_set_export_limit.assert_awaited_once()
    else:
        with pytest.raises(ServiceValidationError) as caught:
            await runtime.async_apply(0, confirm=True)
        assert caught.value.translation_key == "export_limit_changed"
        assert runtime.pending is None
        if change_at == "each_form":
            client.async_set_export_limit.assert_not_awaited()
    assert client.async_get_export_limit_form.await_count == (
        2 if change_at in {"first_form", "each_form"} else 1
    )


async def test_form_proxy_rejection_leaves_provider_access_unknown(runtime):
    client = runtime.coordinator.client
    rejection = aiohttp.ClientHttpProxyError(None, (), status=403)
    client.async_get_export_limit_form.side_effect = rejection

    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_prepare()

    assert error.value.__cause__ is rejection
    assert runtime.write_access_available
    client.async_set_export_limit.assert_not_awaited()


async def test_export_limit_retains_intent_after_response_parser_error(runtime):
    from aiohttp.http_exceptions import HttpProcessingError

    client = runtime.coordinator.client
    unreadable = aiohttp.ClientResponseError(None, (), status=400)
    unreadable.__cause__ = HttpProcessingError(code=400)
    client.async_set_export_limit.side_effect = _export_write_failure(unreadable)

    result = await runtime.async_apply(0, confirm=True)

    assert result["pending"] is True
    assert result["request_status"] == "unconfirmed"
    with pytest.raises(ServiceValidationError) as blocked:
        await runtime.async_apply(1000, confirm=True)
    assert blocked.value.translation_key == "export_limit_pending"
    client.async_set_export_limit.assert_awaited_once()


async def test_export_limit_cancelling_after_provider_rejection_retires_intent(runtime):
    from custom_components.enphase_ev.api_client.errors import (
        UnclassifiedForbiddenResponse,
    )

    cancelled = asyncio.CancelledError()
    cancelled.__cause__ = UnclassifiedForbiddenResponse(None, (), status=403)
    runtime.coordinator.client.async_set_export_limit.side_effect = (
        _export_write_failure(cancelled)
    )

    with pytest.raises(asyncio.CancelledError):
        await runtime.async_apply(0, confirm=True)

    assert runtime.pending is None
    assert runtime.request_status == "rejected"
    assert runtime.write_access_available


@pytest.mark.parametrize("reload_credentials", ["same", "changed", "removed"])
async def test_export_limit_submit_denial_tracks_credentials_across_reload(
    runtime, reload_credentials
):
    coord = runtime.coordinator
    entry = coord.config_entry
    first_auth = EnphaseEVClient(None, "123", "fixture-token", "fixture-cookie")
    coord.client.credential_digest = first_auth.credential_digest
    rejection = aiohttp.ClientResponseError(None, (), status=403)
    coord.client.async_set_export_limit.side_effect = _export_write_failure(rejection)
    with pytest.raises(ServiceValidationError) as denied:
        await runtime.async_apply(0, confirm=True)
    assert denied.value.__cause__ is rejection
    runtime.stop()

    renewed_auth = EnphaseEVClient(None, "123", "fixture-token", "fixture-cookie")
    if reload_credentials == "changed":
        renewed_auth.update_credentials(cookie="renewed-fixture-cookie")
    if reload_credentials == "removed":
        await async_remove_entry(coord.hass, entry)
    client = copy(coord.client)
    client.credential_digest = renewed_auth.credential_digest
    client.async_get_export_limit_form = AsyncMock(
        return_value=parse_form(form(), "123")
    )
    client.async_set_export_limit = AsyncMock()

    async def accept(*_args, before_write):
        before_write()

    client.async_set_export_limit.side_effect = accept
    replacement_coord = copy(coord)
    replacement_coord.client = client
    replacement = ExportLimitRuntime(replacement_coord)
    replacement_coord.export_limit_runtime = replacement
    entry.runtime_data = EnphaseRuntimeData(coordinator=replacement_coord)

    with patch.object(replacement, "_schedule"):
        await replacement.async_refresh()
        if reload_credentials == "same":
            assert not replacement.write_access_available
            with pytest.raises(ServiceValidationError) as blocked:
                await replacement.async_apply(0, confirm=True)
            assert blocked.value.translation_key == "export_limit_unavailable"
            client.async_get_export_limit_form.assert_not_awaited()
            client.async_set_export_limit.assert_not_awaited()
        else:
            assert replacement.write_access_available
            await replacement.async_apply(0, confirm=True)
            client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("retry_after", [None, "600"])
async def test_form_denial_after_renewal_is_scoped_to_new_credentials(
    runtime, retry_after
):
    client = runtime.coordinator.client
    rejection = aiohttp.ClientResponseError(
        None,
        (),
        status=403,
        headers={"Retry-After": retry_after} if retry_after else None,
    )

    def reject_form():
        if client.async_get_export_limit_form.await_count == 1:
            client.credential_revision += 1
        raise rejection

    client.async_get_export_limit_form.side_effect = reject_form
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_prepare()

    assert caught.value.__cause__ is rejection
    if retry_after:
        client.async_get_export_limit_form.assert_awaited_once()
        assert not runtime.write_access_available
        await runtime.async_refresh(background=True)
        client.async_get_export_limit_settings.assert_awaited_once()
    else:
        assert client.async_get_export_limit_form.await_count == 2
        assert not runtime.write_access_available


@pytest.mark.parametrize("write", [False, True])
async def test_unclassified_forbidden_export_response_allows_future_attempt(
    runtime, write
):
    from custom_components.enphase_ev.api_client.errors import (
        UnclassifiedForbiddenResponse,
    )

    client = runtime.coordinator.client
    error = UnclassifiedForbiddenResponse(None, (), status=403)
    if write:
        client.async_set_export_limit.side_effect = _export_write_failure(error)
    else:
        client.async_get_export_limit_form.side_effect = error

    with pytest.raises(ServiceValidationError) as caught:
        if write:
            await runtime.async_apply(0, confirm=True)
        else:
            await runtime.async_prepare()

    assert caught.value.__cause__ is error
    assert runtime.pending is None
    assert runtime.write_access_available


@pytest.mark.parametrize("classified", [False, True])
async def test_explicit_export_limit_retry_waits_after_rejected_write(
    runtime, classified
):
    from custom_components.enphase_ev.api_client.errors import (
        UnclassifiedForbiddenResponse,
    )

    client = runtime.coordinator.client
    error_type = (
        aiohttp.ClientResponseError if classified else UnclassifiedForbiddenResponse
    )
    error = error_type(None, (), status=403, headers={"Retry-After": "600"})
    client.async_set_export_limit.side_effect = _export_write_failure(error)

    with pytest.raises(ServiceValidationError) as rejected:
        await runtime.async_apply(0, confirm=True)
    assert rejected.value.__cause__ is error
    assert runtime.pending is None

    with pytest.raises(ServiceValidationError) as waiting:
        await runtime.async_apply(0, confirm=True)
    assert waiting.value.translation_key == "export_limit_pending"
    client.async_set_export_limit.assert_awaited_once()


async def test_successful_noop_reopens_export_limit_after_form_denial(runtime):
    client = runtime.coordinator.client
    client.async_get_export_limit_form.side_effect = aiohttp.ClientResponseError(
        None, (), status=403
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_prepare()
    assert not runtime.write_access_available

    client.async_get_export_limit_form.side_effect = None
    result = await runtime.async_apply(5000, confirm=True)

    assert result["confirmed_watts"] == 5000
    assert result["pending"] is False
    assert runtime.write_access_available
    client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_export_limit_restores_rejection_retry_deadline(
    runtime, monkeypatch, cleanup_fails
):
    from custom_components.enphase_ev import export_limit_runtime

    clock = 1000.0
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    coordinator = runtime.coordinator
    client = coordinator.client
    client.async_set_export_limit.side_effect = _export_write_failure(
        aiohttp.ClientResponseError(
            None, (), status=403, headers={"Retry-After": "600"}
        )
    )
    with patch.object(ExportLimitRuntime, "_schedule"):
        previous = ExportLimitRuntime(coordinator)
        baseline_save = previous._store.async_save

        async def save_with_possible_failure(data):
            if cleanup_fails and data.get("pending") is None:
                raise OSError("Temporary storage failure")
            await baseline_save(data)

        monkeypatch.setattr(previous._store, "async_save", save_with_possible_failure)
        with pytest.raises(ServiceValidationError) as rejected:
            await previous.async_apply(0, confirm=True)
        assert rejected.value.translation_key == "export_limit_unavailable"

        previous.stop()
        replacement = ExportLimitRuntime(coordinator)
        await replacement.async_refresh(background=True)
        assert replacement.pending is None
        assert await replacement._store.async_load() == {
            "pending": None,
            "retry_at_utc": 1600.0,
        }
        client.async_get_export_limit_settings.assert_awaited_once()
        with pytest.raises(ServiceValidationError) as waiting:
            await replacement.async_apply(0, confirm=True)
        assert waiting.value.translation_key == "export_limit_pending"
        client.async_set_export_limit.assert_awaited_once()

        clock += 600
        await replacement.async_refresh(background=True)
        assert client.async_get_export_limit_settings.await_count == 2
        replacement.stop()


async def test_export_limit_ignores_nonfinite_rejected_retry_deadline(runtime):
    runtime._store.async_load.return_value = {
        "pending": None,
        "retry_at_utc": float("nan"),
    }
    result = await runtime.async_refresh(background=True)
    assert result["gateway_identity_verified"] is True


@pytest.mark.parametrize("state", ["active", "renewed", "retired"])
async def test_unauthorized_export_write_keeps_retry_after(runtime, state):
    from custom_components.enphase_ev.api_client.errors import (
        ActivationSessionExpired,
        HttpUnauthorized,
    )

    client = runtime.coordinator.client

    def reject(*_args, before_write):
        before_write()
        if state == "renewed":
            client.credential_revision += 1
        elif state == "retired":
            runtime.stop()
        raise ActivationSessionExpired("expired") from HttpUnauthorized(
            retry_after="600"
        )

    client.async_set_export_limit.side_effect = reject
    entry = runtime.coordinator.config_entry
    start = time.monotonic()
    with patch.object(type(entry), "async_start_reauth") as reauth:
        with pytest.raises(ServiceValidationError) as caught:
            await runtime.async_apply(0, confirm=True)
    assert caught.value.translation_key == "export_limit_session_expired"
    assert reauth.call_count == int(state == "active")
    assert runtime._retry_at >= start + 600
    assert runtime.pending is None


async def test_cancelled_read_does_not_start_portal_summary(runtime):
    client = runtime.coordinator.client
    read_started = asyncio.Event()

    async def blocked_settings():
        read_started.set()
        await asyncio.Future()

    client.async_get_export_limit_settings.side_effect = blocked_settings
    client.async_get_export_limit_summary = AsyncMock()
    refresh = asyncio.create_task(runtime.async_refresh(background=True))
    try:
        await asyncio.wait_for(read_started.wait(), timeout=2)
    finally:
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh

    client.async_get_export_limit_summary.assert_not_awaited()


async def test_portal_summary_does_not_delay_export_refresh_or_writes(runtime):
    client = runtime.coordinator.client
    summary_started = asyncio.Event()

    async def blocked_summary():
        summary_started.set()
        await asyncio.Future()

    client.async_get_export_limit_summary.side_effect = blocked_summary
    refresh = asyncio.create_task(runtime.async_refresh())
    try:
        await asyncio.wait_for(summary_started.wait(), timeout=2)
        summary = runtime._portal_summary_task
        assert summary is not None and not summary.done()
        result = await asyncio.wait_for(refresh, timeout=2)
        assert result["gateway_identity_verified"] is True
        selected = await asyncio.wait_for(runtime.async_prepare(), timeout=2)
        await asyncio.wait_for(
            runtime.async_apply(0, confirm=True, expected=selected), timeout=2
        )
        client.async_set_export_limit.assert_awaited_once()
        client.async_get_export_limit_summary.assert_awaited_once()
    finally:
        runtime.stop()
        await runtime.async_wait_for_intent_transactions()
    assert summary.cancelled()

    client.async_get_export_limit_summary.side_effect = None
    await runtime.async_start()
    await _wait_for_portal_summary(runtime)
    assert client.async_get_export_limit_summary.await_count == 2


async def test_retired_runtime_does_not_start_follow_on_reads(runtime):
    client = runtime.coordinator.client
    client.async_get_export_limit_summary = AsyncMock()

    async def retire_while_reading():
        runtime.stop()
        return payload()

    client.async_get_export_limit_settings.side_effect = retire_while_reading
    with pytest.raises(asyncio.CancelledError):
        await runtime.async_refresh()

    client.devices_details.assert_not_awaited()
    client.async_get_export_limit_summary.assert_not_awaited()


async def test_export_limit_preparation_serializes_form_and_readback(runtime):
    client = runtime.coordinator.client
    form_started = asyncio.Event()
    finish_form = asyncio.Event()

    async def paused_form():
        form_started.set()
        await finish_form.wait()
        return parse_form(form(), "123")

    client.async_get_export_limit_form.side_effect = paused_form
    preparation = asyncio.create_task(runtime.async_prepare())
    refresh = None
    try:
        await asyncio.wait_for(form_started.wait(), timeout=2)
        refresh = asyncio.create_task(runtime.async_refresh())
        await asyncio.sleep(0)

        assert not refresh.done()
        client.async_get_export_limit_settings.assert_awaited_once()

        finish_form.set()
        snapshot = await asyncio.wait_for(preparation, timeout=2)
        assert snapshot.gateway == "200"
        refreshed = await asyncio.wait_for(refresh, timeout=2)
        assert refreshed["gateway_identity_verified"] is True
        assert runtime.write_access_available
    finally:
        tasks = [preparation] if refresh is None else [preparation, refresh]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    client.async_set_export_limit.assert_not_awaited()
    runtime._store.async_save.assert_not_awaited()


async def test_pending_settles_only_on_matching_gateway_settings(
    runtime,
):
    client = runtime.coordinator.client
    gateway = client.devices_details.return_value
    response = await runtime.async_apply(0, confirm=True)
    assert response["request_status"] == "pending"
    original_readback = response["last_successful_readback"]
    client.async_get_export_limit_summary = AsyncMock(
        return_value={"pel_type": "Not Configured", "export_limit": None}
    )
    client.async_get_export_limit_settings.return_value = payload(free_limit_value=0)
    client.devices_details.return_value = {
        "envoys": [{"id": 999, "serial_number": "replacement-envoy"}]
    }

    response = await runtime.async_refresh()
    await _wait_for_portal_summary(runtime)
    assert runtime.diagnostics()["portal_summary"] == "not_configured"
    assert response["gateway_identity_verified"] is False
    assert response["last_successful_readback"] == original_readback
    assert response["request_status"] == "pending"
    assert response["requested_watts"] == 0
    runtime._store.async_save.assert_awaited_once()

    client.devices_details.return_value = gateway
    client.async_get_export_limit_settings.return_value = payload(
        free_limit_value=0, slew_rate=1000
    )
    response = await runtime.async_refresh(background=True)
    assert response["gateway_identity_verified"] is True
    assert response["request_status"] == "pending"
    runtime._store.async_save.assert_awaited_once()

    client.async_get_export_limit_settings.return_value = payload(free_limit_value=0)
    response = await runtime.async_refresh(background=True)
    assert response["confirmed_watts"] == 0
    assert response["request_status"] == "confirmed"
    assert response["pending"] is False
    assert runtime.write_access_available
    assert runtime._store.async_save.await_count == 2
    runtime._store.async_save.assert_awaited_with({"pending": None})
    client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize(
    ("summary", "failure", "expected_summary"),
    [
        ({"pel_type": "Not Configured"}, None, "not_configured"),
        ({"pel_type": "unrecognized"}, None, None),
        ([], None, None),
        (None, TimeoutError(), None),
    ],
)
async def test_portal_summary_diagnostics_cannot_create_readback(
    runtime, summary, failure, expected_summary
):
    client = runtime.coordinator.client
    client.async_get_export_limit_summary = AsyncMock(
        return_value=summary, side_effect=failure
    )
    client.devices_details.return_value = {
        "envoys": [{"id": 999, "serial_number": "test-replacement-envoy"}]
    }

    result = await runtime.async_refresh()
    await _wait_for_portal_summary(runtime)

    assert result["gateway_identity_verified"] is False
    assert result["last_successful_readback"] is None
    assert runtime.snapshot is None
    assert runtime.diagnostics()["portal_summary"] == expected_summary


async def test_concurrent_requests_submit_only_once(runtime):
    results = await asyncio.gather(
        runtime.async_apply(0, confirm=True),
        runtime.async_apply(1000, confirm=True),
        return_exceptions=True,
    )
    assert sum(isinstance(result, ServiceValidationError) for result in results) == 1
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once()


async def test_actual_store_reload_does_not_replay(runtime):
    coord = runtime.coordinator
    with patch.object(ExportLimitRuntime, "_schedule"):
        runtime = ExportLimitRuntime(coord)
        await runtime.async_apply(0, confirm=True)
    restored = ExportLimitRuntime(coord)
    with patch.object(restored, "_schedule"):
        await restored.async_refresh()
        assert restored.pending["watts"] == 0
        assert restored.request_status == "unconfirmed"
        coord.client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=0
        )
        await restored.async_refresh()
        assert restored.pending is None
    coord.client.async_set_export_limit.assert_awaited_once()


async def test_confirmation_retries_failed_store_clear_before_reload(runtime):
    from homeassistant.helpers.storage import Store
    from homeassistant.util.file import WriteError

    coord = runtime.coordinator
    runtime = ExportLimitRuntime(coord)
    write_data = Store._async_write_data
    failed_once = False

    async def fail_first_clear(store, data):
        nonlocal failed_once
        if data["data"]["pending"] is None and not failed_once:
            failed_once = True
            raise WriteError("simulated confirmation write failure")
        await write_data(store, data)

    with (
        patch.object(ExportLimitRuntime, "_schedule"),
        patch.object(Store, "_async_write_data", fail_first_clear),
    ):
        await runtime.async_apply(0, confirm=True)
        coord.client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=0
        )
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh()
        assert runtime.pending["watts"] == 0
        assert runtime.attributes()["request_status"] == "pending"
        assert (await runtime._store.async_load())["pending"]["watts"] == 0
        assert (await runtime.async_refresh())["request_status"] == "confirmed"
        assert runtime.pending is None
        coord.client.async_get_export_limit_settings.return_value = payload()
        restored = ExportLimitRuntime(coord)
        await restored.async_refresh()
        assert restored.pending is None
        assert await restored._store.async_load() == {"pending": None}
    coord.client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("fail_cleanup", [False, True])
async def test_unacknowledged_store_write_blocks_dispatch_or_preserves_cleanup(
    runtime, fail_cleanup
):
    from homeassistant.helpers.storage import Store
    from homeassistant.util.file import WriteError

    coord = runtime.coordinator
    runtime = ExportLimitRuntime(coord)
    write_data = Store._async_write_data

    async def fail_disk_write(store, data):
        if (data["data"]["pending"] is None) == fail_cleanup:
            raise WriteError("simulated file write failure")
        await write_data(store, data)

    def deny():
        raise ServiceValidationError("Planner withdrew authority")

    async def write(fields, watts, slew, *, before_write):
        before_write()

    coord.client.async_set_export_limit.side_effect = write
    with patch.object(ExportLimitRuntime, "_schedule"):
        expected = await runtime.async_prepare()
        with patch.object(Store, "_async_write_data", new=fail_disk_write):
            with pytest.raises(
                ServiceValidationError if fail_cleanup else OSError
            ) as error:
                await runtime.async_apply_guarded(
                    0, expected=expected, before_write=deny
                )
        if fail_cleanup:
            assert str(error.value) == "Planner withdrew authority"
            assert runtime._unsent_cleanup_pending
            assert (await runtime._store.async_load())["pending"]["watts"] == 0
        else:
            assert isinstance(error.value, OSError)
            coord.client.async_set_export_limit.assert_not_awaited()
        runtime.stop()
        replacement = ExportLimitRuntime(coord)
        await replacement.async_refresh()
        assert replacement.pending is None
        assert not runtime._unsent_cleanup_pending
        replacement.stop()


@pytest.mark.parametrize("session_expired", [False, True])
@pytest.mark.parametrize("cleanup_timeout", [False, True])
async def test_rejection_survives_failed_store_cleanup_and_runtime_reload(
    runtime, session_expired, cleanup_timeout
):
    from homeassistant.helpers.storage import Store
    from homeassistant.util.file import WriteError

    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    coord = runtime.coordinator
    runtime = ExportLimitRuntime(coord)
    write_data = Store._async_write_data
    cleanup_entered, release_cleanup = asyncio.Event(), asyncio.Event()

    async def fail_cleanup(store, data):
        if data["data"]["pending"] is None:
            if cleanup_timeout:
                cleanup_entered.set()
                await release_cleanup.wait()
                await write_data(store, data)
                return
            raise WriteError("simulated cleanup failure")
        await write_data(store, data)

    async def reject(fields, watts, slew, *, before_write):
        before_write()
        if session_expired:
            raise ActivationSessionExpired("expired")
        raise aiohttp.ClientResponseError(None, (), status=422)

    coord.client.async_set_export_limit.side_effect = reject
    guard = MagicMock()
    with patch.object(ExportLimitRuntime, "_schedule"):
        expected = await runtime.async_prepare()
        with (
            patch.object(Store, "_async_write_data", new=fail_cleanup),
            patch.object(type(coord.config_entry), "async_start_reauth"),
        ):

            async def apply():
                async with asyncio.timeout(None) as timeout:
                    deadline.set_result(timeout)
                    return await runtime.async_apply_guarded(
                        0, expected=expected, before_write=guard
                    )

            deadline = asyncio.get_running_loop().create_future()
            task = asyncio.create_task(apply())
            if cleanup_timeout:
                timeout = await deadline
                await asyncio.wait_for(cleanup_entered.wait(), 1)
                timeout.reschedule(asyncio.get_running_loop().time())
                await asyncio.sleep(0)
                assert task.cancelling()
                assert not task.done()
                release_cleanup.set()
            with pytest.raises(ServiceValidationError) as error:
                await task
        assert error.value.translation_key == (
            "export_limit_session_expired"
            if session_expired
            else "export_limit_unavailable"
        )
        assert runtime.pending["watts"] == 0
        assert runtime._unsent_cleanup_pending
        saved = await runtime._store.async_load()
        assert (
            saved["pending"] is None
            if cleanup_timeout
            else saved["pending"]["watts"] == 0
        )
        runtime.stop()
        replacement = ExportLimitRuntime(coord)
        await replacement.async_refresh()
        assert replacement.pending is None
        assert await replacement._store.async_load() == {"pending": None}
        assert not runtime._unsent_cleanup_pending
        replacement.stop()
    guard.assert_called_once_with()
    coord.client.async_set_export_limit.assert_awaited_once()


async def test_cancelled_store_write_drains_before_replacement_loads(runtime):
    coord = runtime.coordinator
    runtime = ExportLimitRuntime(coord)
    write_entered, release_write = asyncio.Event(), asyncio.Event()
    write_data = runtime._store._async_write_data

    async def wait_before_writing(data):
        if data["data"]["pending"] is not None:
            write_entered.set()
            await release_write.wait()
        await write_data(data)

    with (
        patch.object(ExportLimitRuntime, "_schedule"),
        patch.object(
            runtime._store, "_async_write_data", side_effect=wait_before_writing
        ),
    ):
        expected = await runtime.async_prepare()
        guard = MagicMock()
        command = asyncio.create_task(
            runtime.async_apply_guarded(0, expected=expected, before_write=guard)
        )
        await asyncio.wait_for(write_entered.wait(), 1)
        command.cancel()
        runtime.stop()
        assert runtime.stopped
        replacement = ExportLimitRuntime(coord)
        refresh = asyncio.create_task(replacement.async_refresh())
        await asyncio.sleep(0)
        assert not command.done() and not refresh.done()
        release_write.set()
        with pytest.raises(asyncio.CancelledError):
            await command
        await refresh
        assert replacement.pending is None
        assert (await replacement._store.async_load()) == {"pending": None}
    guard.assert_not_called()
    coord.client.async_set_export_limit.assert_not_awaited()


async def test_export_store_acknowledges_save_during_core_shutdown(runtime):
    from homeassistant.core import CoreState

    coord = runtime.coordinator
    store = ExportLimitRuntime(coord)._store
    with patch.object(coord.hass, "state", CoreState.stopping):
        await store.async_save({"pending": None})
    assert await store.async_load() == {"pending": None}


async def test_options_without_loaded_runtime(hass):
    flow = OptionsFlowHandler(
        MockConfigEntry(
            domain=DOMAIN, data={}, options={OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True}
        )
    )
    flow.hass = hass
    result = await flow.async_step_export_limit()
    assert result["errors"]["base"] == "export_limit_unavailable"


def test_form_empty_values_and_disabled_selected_options():
    fields = parse_form(
        form(
            '<input type="checkbox" name="empty" value="" checked><select name="s"><option value="yes">Yes</option><option selected disabled value="no">No</option></select><select name="implicit"><option value="a">A<option value="b" selected>B</select>'
        ),
        "123",
    )
    assert ("empty", "") in fields
    assert not any(k == "s" for k, _ in fields)
    assert ("implicit", "b") in fields


async def test_storage_failure_prevents_submission_and_can_retry(runtime):
    runtime._store.async_save.side_effect = OSError("disk unavailable")
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    assert runtime._unsent_cleanup_pending
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()
    runtime._store.async_save.side_effect = None
    await runtime.async_apply(0, confirm=True)
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once()


async def test_verification_timeout_without_fresh_readback(runtime):
    await runtime.async_apply(0, confirm=True)
    runtime.pending["started"] -= 601
    runtime.coordinator.client.async_get_export_limit_settings.side_effect = (
        TimeoutError()
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh()
    assert runtime.request_status == "unconfirmed"
    assert runtime.pending is not None


@pytest.mark.parametrize("value", [0, -1, True, "5", float("nan"), float("inf"), 0.001])
def test_invalid_slew_rate(value):
    from custom_components.enphase_ev.export_limit_runtime import validate_slew_rate

    with pytest.raises(ServiceValidationError) as err:
        validate_slew_rate(value)
    assert err.value.translation_key == "export_limit_invalid_slew"


async def test_slew_override_requires_matching_readback(runtime):
    # The watts already match: changing just the slew rate still sends one write.
    result = await runtime.async_apply(5000, confirm=True, slew_rate=12.25)
    assert result["slew_rate"] == 6000
    assert result["requested_slew_rate"] == 12.25
    assert runtime.pending["slew"] == 12.25
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once_with(
        parse_form(form(), "123"), 5000, 12.25, before_write=ANY
    )
    assert runtime.pending is not None
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        slew_rate=12.25
    )
    await runtime.async_refresh()
    assert runtime.pending is None
    assert runtime.attributes()["slew_rate"] == 12.25


async def test_default_settings_and_restore(runtime, hass):
    from custom_components.enphase_ev.const import (
        OPT_EXPORT_LIMIT_DEFAULT_WATTS,
        OPT_EXPORT_LIMIT_SLEW_RATE,
    )

    entry = runtime.coordinator.config_entry
    flow = OptionsFlowHandler(entry)
    flow.hass = hass
    assert (await flow.async_step_export_limit_defaults())[
        "step_id"
    ] == "export_limit_action"
    form_result = await flow.async_step_export_limit_defaults()
    defaults = form_result["data_schema"]({})
    assert defaults == {"limit_watts": 0, "slew_rate": 6000, "restore_slew_rate": False}
    result = await flow.async_step_export_limit_defaults(
        {"limit_watts": 1234, "slew_rate": 40.25}
    )
    assert result["data"][OPT_EXPORT_LIMIT_DEFAULT_WATTS] == 1234
    assert result["data"][OPT_EXPORT_LIMIT_SLEW_RATE] == 40.25
    hass.config_entries.async_update_entry(entry, options=result["data"])
    # Invalid input is rejected without saving or writing.
    for inputs in (
        {"limit_watts": 0.5, "slew_rate": 50},
        {"limit_watts": 0, "slew_rate": 0},
    ):
        assert (await flow.async_step_export_limit_defaults(inputs))["errors"]
    # Restore ignores the edited rate and reads fresh gateway state.
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        slew_rate=7000
    )
    result = await flow.async_step_export_limit_defaults(
        {"limit_watts": 1234, "slew_rate": 0, "restore_slew_rate": True}
    )
    assert OPT_EXPORT_LIMIT_SLEW_RATE not in result["data"]
    assert flow._export_snapshot.slew == 7000
    result = await flow.async_step_export_limit_defaults(
        {"limit_watts": 0, "slew_rate": 7000}
    )
    assert OPT_EXPORT_LIMIT_SLEW_RATE not in result["data"]
    runtime.coordinator.client.async_get_export_limit_settings.side_effect = (
        TimeoutError
    )
    result = await flow.async_step_export_limit_defaults(
        {"limit_watts": 0, "restore_slew_rate": True}
    )
    assert result["errors"]["base"] == "export_limit_unavailable"
    runtime.coordinator.client.async_set_export_limit.assert_not_called()


async def test_defaults_slew_visibility_contract(runtime):
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_defaults()
    schema = result["data_schema"]
    marker = next(key for key in schema.schema if key.schema == "slew_rate")
    assert marker.default() == 6000
    assert schema({}) == {
        "limit_watts": 0,
        "slew_rate": 6000,
        "restore_slew_rate": False,
    }
    assert isinstance(marker, data_entry_flow.Required)
    fields = [{"name": "slew_rate"}]
    data_entry_flow.add_visible_conditions_to_serialized_schema(schema, fields)
    assert fields[0]["visible"] == {"field": "restore_slew_rate", "value": False}
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("manual", [{}, {"slew_rate": 0}, {"slew_rate": 40.25}])
async def test_defaults_restore_omitted_or_stale_manual(runtime, manual):
    entry = runtime.coordinator.config_entry
    hass = runtime.coordinator.hass
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 12.25}
    )
    flow = OptionsFlowHandler(entry)
    flow.hass = hass
    await flow.async_step_export_limit()
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.reset_mock()
    client.async_get_export_limit_settings.return_value = payload(slew_rate=7000)
    result = await flow.async_step_export_limit_defaults(
        {"limit_watts": 1234, "restore_slew_rate": True, **manual}
    )
    assert result["type"] == "create_entry"
    assert result["data"][OPT_EXPORT_LIMIT_DEFAULT_WATTS] == 1234
    assert OPT_EXPORT_LIMIT_SLEW_RATE not in result["data"]
    assert flow._export_snapshot.slew == 7000
    client.async_get_export_limit_settings.assert_awaited_once()
    client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("saved", [None, 40.25])
async def test_defaults_manual_omission_uses_current_default(runtime, saved):
    entry = runtime.coordinator.config_entry
    if saved is not None:
        runtime.coordinator.hass.config_entries.async_update_entry(
            entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: saved}
        )
    flow = OptionsFlowHandler(entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    runtime.coordinator.client.async_get_export_limit_settings.reset_mock()
    result = await flow.async_step_export_limit_defaults(
        {"limit_watts": 1234, "restore_slew_rate": False}
    )
    assert result["type"] == "create_entry"
    assert result["data"].get(OPT_EXPORT_LIMIT_SLEW_RATE) == saved
    runtime.coordinator.client.async_get_export_limit_settings.assert_not_awaited()
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize(
    "value", [None, 0, -1, True, "5", float("nan"), float("inf"), 0.001]
)
async def test_defaults_manual_validation(runtime, value):
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_defaults(
        {"limit_watts": 0, "restore_slew_rate": False, "slew_rate": value}
    )
    assert result["errors"] == {"base": "export_limit_invalid_slew"}
    assert result["data_schema"]({})["restore_slew_rate"] is False
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


async def test_defaults_repeated_manual_restore_edits(runtime):
    entry = runtime.coordinator.config_entry
    hass = runtime.coordinator.hass
    # Reopen the flow after each successful edit, as HA does.
    for inputs, gateway_slew, override in (
        ({"slew_rate": 40.25}, 6000, 40.25),
        ({"restore_slew_rate": True}, 7000, None),
        ({"restore_slew_rate": False}, 7000, None),
        ({"restore_slew_rate": False, "slew_rate": 50}, 7000, 50),
        ({"restore_slew_rate": True, "slew_rate": 50}, 8000, None),
    ):
        runtime.coordinator.client.async_get_export_limit_settings.return_value = (
            payload(slew_rate=gateway_slew)
        )
        flow = OptionsFlowHandler(entry)
        flow.hass = hass
        await flow.async_step_export_limit()
        result = await flow.async_step_export_limit_defaults(
            {"limit_watts": 0, **inputs}
        )
        assert result["data"].get(OPT_EXPORT_LIMIT_SLEW_RATE) == override
        hass.config_entries.async_update_entry(entry, options=result["data"])
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


async def test_defaults_failed_restore_keeps_checkbox_and_override(runtime):
    entry = runtime.coordinator.config_entry
    hass = runtime.coordinator.hass
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 40.25}
    )
    flow = OptionsFlowHandler(entry)
    flow.hass = hass
    await flow.async_step_export_limit()
    runtime.coordinator.client.async_get_export_limit_settings.side_effect = (
        TimeoutError
    )
    result = await flow.async_step_export_limit_defaults(
        {"limit_watts": 0, "restore_slew_rate": True}
    )
    assert result["errors"] == {"base": "export_limit_unavailable"}
    assert result["data_schema"]({})["restore_slew_rate"] is True
    assert entry.options[OPT_EXPORT_LIMIT_SLEW_RATE] == 40.25
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


async def test_export_limit_select(runtime, hass):
    from custom_components.enphase_ev.const import (
        OPT_EXPORT_LIMIT_DEFAULT_WATTS,
        OPT_EXPORT_LIMIT_SLEW_RATE,
    )
    from custom_components.enphase_ev.select import ExportLimitSelect

    coord = runtime.coordinator
    entity = ExportLimitSelect(coord)
    assert entity.entity_category is None
    assert entity.current_option is None and not entity.available
    assert entity.extra_state_attributes == {
        "default_limit_watts": 0,
        "default_slew_rate": None,
        "last_successful_readback": None,
        "slew_rate_source": "gateway",
    }
    with patch(
        "custom_components.enphase_ev.select._type_device_info",
        return_value={"name": "IQ Gateway"},
    ):
        assert entity.device_info == {"name": "IQ Gateway"}
    await runtime.async_refresh()
    assert entity.available and entity.current_option == "enable_limit"
    assert entity.extra_state_attributes == {
        "default_limit_watts": 0,
        "default_slew_rate": 6000,
        "last_successful_readback": runtime.last_readback,
        "slew_rate_source": "gateway",
    }
    runtime.snapshot = replace(runtime.snapshot, enabled=False)
    assert entity.current_option == "disable_limit"
    runtime.snapshot = replace(runtime.snapshot, dynamic=True)
    assert entity.current_option is None and not entity.available
    with pytest.raises(ServiceValidationError):
        await entity.async_select_option("invalid")
    with patch.object(runtime, "async_apply", new_callable=AsyncMock) as apply:
        await entity.async_select_option("enable_limit")
        apply.assert_awaited_with(
            0, confirm=True, slew_rate=None, from_select=True, retry_pending_at=None
        )
        hass.config_entries.async_update_entry(
            coord.config_entry,
            options={
                OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True,
                OPT_EXPORT_LIMIT_DEFAULT_WATTS: 2000,
                OPT_EXPORT_LIMIT_SLEW_RATE: 80,
            },
        )
        await entity.async_select_option("enable_limit")
        apply.assert_awaited_with(
            2000, confirm=True, slew_rate=80, from_select=True, retry_pending_at=None
        )
        assert entity.extra_state_attributes == {
            "default_limit_watts": 2000,
            "default_slew_rate": 80,
            "last_successful_readback": runtime.last_readback,
            "slew_rate_source": "saved_override",
        }
        await entity.async_select_option("disable_limit")
        apply.assert_awaited_with(
            None, confirm=True, slew_rate=None, from_select=True, retry_pending_at=None
        )


@pytest.mark.parametrize(
    "outcome", ["confirmed", "unconfirmed", "preflight_failed", "cancelled", "no_op"]
)
async def test_export_limit_select_publishes_request(
    runtime, hass, select_component, outcome
):
    from custom_components.enphase_ev.select import ExportLimitSelect

    coord = runtime.coordinator
    coord.async_add_listener = MagicMock(return_value=lambda: None)
    client = coord.client
    if outcome == "no_op":
        hass.config_entries.async_update_entry(
            coord.config_entry,
            options={
                **coord.config_entry.options,
                OPT_EXPORT_LIMIT_DEFAULT_WATTS: 5000,
            },
        )
    await runtime.async_refresh()
    sensor = EnphaseExportLimitSensor(coord)
    entity = ExportLimitSelect(coord)
    entity.entity_id = "select.export_limit_under_test"
    select_component._platforms["select"].config_entry = coord.config_entry
    await select_component.async_add_entities([entity])

    form_requested = asyncio.Event()
    release_form = asyncio.Event()
    gateway_requested = asyncio.Event()
    release_gateway = asyncio.Event()

    async def read_gateway(_device_type):
        gateway_requested.set()
        await release_gateway.wait()
        return client.devices_details.return_value

    client.devices_details.side_effect = read_gateway

    async def load_form():
        form_requested.set()
        await release_form.wait()
        if outcome == "preflight_failed":
            raise TimeoutError
        return parse_form(form(), "123")

    client.async_get_export_limit_form.side_effect = load_form

    async def choose(option):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity.entity_id, "option": option},
            blocking=True,
        )

    assert hass.states.get(entity.entity_id).state == "enable_limit"
    option = "enable_limit" if outcome == "no_op" else "disable_limit"
    task = asyncio.create_task(choose(option))
    try:
        await asyncio.wait_for(gateway_requested.wait(), timeout=5)
        # Other coordinator updates can arrive while the gateway read is in flight.
        entity.async_write_ha_state()
        assert hass.states.get(entity.entity_id).state == option
        release_gateway.set()
        await asyncio.wait_for(form_requested.wait(), timeout=5)
        assert hass.states.get(entity.entity_id).state == option
        assert sensor.native_value == "limited"
        with pytest.raises(ServiceValidationError) as err:
            await choose("disable_limit" if outcome == "no_op" else "enable_limit")
        assert err.value.translation_key == "export_limit_pending"
        client.async_set_export_limit.assert_not_awaited()
    except BaseException:
        task.cancel()
        raise
    finally:
        if outcome == "cancelled":
            task.cancel()
        release_gateway.set()
        release_form.set()
        await asyncio.gather(task, return_exceptions=True)

    if outcome in {"preflight_failed", "cancelled", "no_op"}:
        if outcome == "no_op":
            await task
        else:
            exception = (
                asyncio.CancelledError
                if outcome == "cancelled"
                else ServiceValidationError
            )
            with pytest.raises(exception):
                await task
        assert hass.states.get(entity.entity_id).state == "enable_limit"
        assert runtime.requested_limit_enabled is None
        client.async_set_export_limit.assert_not_awaited()
        return

    await task
    client.async_set_export_limit.assert_awaited_once()
    assert hass.states.get(entity.entity_id).state == "disable_limit"
    assert sensor.native_value == "limited"
    if outcome == "unconfirmed":
        runtime.pending["started"] -= 601
        reading = asyncio.Event()
        read = asyncio.Event()

        async def delayed_read():
            reading.set()
            await read.wait()
            return payload()

        client.async_get_export_limit_settings.side_effect = delayed_read
        refresh = asyncio.create_task(runtime.async_refresh())
        try:
            await asyncio.wait_for(reading.wait(), timeout=5)
            assert hass.states.get(entity.entity_id).state == "enable_limit"
            with pytest.raises(ServiceValidationError) as err:
                await choose("disable_limit")
            assert err.value.translation_key == "export_limit_pending"
            client.async_set_export_limit.assert_awaited_once()
        finally:
            read.set()
            await refresh
            client.async_get_export_limit_settings.side_effect = None

    client.async_get_export_limit_settings.return_value = payload(enable=False)
    await runtime.async_refresh()
    assert sensor.native_value == "disabled"
    assert hass.states.get(entity.entity_id).state == "disable_limit"
    assert runtime.pending is None


@pytest.mark.parametrize("from_select", [False, True])
async def test_export_limit_select_hands_off_to_saved_intent(runtime, from_select):
    from custom_components.enphase_ev.select import ExportLimitSelect

    coord = runtime.coordinator
    await runtime.async_refresh()
    entity = ExportLimitSelect(coord)
    sensor = EnphaseExportLimitSensor(coord)
    saving = asyncio.Event()
    saved = asyncio.Event()
    submitting = asyncio.Event()
    submitted = asyncio.Event()

    async def save(_data):
        saving.set()
        await saved.wait()

    async def submit(_fields, _watts, _slew, *, before_write):
        before_write()
        submitting.set()
        await submitted.wait()

    runtime._store.async_save.side_effect = save
    coord.client.async_set_export_limit.side_effect = submit
    task = asyncio.create_task(
        runtime.async_apply(None, confirm=True, from_select=from_select)
    )
    try:
        await asyncio.wait_for(saving.wait(), timeout=5)
        assert entity.current_option == (
            "disable_limit" if from_select else "enable_limit"
        )
        assert sensor.extra_state_attributes["pending"] is False
        assert sensor.extra_state_attributes["request_status"] == "idle"
        coord.client.async_set_export_limit.assert_not_awaited()
        saved.set()
        await asyncio.wait_for(submitting.wait(), timeout=5)
        assert entity.current_option == "disable_limit"
        assert runtime.snapshot.enabled is True
    finally:
        saved.set()
        submitted.set()
        await task
    coord.client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("reject_stage", ["save", "submit"])
async def test_export_limit_select_reverts_before_rejected_intent_cleanup(
    runtime, reject_stage
):
    from custom_components.enphase_ev.select import ExportLimitSelect

    await runtime.async_refresh()
    coord = runtime.coordinator
    entity = ExportLimitSelect(coord)
    sensor = EnphaseExportLimitSensor(coord)
    options = []
    remove_listener = runtime.async_add_listener(
        lambda: options.append(entity.current_option), include_selection=True
    )
    request_statuses = []
    remove_status_listener = runtime.async_add_listener(
        lambda: request_statuses.append(runtime.request_status)
    )
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()

    async def save(data):
        if data["pending"] is None:
            cleanup_started.set()
            await finish_cleanup.wait()
        elif reject_stage == "save":
            raise OSError("Store rejected the intent")

    async def reject(_fields, _watts, _slew, *, before_write):
        before_write()
        assert entity.current_option == "disable_limit"
        raise aiohttp.ClientResponseError(MagicMock(), (), status=422)

    runtime._store.async_save.side_effect = save
    coord.client.async_set_export_limit.side_effect = reject
    task = asyncio.create_task(entity.async_select_option("disable_limit"))
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=5)
        assert sensor.extra_state_attributes["pending"] == (reject_stage == "submit")
        assert sensor.extra_state_attributes["request_status"] == (
            "pending" if reject_stage == "submit" else "idle"
        )
        assert options[-1] == "enable_limit"
        assert request_statuses == (["pending"] if reject_stage == "submit" else [])
        with pytest.raises(ServiceValidationError) as exc:
            await entity.async_select_option("enable_limit")
        assert exc.value.translation_key == "export_limit_pending"
    finally:
        finish_cleanup.set()
        remove_listener()
        with pytest.raises(ServiceValidationError):
            await task
    assert runtime.request_status == "rejected"
    assert runtime.pending is None
    assert request_statuses[-1] == "rejected"
    remove_status_listener()


async def test_export_limit_select_waits_for_unsent_storage_cleanup(runtime):
    from custom_components.enphase_ev.select import ExportLimitSelect

    await runtime.async_refresh()
    entity = ExportLimitSelect(runtime.coordinator)
    runtime._store.async_save.side_effect = OSError("Store is unavailable")
    with pytest.raises(ServiceValidationError) as err:
        await entity.async_select_option("disable_limit")
    assert err.value.translation_key == "export_limit_unavailable"
    assert runtime.pending is None
    assert entity.current_option == "enable_limit"
    assert runtime._unsent_cleanup_pending

    with pytest.raises(ServiceValidationError) as err:
        await entity.async_select_option("disable_limit")
    assert err.value.translation_key == "export_limit_pending"
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()

    runtime._store.async_save.side_effect = None
    await runtime.async_refresh()
    await entity.async_select_option("disable_limit")
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once()


async def test_export_limit_select_reverts_before_unconfirmed_retry_save(runtime):
    from custom_components.enphase_ev.select import ExportLimitSelect

    await runtime.async_refresh()
    coord = runtime.coordinator
    entity = ExportLimitSelect(coord)
    options = []
    remove_listener = runtime.async_add_listener(
        lambda: options.append(entity.current_option), include_selection=True
    )
    saving_retry = asyncio.Event()
    saved_retry = asyncio.Event()

    async def save(data):
        if "retry_at_utc" in data["pending"]:
            saving_retry.set()
            await saved_retry.wait()

    async def fail_after_dispatch(_fields, _watts, _slew, *, before_write):
        before_write()
        assert entity.current_option == "disable_limit"
        raise aiohttp.ClientResponseError(
            MagicMock(), (), status=503, headers={"Retry-After": "180"}
        )

    runtime._store.async_save.side_effect = save
    coord.client.async_set_export_limit.side_effect = fail_after_dispatch
    task = asyncio.create_task(entity.async_select_option("disable_limit"))
    try:
        await asyncio.wait_for(saving_retry.wait(), timeout=5)
        assert runtime.request_status == "unconfirmed"
        assert options[-1] == "enable_limit"
    finally:
        saved_retry.set()
        remove_listener()
        await task
    assert runtime.pending is not None
    coord.client.async_set_export_limit.assert_awaited_once()


async def test_export_limit_select_setup(runtime, hass):
    from custom_components.enphase_ev import select

    coord = runtime.coordinator
    coord.iter_serials = lambda: []
    coord._devices_inventory_ready = True
    coord.async_add_listener = MagicMock(return_value=lambda: None)
    added = []
    with (
        patch.object(select, "_retain_system_profile", return_value=False),
        patch.object(select, "_retain_battery_schedule_editor", return_value=False),
    ):
        await select.async_setup_entry(
            hass, coord.config_entry, lambda entities, **kwargs: added.extend(entities)
        )
    assert any(isinstance(entity, select.ExportLimitSelect) for entity in added)


@pytest.mark.parametrize(
    "watts,final_state", [(0, "zero_export"), (3000, "limited"), (None, "disabled")]
)
async def test_sensor_pending_until_matching_readback(runtime, watts, final_state):
    from datetime import datetime, timezone

    from custom_components.enphase_ev.select import ExportLimitSelect

    coord = runtime.coordinator
    coord.last_update_success = True
    coord.last_success_utc = None
    with patch(
        "custom_components.enphase_ev.sensor_base.inventory_type_available",
        return_value=True,
    ):
        sensor = EnphaseExportLimitSensor(coord)
        await runtime.async_refresh()
        assert not sensor.extra_state_attributes["pending"]
        assert sensor.extra_state_attributes["pending_requested_at"] is None
        await runtime.async_apply(watts, confirm=True, slew_rate=250)
        assert sensor.native_value == "limited"
        assert ExportLimitSelect(coord).current_option == (
            "disable_limit" if watts is None else "enable_limit"
        )
        assert sensor.available
        attrs = sensor.extra_state_attributes
        assert attrs["pending"] is True
        assert attrs["confirmed_watts"] == 5000
        assert attrs["requested_watts"] == watts
        assert attrs["slew_rate"] == 6000
        assert attrs["requested_slew_rate"] == 250
        assert (
            attrs["pending_requested_at"]
            == datetime.fromtimestamp(
                runtime.pending["started"], timezone.utc
            ).isoformat()
        )
        # Expiry and failed readback expose uncertainty without dropping the request.
        runtime.pending["started"] -= 601
        coord.client.async_get_export_limit_settings.side_effect = TimeoutError
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh()
        assert sensor.native_value is None
        assert not sensor.available
        assert sensor.extra_state_attributes["pending"] is True
        coord.client.async_get_export_limit_settings.side_effect = None
        coord.client.async_get_export_limit_settings.return_value = payload(
            enable=watts is not None, free_limit_value=watts or 0, slew_rate=250
        )
        await runtime.async_refresh()
        assert sensor.native_value == final_state
        assert sensor.available
        assert sensor.extra_state_attributes["pending"] is False
        assert sensor.extra_state_attributes["pending_requested_at"] is None
        coord.client.async_set_export_limit.assert_awaited_once()


async def test_readback_window_intervals_and_repairs(runtime, hass):
    from homeassistant.helpers import issue_registry as ir
    from custom_components.enphase_ev.const import (
        OPT_FAST_POLL_INTERVAL,
        OPT_SLOW_POLL_INTERVAL,
    )

    entry = runtime.coordinator.config_entry
    hass.config_entries.async_update_entry(
        entry,
        options={
            OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True,
            OPT_FAST_POLL_INTERVAL: 45,
            OPT_SLOW_POLL_INTERVAL: 120,
        },
    )
    assert runtime._poll_delay() == 120
    await runtime.async_apply(0, confirm=True)
    started = runtime.pending["started"]
    issue_id = f"export_limit_pending_{entry.entry_id}"
    registry = ir.async_get(hass)
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.time.time",
        return_value=started + 550,
    ):
        assert runtime._poll_delay() == 45
        runtime._publish()
        assert registry.async_get_issue(DOMAIN, issue_id) is None
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.time.time",
        return_value=started + 599,
    ):
        assert runtime._poll_delay() == 1
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.time.time",
        return_value=started + 600,
    ):
        await runtime.async_refresh()
        assert runtime._poll_delay() == 120
        assert runtime.request_status == "unconfirmed"
        issue = registry.async_get_issue(DOMAIN, issue_id)
        assert issue.severity == ir.IssueSeverity.WARNING
        assert issue.translation_placeholders == {"pending_timeout_minutes": "10"}
        # Even a failed read keeps the warning and slower cadence.
        runtime.coordinator.client.async_get_export_limit_settings.side_effect = (
            TimeoutError
        )
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh()
        assert registry.async_get_issue(DOMAIN, issue_id) is not None
        runtime.coordinator.client.async_get_export_limit_settings.side_effect = None
        runtime.coordinator.client.async_get_export_limit_settings.return_value = (
            payload(free_limit_value=0)
        )
        await runtime.async_refresh()
        assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert runtime.coordinator.client.async_set_export_limit.await_count == 1
    # Turning the feature off clears its warning without issuing a gateway write.
    runtime.pending = {
        "started": started - 601,
        "watts": 0,
        "slew": 6000,
        "gateway": "200",
    }
    runtime._publish()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    hass.config_entries.async_update_entry(entry, options={})
    runtime.stop()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_poll_wakeup_on_submission(runtime):
    await runtime._wait_for_poll(0.001)
    runtime._task = MagicMock()
    await runtime.async_apply(0, confirm=True)
    assert runtime._wake.is_set()
    await runtime._wait_for_poll(10)
    assert not runtime._wake.is_set()
    runtime._task = None


async def test_disable_can_confirm_after_35_minutes_without_resubmission(runtime):
    """A late gateway readback confirms once; earlier reads never echo intent."""
    client = runtime.coordinator.client
    await runtime.async_apply(None, confirm=True)
    started = runtime.pending["started"]
    assert runtime.attributes()["confirmed_watts"] == 5000
    assert runtime.attributes()["requested_action"] == "disable"
    for elapsed in (300, 600, 1800, 2100):
        with patch(
            "custom_components.enphase_ev.export_limit_runtime.time.time",
            return_value=started + elapsed,
        ):
            attrs = await runtime.async_refresh()
            assert attrs["pending"] is True
            assert attrs["confirmed_watts"] == 5000
            if elapsed >= 600:
                assert attrs["request_status"] == "unconfirmed"
            with pytest.raises(ServiceValidationError):
                await runtime.async_apply(None, confirm=True)
    client.async_get_export_limit_settings.return_value = payload(enable=False)
    with patch(
        "custom_components.enphase_ev.export_limit_runtime.time.time",
        return_value=started + 2110,
    ):
        attrs = await runtime.async_refresh()
    assert attrs["pending"] is False
    assert attrs["request_status"] == "confirmed"
    assert attrs["confirmed_watts"] is None
    assert attrs["last_successful_readback"] == started + 2110
    client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize(
    "name",
    [
        "enable_dynamic_limiting",
        "export_limit",
        "reference_value",
        "free_limit_value",
        "slew_rate",
    ],
)
def test_form_requires_complete_unambiguous_configuration(name):
    html = form()
    field = f"info_pel_settings_info[{name}]"
    with pytest.raises(InvalidExportLimitForm):
        parse_form(html.replace(field, "unrelated"), "123")
    with pytest.raises(InvalidExportLimitForm):
        parse_form(form(f'<input name="{field}" value="other">'), "123")


@pytest.mark.parametrize(
    "extra",
    [
        '<form action="/other"></form>',
        '<textarea name="notes">unfinished',
        '<select name="mode"><option selected>unfinished',
        '<input name="foreign" form="other" value="ignore">',
    ],
)
def test_form_rejects_ambiguous_control_ownership(extra):
    with pytest.raises(InvalidExportLimitForm):
        parse_form(form(extra), "123")


def test_select_default_skips_disabled_options():
    fields = parse_form(
        form(
            '<select name="default"><option disabled value="no">No</option><option value="yes">Yes</option></select>'
        ),
        "123",
    )
    assert ("default", "yes") in fields


@pytest.mark.parametrize(
    "name,value",
    [
        ("enable_dynamic_limiting", "true"),
        ("export_limit", "false"),
        ("reference_value", "1"),
        ("reference_value", "unknown"),
        ("free_limit_value", "4000"),
        ("slew_rate", "7000"),
    ],
)
async def test_changed_live_form_blocks_write(runtime, name, value):
    client = runtime.coordinator.client
    fields = parse_form(form(), "123")
    client.async_get_export_limit_form.return_value = [
        (key, value if key == f"info_pel_settings_info[{name}]" else old)
        for key, old in fields
    ]
    with pytest.raises(ServiceValidationError) as err:
        await runtime.async_apply(0, confirm=True)
    assert err.value.translation_key == "export_limit_mismatch"
    client.async_set_export_limit.assert_not_awaited()
    runtime._store.async_save.assert_not_awaited()


async def test_disabled_live_form_can_enable(runtime):
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.return_value = payload(enable=False)
    client.async_get_export_limit_form.return_value = parse_form(
        form().replace(
            'name="info_pel_settings_info[enable_dynamic_limiting]" value="false"',
            'name="info_pel_settings_info[enable_dynamic_limiting]" value="disable_settings"',
        ),
        "123",
    )
    await runtime.async_apply(0, confirm=True)
    client.async_set_export_limit.assert_awaited_once()


async def test_disable_while_saving_intent_clears_unsent_request(runtime, hass):
    async def disable_before_send():
        hass.config_entries.async_update_entry(
            runtime.coordinator.config_entry, options={}
        )

    runtime._store.async_save.side_effect = disable_before_send

    # Store receives the metadata payload.
    async def save(_):
        await disable_before_send()

    runtime._store.async_save.side_effect = save
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    assert runtime.pending is None
    assert runtime._store.async_save.call_args.args == ({"pending": None},)
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("authorized", [True, False])
async def test_guarded_export_write_rechecks_after_persisting_intent(
    runtime, authorized
):
    client = runtime.coordinator.client
    snapshot = await runtime.async_prepare()
    saving, release = asyncio.Event(), asyncio.Event()
    allowed = True
    guard_calls = 0
    denial = ServiceValidationError("caller withdrew write authority")

    async def save(data):
        if data["pending"] is not None:
            saving.set()
            await release.wait()

    def before_write():
        nonlocal guard_calls
        guard_calls += 1
        assert runtime._lock.locked()
        assert runtime.pending is not None
        if not allowed:
            raise denial

    runtime._store.async_save.side_effect = save
    applying = asyncio.create_task(
        runtime.async_apply_guarded(0, expected=snapshot, before_write=before_write)
    )
    await asyncio.wait_for(saving.wait(), 1)
    assert guard_calls == 0
    client.async_set_export_limit.assert_not_awaited()
    allowed = authorized
    release.set()
    if authorized:
        await applying
        client.async_set_export_limit.assert_awaited_once()
    else:
        with pytest.raises(ServiceValidationError) as err:
            await applying
        assert err.value is denial
        assert runtime.pending is None
        assert runtime.request_status == "rejected"
        runtime._store.async_save.assert_awaited_with({"pending": None})
    assert guard_calls == 1


@pytest.mark.parametrize("failure", ["initial", "cleanup", "cancel", "stopping"])
async def test_guarded_intent_store_checks_real_write_results(runtime, failure):
    from homeassistant.core import CoreState
    from homeassistant.helpers.storage import Store
    from homeassistant.util.file import WriteError

    coord = runtime.coordinator
    fresh_runtime = ExportLimitRuntime(coord)
    runtime._store = fresh_runtime._store
    snapshot = await runtime.async_prepare()
    storage = runtime._store
    saving, release = asyncio.Event(), asyncio.Event()
    original = Store._async_write_data
    writes = 0
    denial = ServiceValidationError("write revoked")

    async def write(store, data):
        nonlocal writes
        if store is not storage:
            return await original(store, data)
        writes += 1
        if failure == "cancel" and writes == 1:
            saving.set()
            await release.wait()
        if (failure == "initial" and writes == 1) or (
            failure == "cleanup" and writes == 2
        ):
            raise WriteError("disk write failed")
        await original(store, data)

    def before_write():
        raise denial

    with patch.object(Store, "_async_write_data", write):
        if failure == "cancel":
            task = asyncio.create_task(
                runtime.async_apply_guarded(
                    0, expected=snapshot, before_write=before_write
                )
            )
            await asyncio.wait_for(saving.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif failure == "stopping":
            with patch.object(coord.hass, "state", CoreState.stopping):
                with pytest.raises(ServiceValidationError) as error:
                    await runtime.async_apply_guarded(
                        0, expected=snapshot, before_write=before_write
                    )
                assert error.value is denial
                assert writes == 2
        elif failure == "cleanup":
            with pytest.raises(ServiceValidationError) as error:
                await runtime.async_apply_guarded(
                    0, expected=snapshot, before_write=before_write
                )
            assert error.value is denial
        else:
            with pytest.raises(OSError, match="Could not persist"):
                await runtime.async_apply_guarded(
                    0, expected=snapshot, before_write=before_write
                )
        assert coord.client.async_set_export_limit.await_count == int(
            failure in {"cleanup", "stopping"}
        )
        if failure == "cleanup":
            assert runtime.pending is not None
            assert (await storage.async_load())["pending"]["watts"] == 0
            await runtime.async_refresh()
        assert runtime.pending is None
        if failure != "initial":
            assert await fresh_runtime._store.async_load() == {"pending": None}


async def test_guarded_intent_rejects_store_that_cannot_write(runtime):
    coord = runtime.coordinator
    runtime._store = ExportLimitRuntime(coord)._store
    snapshot = await runtime.async_prepare()
    guard = MagicMock()
    with patch.object(runtime._store, "_read_only", True):
        with pytest.raises(OSError, match="write was not acknowledged"):
            await runtime.async_apply_guarded(0, expected=snapshot, before_write=guard)
    guard.assert_not_called()
    coord.client.async_set_export_limit.assert_not_awaited()
    assert runtime._unsent_cleanup_pending


async def test_cancel_before_send_clears_durable_intent(runtime):
    runtime._store.async_save.side_effect = [asyncio.CancelledError(), None]
    with pytest.raises(asyncio.CancelledError):
        await runtime.async_apply(0, confirm=True)
    assert runtime.pending is None
    assert runtime._store.async_save.call_args.args == ({"pending": None},)
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


async def test_cancel_during_send_retains_uncertain_intent(runtime):
    runtime.coordinator.client.async_set_export_limit.side_effect = (
        _export_write_failure(asyncio.CancelledError())
    )
    with pytest.raises(asyncio.CancelledError):
        await runtime.async_apply(0, confirm=True)
    assert runtime.pending is not None
    assert runtime.request_status == "unconfirmed"
    assert runtime._store.async_save.call_args.args[0]["pending"] is not None


async def test_retiring_after_export_limit_send_skips_immediate_readback(runtime):
    client = runtime.coordinator.client

    async def retire_after_write(_fields, _watts, _slew, *, before_write):
        before_write()
        runtime.stop()

    client.async_set_export_limit.side_effect = retire_after_write

    result = await runtime.async_apply(0, confirm=True)

    assert result["confirmed_watts"] == 5000
    assert result["requested_watts"] == 0
    assert result["request_status"] == "pending"
    client.async_set_export_limit.assert_awaited_once()
    client.async_get_export_limit_settings.assert_awaited_once_with()
    assert client.devices_details.await_args_list == [call("envoy")] * 2
    runtime._store.async_save.assert_awaited_once_with({"pending": runtime.pending})


@pytest.mark.parametrize("retire", [False, True])
async def test_export_limit_readback_cancellation_retains_submitted_intent(
    runtime, retire
):
    from custom_components.enphase_ev.select import ExportLimitSelect

    client = runtime.coordinator.client
    entity = ExportLimitSelect(runtime.coordinator)
    readback_started = asyncio.Event()

    async def read_settings():
        if not client.async_set_export_limit.await_count:
            return payload()
        readback_started.set()
        await asyncio.Future()

    client.async_get_export_limit_settings.side_effect = read_settings
    applying = asyncio.create_task(runtime.async_apply(None, confirm=True))
    try:
        await asyncio.wait_for(readback_started.wait(), timeout=2)
        assert entity.current_option == "disable_limit"
        if retire:
            runtime.stop()
    finally:
        applying.cancel()
        if retire:
            result = await applying
            assert result["requested_watts"] is None
            assert result["request_status"] == "pending"
        else:
            with pytest.raises(asyncio.CancelledError):
                await applying

    assert runtime.pending["watts"] is None
    assert runtime.request_status == "pending"
    assert entity.current_option == "enable_limit"
    client.async_set_export_limit.assert_awaited_once()
    assert client.devices_details.await_args_list == [call("envoy")] * 2
    runtime._store.async_save.assert_awaited_once_with({"pending": runtime.pending})


async def test_unload_preserves_ignored_pending_repair_and_resume_checks(runtime, hass):
    from homeassistant.helpers import issue_registry as ir

    await runtime.async_apply(0, confirm=True)
    runtime.pending["started"] -= 601
    runtime._publish()
    issue_id = f"export_limit_pending_{runtime.coordinator.config_entry.entry_id}"
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    ir.async_ignore_issue(hass, DOMAIN, issue_id, True)
    ignored = registry.async_get_issue(DOMAIN, issue_id).dismissed_version
    runtime.stop()
    assert registry.async_get_issue(DOMAIN, issue_id).dismissed_version == ignored
    assert runtime.pending is not None
    await runtime.async_start()
    assert registry.async_get_issue(DOMAIN, issue_id).dismissed_version == ignored
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        free_limit_value=0
    )
    await runtime.async_refresh()
    assert registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize("protect", [False, True])
@pytest.mark.parametrize("override_middlewares", [False, True])
async def test_http_disconnect_cannot_replay_protected_put(
    protect, override_middlewares, loopback_sockets
):
    """The server sees the body before dropping its response: outcome is uncertain."""
    from aiohttp import web

    received = []
    middleware_calls = []

    async def endpoint(request):
        received.append(await request.text())
        request.transport.close()
        return web.Response()

    async def observer(request, handler):
        middleware_calls.append(request.method)
        return await handler(request)

    app = web.Application()
    app.router.add_put("/pel", endpoint)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with aiohttp.ClientSession(middlewares=(observer,)) as session:
            client = EnphaseEVClient(session, "123", "token", "cookie")
            kwargs = {"middlewares": (observer,)} if override_middlewares else {}
            with pytest.raises(aiohttp.ClientConnectionError):
                await client._text_response(
                    "PUT",
                    f"http://127.0.0.1:{port}/pel",
                    data="limit=0",
                    allow_replay=not protect,
                    allow_redirects=False,
                    **kwargs,
                )
        assert received == ["limit=0"] * (1 if protect else 2)
        assert middleware_calls  # Preserve session and per-request middleware.
    finally:
        await runner.cleanup()


async def test_protected_transport_success_and_auth_failure(loopback_sockets):
    from aiohttp import web
    from custom_components.enphase_ev.cloud_retry import retry_after_delay

    calls = []

    async def endpoint(request):
        calls.append(request.method)
        if len(calls) > 1:
            return web.Response(status=401, headers={"Retry-After": "600"})
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_put("/pel", endpoint)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with aiohttp.ClientSession() as session:
            client = EnphaseEVClient(session, "123", "token", "cookie")
            client._reauth_cb = AsyncMock(return_value=True)
            url = f"http://127.0.0.1:{port}/pel"
            result = await client._text_response("PUT", url, allow_replay=False)
            assert result.status == 200
            with pytest.raises(Unauthorized) as error:
                await client._text_response(
                    "PUT", url, allow_replay=False, check_forbidden_login=True
                )
            assert retry_after_delay(error.value) == 600
            client._reauth_cb.assert_not_awaited()
            assert calls == ["PUT", "PUT"]
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    "operation", ["async_get_export_limit_settings", "async_get_export_limit_form"]
)
async def test_export_session_expired_starts_reauth_and_preserves_error(
    runtime, operation
):
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    getattr(runtime.coordinator.client, operation).side_effect = (
        ActivationSessionExpired("expired")
    )
    entry = runtime.coordinator.config_entry
    with patch.object(type(entry), "async_start_reauth") as reauth:
        with pytest.raises(ServiceValidationError) as raised:
            await runtime.async_prepare()
        assert raised.value.translation_key == "export_limit_session_expired"
        reauth.assert_called_once_with(runtime.coordinator.hass)


async def test_export_limit_expired_postwrite_readback_starts_reauth(runtime):
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    client = runtime.coordinator.client
    client.async_get_export_limit_settings.side_effect = [
        payload(),
        ActivationSessionExpired("expired"),
    ]
    entry = runtime.coordinator.config_entry
    with patch.object(type(entry), "async_start_reauth") as reauth:
        response = await runtime.async_apply(0, confirm=True)

    assert response["request_status"] == "unconfirmed"
    assert runtime.pending["watts"] == 0
    reauth.assert_called_once_with(runtime.coordinator.hass)
    client.async_set_export_limit.assert_awaited_once()


async def test_export_options_reports_expired_session(runtime):
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = runtime.coordinator.hass
    with patch.object(
        runtime,
        "async_prepare",
        side_effect=ServiceValidationError(
            translation_domain=DOMAIN, translation_key="export_limit_session_expired"
        ),
    ):
        result = await flow.async_step_export_limit()
    assert result["errors"] == {"base": "export_limit_session_expired"}


@pytest.mark.parametrize("step", ["confirm", "defaults"])
async def test_export_options_session_expiry_has_localized_recovery(runtime, step):
    from homeassistant.helpers.translation import async_get_translations
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_set({"limit_watts": 0})
    assert result["step_id"] == "export_limit_confirm"
    assert result["description_placeholders"]["requested"] == "0 W"
    runtime.coordinator.client.async_get_export_limit_form.side_effect = (
        ActivationSessionExpired("expired")
    )
    entry = runtime.coordinator.config_entry
    with patch.object(type(entry), "async_start_reauth") as reauth:
        result = (
            await flow.async_step_export_limit_confirm({"confirm": True})
            if step == "confirm"
            else await flow.async_step_export_limit_defaults(
                {"limit_watts": 0, "restore_slew_rate": True}
            )
        )
    assert result["errors"] == {"base": "export_limit_session_expired"}
    reauth.assert_called_once_with(runtime.coordinator.hass)
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()
    translations = await async_get_translations(
        runtime.coordinator.hass, "en", "options", {DOMAIN}
    )
    message = translations[
        f"component.{DOMAIN}.options.error.{result['errors']['base']}"
    ]
    assert "Start reauthentication" in message


@pytest.mark.parametrize(
    "operation",
    [
        "async_get_export_limit_settings",
        "async_get_export_limit_form",
        "async_set_export_limit",
    ],
)
@pytest.mark.parametrize("failure_kind", ["session", "login_wall"])
async def test_export_apply_session_failure_requests_reauth_without_replay(
    runtime, operation, failure_kind
):
    from custom_components.enphase_ev.api_client.errors import (
        ActivationSessionExpired,
        EnphaseLoginWallUnauthorized,
    )

    failure = (
        ActivationSessionExpired("expired")
        if failure_kind == "session"
        else EnphaseLoginWallUnauthorized(
            endpoint="/site_pel_settings/123", request_label="request"
        )
    )
    getattr(runtime.coordinator.client, operation).side_effect = (
        _export_write_failure(failure)
        if operation == "async_set_export_limit"
        else failure
    )
    entry = runtime.coordinator.config_entry
    with patch.object(type(entry), "async_start_reauth") as reauth:
        with pytest.raises(ServiceValidationError) as raised:
            await runtime.async_apply(0, confirm=True)
        assert raised.value.translation_key == "export_limit_session_expired"
        reauth.assert_called_once_with(runtime.coordinator.hass)
    assert runtime.coordinator.client.async_set_export_limit.await_count == int(
        operation == "async_set_export_limit"
    )
    assert runtime.pending is None
    restored = ExportLimitRuntime(runtime.coordinator)
    await restored._load()
    assert restored.snapshot is None
    assert await runtime._display_store.async_load() is None


async def test_historical_gateway_settings_resolve_current_dashboard_identity(runtime):
    import copy

    current = payload(
        enable=False, export_limit=False, reference_value=1, slew_rate=6980
    )
    record = current["data"]["gateway_settings"][0]
    record["device_id"] = "300"
    historical = copy.deepcopy(record)
    historical["device_id"] = "200"
    historical["pel_settings_infos"]["slew_rate"] = 0
    current["data"]["gateway_settings"] = [record, historical, {"device_id": "100"}]
    runtime.coordinator.client.async_get_export_limit_settings.return_value = current
    runtime.coordinator.client.devices_details = AsyncMock(
        return_value={
            "envoys": [
                {"id": 300, "serial_number": "current-gateway", "status": "normal"}
            ]
        }
    )
    await runtime.async_refresh()
    assert runtime.snapshot.gateway == "300"
    assert runtime.snapshot.supported
    assert runtime.snapshot.state == "disabled"
    runtime.coordinator.client.devices_details.assert_awaited_once_with("envoy")
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()
    runtime.coordinator.client.async_get_export_limit_form.side_effect = (
        InvalidExportLimitForm("form unavailable")
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize(
    "envoys",
    [
        None,
        [],
        [{"id": 3, "serial_number": "a"}, {"id": 4, "serial_number": "b"}],
        [None],
        [{"id": 3, "serial_number": "a", "status": "retired"}],
        [{"id": 3}],
        [{"id": 3, "serial_number": " "}],
        [{"id": True, "serial_number": "a"}],
        [{"id": "invalid", "serial_number": "a"}],
        [{"id": 0, "serial_number": "a"}],
        [{"id": 999, "serial_number": "a"}],
    ],
)
async def test_historical_gateway_settings_never_guess_identity(runtime, envoys):
    settings = payload()
    settings["data"]["gateway_settings"].append({"device_id": "retired"})
    runtime.coordinator.client.async_get_export_limit_settings.return_value = settings
    runtime.coordinator.client.devices_details = AsyncMock(
        return_value={"envoys": envoys}
    )
    await runtime.async_refresh()
    assert runtime.snapshot is None
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("form_mode", ["false", "disable_settings"])
async def test_disabled_default_configuration_can_be_enabled_after_matching_form(
    runtime,
    form_mode,
):
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        enable=False, export_limit=False, reference_value=1
    )
    fields = parse_form(form(), "123")
    replacements = {
        "enable_dynamic_limiting": form_mode,
        "export_limit": "false",
        "reference_value": "1",
    }
    fields = [
        (
            key,
            replacements.get(
                key.removeprefix("info_pel_settings_info[").removesuffix("]"), value
            ),
        )
        for key, value in fields
    ]
    runtime.coordinator.client.async_get_export_limit_form.return_value = fields
    await runtime.async_apply(1000, confirm=True)
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once_with(
        fields, 1000, 6000.0, before_write=ANY
    )


def test_gateway_identity_selection_rejects_duplicate_or_foreign_records():
    settings = payload()
    record = settings["data"]["gateway_settings"][0]
    settings["data"]["gateway_settings"].append(dict(record))
    assert parse_settings(settings, "123", gateway_id="200") is None
    assert parse_settings(payload(), "other-site", gateway_id="200") is None


async def test_historical_gateway_lookup_failure_invalidates_prior_snapshot(runtime):
    await runtime.async_refresh()
    assert runtime.snapshot is not None
    settings = payload()
    settings["data"]["gateway_settings"].append({"device_id": "retired"})
    runtime.coordinator.client.async_get_export_limit_settings.return_value = settings
    runtime.coordinator.client.devices_details = AsyncMock(side_effect=TimeoutError())
    listener = MagicMock()
    runtime.async_add_listener(listener)
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    assert runtime.snapshot is None
    listener.assert_called_once()
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


async def test_historical_gateway_lookup_missing_payload_blocks_identity(runtime):
    settings = payload()
    settings["data"]["gateway_settings"].append({"device_id": "retired"})
    runtime.coordinator.client.async_get_export_limit_settings.return_value = settings
    runtime.coordinator.client.devices_details = AsyncMock(return_value=None)
    await runtime.async_refresh()
    assert runtime.snapshot is None


async def test_zero_default_form_without_gateway_identity_blocks_write(runtime):
    runtime.coordinator.client.devices_details = AsyncMock(return_value=None)
    runtime.coordinator.client.async_get_export_limit_settings.return_value = payload(
        enable=False,
        export_limit=False,
        reference_value=1,
        slew_rate=6980,
        free_limit_value=0,
    )
    replacements = {
        "enable_dynamic_limiting": "false",
        "export_limit": "false",
        "reference_value": "1",
        "slew_rate": "0.0",
        "free_limit_value": "0",
    }
    fields = [
        (
            key,
            replacements.get(
                key.removeprefix("info_pel_settings_info[").removesuffix("]"), value
            ),
        )
        for key, value in parse_form(form(), "123")
    ]
    runtime.coordinator.client.async_get_export_limit_form.return_value = fields
    with pytest.raises(ServiceValidationError) as raised:
        await runtime.async_apply(1000, confirm=True)
    assert raised.value.translation_key == "export_limit_unavailable"
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("operation", ["async_prepare", "async_apply"])
@pytest.mark.parametrize(
    "failure_stage", ["async_get_export_limit_settings", "async_get_export_limit_form"]
)
async def test_session_rejection_clears_previously_valid_export_snapshot(
    runtime, operation, failure_stage
):
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    await runtime.async_refresh()
    assert runtime.snapshot is not None
    getattr(runtime.coordinator.client, failure_stage).side_effect = (
        ActivationSessionExpired("expired")
    )
    entry = runtime.coordinator.config_entry
    with patch.object(type(entry), "async_start_reauth"):
        with pytest.raises(ServiceValidationError):
            if operation == "async_apply":
                await runtime.async_apply(0, confirm=True)
            else:
                await runtime.async_prepare()
    assert runtime.snapshot is None
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("operation", ["write", "form", "settings"])
async def test_pel_http_unauthorized_is_session_expired(operation):
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    client = EnphaseEVClient(SimpleNamespace(), "123", "token", "cookie")
    rejection = Unauthorized()
    client._text_response = AsyncMock(side_effect=rejection)
    client._json = AsyncMock(side_effect=rejection)
    with pytest.raises(ActivationSessionExpired) as error:
        if operation == "write":
            await write_settings(client, parse_form(form(), "123"), 0, 6000)
        elif operation == "form":
            await read_form(client)
        else:
            await read_settings(client)
    assert error.value.__cause__ is rejection
    assert client._text_response.await_count == int(operation != "settings")
    assert client._json.await_count == int(operation == "settings")


def _confirmed_export_settings(watts):
    settings = payload(
        enable=watts is not None,
        export_limit=watts is not None,
        free_limit_value=watts or 0,
        reference_value=3 if watts is not None else 1,
        slew_rate=6980,
    )
    settings["data"]["gateway_settings"][0]["device_id"] = "300"
    return settings


def _zero_slew_form(runtime, *, enabled=False):
    """Model the captured zero-default form without real identifiers or tokens."""
    settings = _confirmed_export_settings(0 if enabled else None)
    runtime.coordinator.client.async_get_export_limit_settings.return_value = settings
    runtime.coordinator.client.devices_details = AsyncMock(
        return_value={
            "envoys": [
                {"id": 300, "serial_number": "current-gateway", "status": "normal"}
            ]
        }
    )
    changes = {
        "enable_dynamic_limiting": "false",
        "enable": str(enabled).lower(),
        "export_limit": str(enabled).lower(),
        "reference_value": "3" if enabled else "1",
        "free_limit_value": "0",
        "slew_rate": "0.0",
    }
    fields = [
        (
            key,
            changes.get(
                key.removeprefix("info_pel_settings_info[").removesuffix("]"), value
            ),
        )
        for key, value in parse_form(form(), "123")
    ]
    runtime.coordinator.client.async_get_export_limit_form.return_value = fields
    return settings, fields


async def test_guided_zero_slew_reconciliation_preserves_gateway_rate(runtime):
    settings, fields = _zero_slew_form(runtime)
    expected = await runtime.async_prepare()
    await runtime.async_apply(1000, confirm=True, expected=expected)
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once_with(
        fields, 1000, 6980.0, before_write=ANY
    )
    assert runtime.pending["slew"] == 6980
    assert runtime.request_status == "pending"
    assert runtime.snapshot.state == "disabled"
    settings["data"]["gateway_settings"][0]["pel_settings_infos"].update(
        enable=True, export_limit=True, reference_value=3, free_limit_value=1000
    )
    await runtime.async_refresh()
    assert runtime.pending is None
    assert runtime.request_status == "confirmed"
    assert runtime.coordinator.client.async_set_export_limit.await_count == 1


@pytest.mark.parametrize(
    "case",
    [
        "override",
        "unconfirmed",
        "enabled",
        "dynamic",
        "identity_changed",
        "missing_identity",
        "ambiguous",
        "slew_changed",
    ],
)
async def test_zero_slew_reconciliation_rejects_unsafe_context(runtime, case):
    settings, _ = _zero_slew_form(runtime)
    expected = await runtime.async_prepare()
    kwargs = {"confirm": True, "expected": expected}
    if case == "override":
        kwargs["slew_rate"] = 6000
    elif case == "unconfirmed":
        kwargs["confirm"] = False
    elif case in {"enabled", "dynamic", "slew_changed"}:
        settings["data"]["gateway_settings"][0]["pel_settings_infos"].update(
            {
                "enabled": {"enable": True},
                "dynamic": {"enable_dynamic_limiting": True},
                "slew_changed": {"slew_rate": 7000},
            }[case]
        )
    elif case == "identity_changed":
        settings["data"]["gateway_settings"][0]["device_id"] = "400"
        runtime.coordinator.client.devices_details.return_value["envoys"][0]["id"] = 400
    elif case == "missing_identity":
        runtime.coordinator.client.devices_details.return_value = None
    else:
        runtime.coordinator.client.devices_details.return_value["envoys"].append(
            {"id": 400, "serial_number": "other"}
        )
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(1000, **kwargs)
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()
    assert runtime.pending is None


async def test_guarded_apply_cannot_identify_gateway_after_successful_prepare(runtime):
    _zero_slew_form(runtime)
    client = runtime.coordinator.client
    expected = await runtime.async_prepare()
    client.devices_details.return_value = {"envoys": []}
    guard = MagicMock()

    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply_guarded(0, expected=expected, before_write=guard)

    assert error.value.translation_key == "export_limit_unavailable"
    assert error.value.__cause__ is None
    guard.assert_not_called()
    client.async_set_export_limit.assert_not_awaited()
    assert runtime.pending is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("slew_rate", "1"),
        ("slew_rate", "-1"),
        ("slew_rate", "nan"),
        ("slew_rate", "inf"),
        ("slew_rate", "invalid"),
        ("free_limit_value", "5"),
        ("export_limit", "true"),
        ("reference_value", "3"),
        ("enable_dynamic_limiting", "true"),
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
async def test_zero_slew_reconciliation_rejects_other_form_disagreements(
    runtime, field, value, enabled
):
    _, fields = _zero_slew_form(runtime, enabled=enabled)
    if enabled and field == "export_limit":
        value = "false"
    elif enabled and field == "reference_value":
        value = "1"
    expected = await runtime.async_prepare()
    runtime.coordinator.client.async_get_export_limit_form.return_value = [
        (key, value if key == f"info_pel_settings_info[{field}]" else current)
        for key, current in fields
    ]
    with pytest.raises(ServiceValidationError) as raised:
        await runtime.async_apply(1000, confirm=True, expected=expected)
    assert raised.value.translation_key == "export_limit_mismatch"
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


async def test_guided_confirmation_automatically_preserves_gateway_rate(runtime):
    _zero_slew_form(runtime)
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_set({"limit_watts": 1000})
    assert result["description_placeholders"]["requested_slew"] == "6980.0"
    assert result["data_schema"]({"confirm": True}) == {"confirm": True}
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    assert result["step_id"] == "export_limit_submitted"
    assert runtime.coordinator.client.async_set_export_limit.await_count == 1


async def test_guided_reconciliation_does_not_offer_to_replace_saved_override(runtime):
    from custom_components.enphase_ev.const import OPT_EXPORT_LIMIT_SLEW_RATE

    _zero_slew_form(runtime)
    entry = runtime.coordinator.config_entry
    runtime.coordinator.hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 6000}
    )
    flow = OptionsFlowHandler(entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_set({"limit_watts": 1000})
    assert result["description_placeholders"]["requested_slew"] == "6000"
    assert "restore_slew_rate" not in result["data_schema"]({"confirm": True})


@pytest.mark.parametrize(
    "name,first,last",
    [("export_limit", "false", "true"), ("reference_value", "1", "3")],
)
def test_live_pel_form_last_checked_radio_is_successful(name, first, last):
    field_name = f"info_pel_settings_info[{name}]"
    html = form().replace(
        f'<input name="{field_name}" value="{last}">',
        f'<input type="radio" name="{field_name}" value="{first}" checked>'
        f'<input name="unrelated" value="keep">'
        f'<input type="radio" name="{field_name}" value="{last}" checked>'
        f'<input type="radio" name="{field_name}" value="unchecked">',
    )
    fields = parse_form(html, "123")
    assert [value for key, value in fields if key == field_name] == [last]
    assert ("unrelated", "keep") in fields


@pytest.mark.parametrize(
    "extra",
    [
        '<input type="hidden" name="info_pel_settings_info[export_limit]" value="true">',
        '<input type="checkbox" name="info_pel_settings_info[export_limit]" value="true" checked>',
    ],
)
def test_radio_selection_does_not_hide_duplicate_nonradio_required_fields(extra):
    from custom_components.enphase_ev.api_client.export_limit_surface import (
        InvalidExportLimitForm,
    )

    html = form().replace(
        '<input name="info_pel_settings_info[export_limit]" value="true">',
        extra
        + '<input type="radio" name="info_pel_settings_info[export_limit]" value="true" checked>'
        '<input type="radio" name="info_pel_settings_info[export_limit]" value="false" checked>',
    )
    with pytest.raises(InvalidExportLimitForm):
        parse_form(html, "123")


def test_disabled_checked_radio_unchecks_previous_without_submitting():
    fields = parse_form(
        form(
            '<input type="radio" name="optional" value="first" checked>'
            '<input type="radio" name="optional" value="last" checked disabled>'
        ),
        "123",
    )
    assert all(key != "optional" for key, _ in fields)


@pytest.mark.parametrize("watts", [None, 1000])
async def test_enabled_zero_slew_reconciliation_preserves_gateway_rate(runtime, watts):
    settings, fields = _zero_slew_form(runtime, enabled=True)
    expected = await runtime.async_prepare()
    await runtime.async_apply(watts, confirm=True, expected=expected)
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once_with(
        fields, watts, 6980.0, before_write=ANY
    )
    assert runtime.pending["slew"] == 6980
    assert runtime.request_status == "pending"
    assert runtime.snapshot.enabled is True
    settings["data"]["gateway_settings"][0]["pel_settings_infos"].update(
        enable=watts is not None,
        export_limit=True,
        reference_value=3,
        free_limit_value=watts or 0,
    )
    await runtime.async_refresh()
    assert runtime.pending is None
    assert runtime.request_status == "confirmed"
    assert runtime.coordinator.client.async_set_export_limit.await_count == 1


@pytest.mark.parametrize("watts", [None, 1000])
async def test_guided_enabled_zero_slew_automatically_preserves_rate(runtime, watts):
    _zero_slew_form(runtime, enabled=True)
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = (
        await flow.async_step_export_limit_disable()
        if watts is None
        else await flow.async_step_export_limit_set({"limit_watts": watts})
    )
    assert result["data_schema"]({"confirm": True}) == {"confirm": True}
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    assert result["step_id"] == "export_limit_submitted"
    assert runtime.coordinator.client.async_set_export_limit.await_args.args[1:] == (
        watts,
        6980.0,
    )


async def test_guided_disable_preserves_gateway_slew_despite_saved_override(runtime):
    from custom_components.enphase_ev.const import OPT_EXPORT_LIMIT_SLEW_RATE

    _zero_slew_form(runtime, enabled=True)
    entry = runtime.coordinator.config_entry
    runtime.coordinator.hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 6000}
    )
    flow = OptionsFlowHandler(entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_disable()
    assert result["description_placeholders"]["requested_slew"] == "6980.0"
    assert result["data_schema"]({"confirm": True}) == {"confirm": True}
    await flow.async_step_export_limit_confirm({"confirm": True})
    assert runtime.coordinator.client.async_set_export_limit.await_args.args[1:] == (
        None,
        6980.0,
    )


async def test_saved_pending_intent_published_before_write(runtime):
    """Activity can capture the target before immediate readback clears it."""
    observations = []
    runtime.async_add_listener(lambda: observations.append(dict(runtime.attributes())))

    async def write(*_args, before_write):
        before_write()
        assert runtime._store.async_save.await_count == 1
        assert observations[-1]["request_status"] == "pending"
        assert observations[-1]["requested_watts"] == 0
        runtime.coordinator.client.async_get_export_limit_settings.return_value = (
            payload(free_limit_value=0)
        )

    runtime.coordinator.client.async_set_export_limit.side_effect = write
    await runtime.async_apply(0, confirm=True)
    assert observations[-1]["request_status"] == "confirmed"
    assert observations[-1]["requested_watts"] is None


@pytest.mark.parametrize("watts", [0, 1000, None])
@pytest.mark.parametrize("caller", ["selector", "guided", "runtime"])
async def test_zero_default_enables_and_disables_through_shared_validation(
    runtime, watts, caller
):
    """Both UI paths and service runtime preserve the rate without extra opt-in."""
    from custom_components.enphase_ev.const import OPT_EXPORT_LIMIT_DEFAULT_WATTS
    from custom_components.enphase_ev.select import ExportLimitSelect

    settings, fields = _zero_slew_form(runtime, enabled=watts is None)
    client = runtime.coordinator.client
    # Reconciliation must submit a token acquired after the identity read.
    refreshed_fields = [
        (key, "fresh-token" if key == "authenticity_token" else value)
        for key, value in fields
    ]
    if caller == "guided":
        flow = OptionsFlowHandler(runtime.coordinator.config_entry)
        flow.hass = runtime.coordinator.hass
        await flow.async_step_export_limit()
        result = (
            await flow.async_step_export_limit_disable()
            if watts is None
            else await flow.async_step_export_limit_set({"limit_watts": watts})
        )
        assert result["data_schema"]({"confirm": True}) == {"confirm": True}
    client.async_get_export_limit_form.side_effect = [fields, refreshed_fields]
    if caller == "selector":
        entry = runtime.coordinator.config_entry
        runtime.coordinator.hass.config_entries.async_update_entry(
            entry, options={**entry.options, OPT_EXPORT_LIMIT_DEFAULT_WATTS: watts or 0}
        )
        await ExportLimitSelect(runtime.coordinator).async_select_option(
            "disable_limit" if watts is None else "enable_limit"
        )
    elif caller == "guided":
        result = await flow.async_step_export_limit_confirm({"confirm": True})
        assert result["step_id"] == "export_limit_submitted"
    else:
        await runtime.async_apply(watts, confirm=True)
    client.async_set_export_limit.assert_awaited_once_with(
        refreshed_fields, watts, 6980.0, before_write=ANY
    )
    assert client.devices_details.await_args_list == [call("envoy")] * (
        5 if caller == "guided" else 4
    )
    assert runtime.pending["slew"] == 6980.0
    assert runtime.request_status == "pending"
    settings["data"]["gateway_settings"][0]["pel_settings_infos"].update(
        enable=watts is not None,
        export_limit=True,
        reference_value=3,
        free_limit_value=watts or 0,
    )
    await runtime.async_refresh()
    assert runtime.request_status == "confirmed"
    assert runtime.pending is None


@pytest.mark.parametrize("change", ["gateway", "rate", "watts", "dynamic"])
async def test_automatic_reconciliation_rejects_settings_changed_during_identity_read(
    runtime, change
):
    settings, _ = _zero_slew_form(runtime)
    changed = payload(
        enable=False,
        export_limit=False,
        reference_value=1,
        free_limit_value=0,
        slew_rate=6980,
    )
    changed["data"]["gateway_settings"][0]["device_id"] = "300"
    record = changed["data"]["gateway_settings"][0]
    if change == "gateway":
        record["device_id"] = "400"
        runtime.coordinator.client.devices_details.side_effect = [
            {"envoys": [{"id": 300, "serial_number": "original"}]},
            {"envoys": [{"id": 400, "serial_number": "replacement"}]},
        ]
    else:
        record["pel_settings_infos"].update(
            {
                "rate": {"slew_rate": 7000},
                "watts": {"free_limit_value": 5},
                "dynamic": {"enable_dynamic_limiting": True},
            }[change]
        )
    runtime.coordinator.client.async_get_export_limit_settings.side_effect = [
        settings,
        changed,
    ]
    with pytest.raises(ServiceValidationError) as raised:
        await runtime.async_apply(0, confirm=True)
    assert raised.value.translation_key == "export_limit_changed"
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()
    runtime._store.async_save.assert_not_awaited()


async def test_automatic_reconciliation_rechecks_fresh_form(runtime):
    _, fields = _zero_slew_form(runtime)
    changed_fields = [
        (key, "7000" if key == "info_pel_settings_info[slew_rate]" else value)
        for key, value in fields
    ]
    runtime.coordinator.client.async_get_export_limit_form.side_effect = [
        fields,
        changed_fields,
    ]
    with pytest.raises(ServiceValidationError) as raised:
        await runtime.async_apply(0, confirm=True)
    assert raised.value.translation_key == "export_limit_mismatch"
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()
    runtime._store.async_save.assert_not_awaited()


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("rate", [0, -1])
async def test_automatic_reconciliation_rejects_nonpositive_gateway_rate(
    runtime, enabled, rate
):
    settings, _ = _zero_slew_form(runtime, enabled=enabled)
    settings["data"]["gateway_settings"][0]["pel_settings_infos"]["slew_rate"] = rate
    with pytest.raises(ServiceValidationError) as raised:
        await runtime.async_apply(1000, confirm=True)
    assert raised.value.translation_key == "export_limit_unavailable"
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("initial_override,new_override", [(None, 7000), (12.25, None)])
async def test_confirmation_submits_the_slew_rate_shown_before_defaults_change(
    runtime, initial_override, new_override
):
    """A later defaults edit must not change a rate the user has already reviewed."""
    from custom_components.enphase_ev.const import OPT_EXPORT_LIMIT_SLEW_RATE

    entry = runtime.coordinator.config_entry
    options = dict(entry.options)
    if initial_override is not None:
        options[OPT_EXPORT_LIMIT_SLEW_RATE] = initial_override
    runtime.coordinator.hass.config_entries.async_update_entry(entry, options=options)
    expected_rate = 6000.0 if initial_override is None else initial_override
    flow = OptionsFlowHandler(entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_set({"limit_watts": 0})
    assert result["description_placeholders"]["requested_slew"] == str(expected_rate)
    if new_override is None:
        options.pop(OPT_EXPORT_LIMIT_SLEW_RATE)
    else:
        options[OPT_EXPORT_LIMIT_SLEW_RATE] = new_override
    runtime.coordinator.hass.config_entries.async_update_entry(entry, options=options)
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    assert result["step_id"] == "export_limit_submitted"
    assert runtime.coordinator.client.async_set_export_limit.await_args.args[1:] == (
        0,
        expected_rate,
    )


async def test_reconfirmation_refreshes_the_displayed_gateway_slew(runtime):
    flow = OptionsFlowHandler(runtime.coordinator.config_entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_set({"limit_watts": 0})
    assert result["description_placeholders"]["requested_slew"] == "6000.0"
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.return_value = payload(slew_rate=7000)
    client.async_get_export_limit_form.return_value = parse_form(
        form().replace('value="6000"', 'value="7000"'), "123"
    )
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    assert result["errors"]["base"] == "export_limit_changed"
    assert result["description_placeholders"]["requested_slew"] == "7000.0"
    client.async_set_export_limit.assert_not_awaited()
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    assert result["step_id"] == "export_limit_submitted"
    assert client.async_set_export_limit.await_args.args[1:] == (0, 7000.0)


async def test_switching_confirmation_action_discards_previous_rate_override(runtime):
    from custom_components.enphase_ev.const import OPT_EXPORT_LIMIT_SLEW_RATE

    entry = runtime.coordinator.config_entry
    runtime.coordinator.hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 12.25}
    )
    flow = OptionsFlowHandler(entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_set({"limit_watts": 0})
    assert result["description_placeholders"]["requested_slew"] == "12.25"
    result = await flow.async_step_export_limit_disable()
    assert result["description_placeholders"]["requested_slew"] == "6000.0"
    await flow.async_step_export_limit_confirm({"confirm": True})
    assert runtime.coordinator.client.async_set_export_limit.await_args.args[1:] == (
        None,
        6000.0,
    )


@pytest.mark.parametrize("watts", [0, 1000, None])
async def test_service_zero_slew_reconciliation_serializes_one_safe_write(
    runtime, watts
):
    """Exercise real HA service routing and the API serializer, mocking only I/O."""
    from urllib.parse import parse_qs

    from homeassistant.config_entries import ConfigEntryState

    from custom_components.enphase_ev.services import async_setup_services

    _, fields = _zero_slew_form(runtime, enabled=watts is None)
    client = runtime.coordinator.client
    client.async_get_export_limit_form.side_effect = [
        fields,
        [
            (key, "fresh-token" if key == "authenticity_token" else value)
            for key, value in fields
        ],
    ]
    guarded_session = SimpleNamespace(trace_configs=[export_limit_write_trace()])
    api = EnphaseEVClient(
        SimpleNamespace(),
        "123",
        "token",
        "cookie",
        cookie_header_session=guarded_session,
    )

    async def respond(*_args, trace_request_ctx, **_kwargs):
        trace_request_ctx()
        return SimpleNamespace(status=200, location=None, text="")

    api._text_response = AsyncMock(side_effect=respond)
    client.async_set_export_limit = api.async_set_export_limit
    entry = runtime.coordinator.config_entry
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    hass = runtime.coordinator.hass
    async_setup_services(hass)
    response = await hass.services.async_call(
        DOMAIN,
        "disable_export_limit" if watts is None else "set_export_limit",
        {
            "config_entry_id": entry.entry_id,
            **({"limit_watts": watts} if watts is not None else {}),
        },
        blocking=True,
        return_response=True,
    )
    assert response["request_status"] == "pending"
    api._text_response.assert_awaited_once()
    call = api._text_response.await_args
    assert call.args == (
        "PUT",
        "https://enlighten.enphaseenergy.com/site_pel_settings/123",
    )
    body = parse_qs(call.kwargs["data"])
    assert body["authenticity_token"] == ["fresh-token"]
    assert body["info_pel_settings_info[slew_rate]"] == ["6980.0"]
    assert body["info_pel_settings_info[enable_dynamic_limiting]"] == [
        "disable_settings" if watts is None else "false"
    ]
    if watts is not None:
        assert body["info_pel_settings_info[free_limit_value]"] == [str(watts)]
        assert body["info_pel_settings_info[export_limit]"] == ["true"]
        assert body["info_pel_settings_info[reference_value]"] == ["3"]
    assert call.kwargs["allow_replay"] is False
    assert call.kwargs["allow_reauth"] is False


async def test_zero_default_confirmation_preserves_shown_rate_after_defaults_edit(
    runtime,
):
    from custom_components.enphase_ev.const import OPT_EXPORT_LIMIT_SLEW_RATE

    _zero_slew_form(runtime)
    entry = runtime.coordinator.config_entry
    flow = OptionsFlowHandler(entry)
    flow.hass = runtime.coordinator.hass
    await flow.async_step_export_limit()
    result = await flow.async_step_export_limit_set({"limit_watts": 0})
    assert result["description_placeholders"]["requested_slew"] == "6980.0"
    runtime.coordinator.hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 6000}
    )
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    assert result["step_id"] == "export_limit_submitted"
    assert runtime.coordinator.client.async_set_export_limit.await_args.args[1:] == (
        0,
        6980.0,
    )


@pytest.mark.parametrize("stage", ["settings", "identity", "form"])
@pytest.mark.parametrize("failure", ["timeout", "session_expired", "cancelled"])
async def test_reconciliation_preflight_failure_never_sends_or_persists_intent(
    runtime, stage, failure
):
    """Failures in the extra read/form cycle must remain entirely read-only."""
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    settings, fields = _zero_slew_form(runtime)
    client = runtime.coordinator.client
    error = {
        "timeout": TimeoutError(),
        "session_expired": ActivationSessionExpired("expired"),
        "cancelled": asyncio.CancelledError(),
    }[failure]
    if stage == "settings":
        client.async_get_export_limit_settings.side_effect = [settings, error]
    elif stage == "identity":
        client.devices_details.side_effect = error
    else:
        client.async_get_export_limit_form.side_effect = [fields, error]
    with patch.object(
        type(runtime.coordinator.config_entry), "async_start_reauth"
    ) as reauth:
        if failure == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await runtime.async_apply(0, confirm=True)
        else:
            with pytest.raises(ServiceValidationError) as raised:
                await runtime.async_apply(0, confirm=True)
            assert raised.value.translation_key == (
                "export_limit_session_expired"
                if failure == "session_expired"
                else "export_limit_unavailable"
            )
        if failure == "session_expired":
            reauth.assert_called_once_with(runtime.coordinator.hass)
            assert runtime.snapshot is None
        else:
            reauth.assert_not_called()
    assert runtime.pending is None
    client.async_set_export_limit.assert_not_awaited()
    runtime._store.async_save.assert_not_awaited()


async def test_reconciliation_accepts_fresh_form_when_zero_default_disappears(runtime):
    """A freshly matching form is valid even if the earlier form used zero."""
    _, fields = _zero_slew_form(runtime)
    refreshed_fields = [
        (key, "6980" if key == "info_pel_settings_info[slew_rate]" else value)
        for key, value in fields
    ]
    client = runtime.coordinator.client
    client.async_get_export_limit_form.side_effect = [fields, refreshed_fields]
    await runtime.async_apply(0, confirm=True)
    client.async_set_export_limit.assert_awaited_once_with(
        refreshed_fields, 0, 6980.0, before_write=ANY
    )


async def test_prepare_preserves_non_authentication_form_failure(runtime):
    failure = InvalidExportLimitForm("form unavailable")
    runtime.coordinator.client.async_get_export_limit_form.side_effect = failure
    with pytest.raises(ServiceValidationError) as caught:
        await runtime.async_prepare()
    assert caught.value.__cause__ is failure


class _HeldExportLimitConnector(aiohttp.TCPConnector):
    def __init__(self):
        super().__init__()
        self.connected = asyncio.Event()
        self.release = asyncio.Event()

    async def connect(self, *args, **kwargs):
        connection = await super().connect(*args, **kwargs)
        self.connected.set()
        await self.release.wait()
        return connection


@pytest.mark.parametrize(
    "authorized", [False, True, None], ids=["revoked", "authorized", "unguarded"]
)
async def test_export_limit_transport_guard_runs_after_connection(
    monkeypatch, authorized, loopback_sockets
):
    from custom_components.enphase_ev.api_client import export_limit_surface

    connector = _HeldExportLimitConnector()
    received = asyncio.Event()

    async def respond(reader, writer):
        data = await reader.read(8192)
        if data:
            assert data.startswith(b"PUT /site_pel_settings/123 ")
            received.set()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    fields = parse_form(form(), "123")
    monkeypatch.setattr(export_limit_surface, "BASE_URL", f"http://127.0.0.1:{port}")
    guard = MagicMock()

    async with (
        server,
        aiohttp.ClientSession(
            connector=connector,
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[export_limit_write_trace()],
        ) as session,
    ):
        client = EnphaseEVClient(
            session, "123", "token", "cookie", cookie_header_session=session
        )
        request = asyncio.create_task(
            client.async_set_export_limit(
                fields, 0, 6000, before_write=None if authorized is None else guard
            )
        )
        await asyncio.wait_for(connector.connected.wait(), 2)
        guard.assert_not_called()
        if authorized is False:
            guard.side_effect = ServiceValidationError(
                "authority revoked during connection"
            )
        connector.release.set()
        if authorized is False:
            with pytest.raises(ServiceValidationError, match="authority revoked"):
                await request
        else:
            await request
        if authorized is None:
            guard.assert_not_called()
        else:
            guard.assert_called_once_with()
        assert received.is_set() is (authorized is not False)


async def test_ordinary_export_limit_write_rechecks_retirement_after_connecting(
    runtime, monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import export_limit_surface

    received = asyncio.Event()

    async def put(_request):
        received.set()
        return web.Response()

    app = web.Application()
    app.router.add_put("/site_pel_settings/123", put)
    connector = _HeldExportLimitConnector()
    client = runtime.coordinator.client
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            connector=connector,
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[export_limit_write_trace()],
        ) as session,
    ):
        monkeypatch.setattr(
            export_limit_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        api = EnphaseEVClient(
            session, "123", "token", "cookie", cookie_header_session=session
        )
        client.async_set_export_limit.side_effect = api.async_set_export_limit
        applying = asyncio.create_task(runtime.async_apply(0, confirm=True))
        try:
            await asyncio.wait_for(connector.connected.wait(), timeout=2)
            assert runtime.pending["watts"] == 0
            runtime._store.async_save.assert_awaited_once_with(
                {"pending": runtime.pending}
            )
            runtime.stop()
            connector.release.set()
            with pytest.raises(ServiceValidationError) as blocked:
                await asyncio.wait_for(applying, timeout=2)
        finally:
            if not applying.done():
                applying.cancel()
                await asyncio.gather(applying, return_exceptions=True)

    assert blocked.value.translation_key == "export_limit_disabled"
    assert not received.is_set()
    assert runtime.pending is None
    assert runtime.request_status == "rejected"
    assert runtime._store.async_save.await_count == 2
    runtime._store.async_save.assert_awaited_with({"pending": None})
    client.async_get_export_limit_settings.assert_awaited_once_with()


async def test_export_guard_requires_transport_trace(runtime):
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
        client = EnphaseEVClient(
            session, "123", "token", "cookie", cookie_header_session=session
        )
        with pytest.raises(RuntimeError, match="requires the request trace"):
            await client.async_set_export_limit(
                parse_form(form(), "123"), 0, 6000, before_write=MagicMock()
            )


@pytest.mark.parametrize("confirmed", [False, True])
async def test_intent_cleanup_failure_retains_pending(runtime, confirmed):
    client = runtime.coordinator.client
    fail_cleanup = True

    async def save(data):
        if fail_cleanup and data["pending"] is None:
            raise OSError("disk unavailable")

    runtime._store.async_save.side_effect = save
    if confirmed:

        async def set_limit(*_args, before_write):
            before_write()
            client.async_get_export_limit_settings.return_value = payload(
                free_limit_value=0
            )

        client.async_set_export_limit.side_effect = set_limit
        await runtime.async_apply(0, confirm=True)
    else:
        client.async_set_export_limit.side_effect = _export_write_failure(
            Unauthorized()
        )
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply(0, confirm=True)
        assert error.value.translation_key == "export_limit_unavailable"

    assert runtime.pending["watts"] == 0
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(100, confirm=True)
    client.async_set_export_limit.assert_awaited_once()
    fail_cleanup = False
    await runtime.async_refresh()
    assert runtime.pending is None


async def test_reload_drains_export_intent_before_replacement(runtime):
    entered, release = asyncio.Event(), asyncio.Event()

    async def save(data):
        if data["pending"] is not None:
            entered.set()
            await release.wait()

    runtime._store.async_save.side_effect = save
    apply = asyncio.create_task(runtime.async_apply(0, confirm=True))
    await asyncio.wait_for(entered.wait(), 1)
    runtime.stop()
    drain = asyncio.create_task(runtime.async_wait_for_intent_transactions())
    await asyncio.sleep(0)
    assert not drain.done()
    release.set()
    with pytest.raises(ServiceValidationError):
        await apply
    await drain
    runtime.coordinator.client.async_set_export_limit.assert_not_awaited()
    runtime._store.async_save.assert_awaited_with({"pending": None})
    assert runtime.pending is None


@pytest.mark.parametrize("cancel", [False, True])
async def test_guarded_connection_failure_retires_unsent_intent(runtime, cancel):
    snapshot = await runtime.async_prepare()
    failure = asyncio.CancelledError if cancel else TimeoutError
    runtime.coordinator.client.async_set_export_limit.side_effect = failure
    guard = MagicMock()
    with pytest.raises(failure):
        await runtime.async_apply_guarded(0, expected=snapshot, before_write=guard)
    guard.assert_not_called()
    assert runtime.pending is None
    runtime._store.async_save.assert_awaited_with({"pending": None})


async def test_guarded_validation_error_after_send_keeps_pending_intent(runtime):
    snapshot = await runtime.async_prepare()
    guard = MagicMock()
    failure = ServiceValidationError("transport failed after authorization")

    async def write(fields, watts, slew, *, before_write):
        before_write()
        raise failure

    runtime.coordinator.client.async_set_export_limit.side_effect = write
    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply_guarded(0, expected=snapshot, before_write=guard)

    assert error.value is failure
    guard.assert_called_once_with()
    assert runtime.pending["watts"] == 0
    assert runtime.request_status == "unconfirmed"
    runtime._store.async_save.assert_awaited_once_with({"pending": runtime.pending})


@pytest.mark.parametrize("storage_recovers", [False, True])
async def test_reload_retries_unacknowledged_unsent_cleanup(runtime, storage_recovers):
    snapshot = await runtime.async_prepare()
    fail_clear = True

    async def save(data):
        if fail_clear and data["pending"] is None:
            raise OSError("disk unavailable")

    def deny():
        raise ServiceValidationError("operator paused")

    runtime._store.async_save.side_effect = save
    with pytest.raises(ServiceValidationError, match="operator paused"):
        await runtime.async_apply_guarded(0, expected=snapshot, before_write=deny)
    assert runtime.pending is not None
    runtime.stop()
    fail_clear = not storage_recovers
    await runtime.async_wait_for_intent_transactions()
    assert (runtime.pending is None) is storage_recovers


@pytest.mark.parametrize("caller", ["set", "disable", "guarded"])
@pytest.mark.parametrize("stale_settings", [False, True])
async def test_export_write_rejects_a_replacement_gateway(
    runtime, caller, stale_settings
):
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.enphase_ev.services import async_setup_services

    coord = runtime.coordinator
    entry = coord.config_entry
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    async_setup_services(coord.hass)
    original = await runtime.async_prepare()
    coord.client.devices_details.reset_mock()
    coord.client.devices_details.return_value["envoys"][0]["id"] = 300
    if not stale_settings:
        settings = payload()
        settings["data"]["gateway_settings"][0]["device_id"] = "300"
        coord.client.async_get_export_limit_settings.return_value = settings
    guard = MagicMock()
    with pytest.raises(ServiceValidationError) as error:
        if caller == "guarded":
            await runtime.async_apply_guarded(0, expected=original, before_write=guard)
        else:
            await coord.hass.services.async_call(
                DOMAIN,
                f"{caller}_export_limit",
                {
                    "config_entry_id": entry.entry_id,
                    "expected_gateway": original.gateway_identity,
                    **({"limit_watts": 0} if caller == "set" else {}),
                },
                blocking=True,
            )
    assert error.value.translation_key == (
        "export_limit_unavailable" if stale_settings else "export_limit_changed"
    )
    coord.client.devices_details.assert_awaited_once_with("envoy")
    assert runtime.attributes()["gateway_identity"] != original.gateway_identity
    guard.assert_not_called()
    coord.client.async_set_export_limit.assert_not_awaited()
    runtime._store.async_save.assert_not_awaited()


@pytest.mark.parametrize(
    "retired",
    [
        {"isRetired": True},
        {"status": " Retired "},
        {"statusText": "Retired"},
        {"status_text": "retired"},
    ],
)
async def test_retired_gateway_cannot_verify_export_limit_readback(runtime, retired):
    client = runtime.coordinator.client
    await runtime.async_refresh()
    last_readback = runtime.last_readback
    client.devices_details.return_value["envoys"][0].update(retired)

    result = await runtime.async_refresh()

    assert result["gateway_identity_verified"] is False
    assert result["gateway_identity"] is None
    assert runtime.last_readback == last_readback


@pytest.mark.parametrize("during", ["form", "save"])
@pytest.mark.parametrize("caller", ["explicit_gateway", "guarded", "implicit_gateway"])
async def test_late_gateway_replacement_retires_unsent_intent(runtime, during, caller):
    client = runtime.coordinator.client
    original = await runtime.async_prepare()
    fields = client.async_get_export_limit_form.return_value

    def replace_gateway():
        client.devices_details.return_value["envoys"][0]["id"] = 300

    def read_form():
        replace_gateway()
        return fields

    def save(data):
        if data["pending"] is not None:
            replace_gateway()

    if during == "form":
        client.async_get_export_limit_form.side_effect = read_form
    else:
        runtime._store.async_save.side_effect = save

    guard = MagicMock()
    with pytest.raises(ServiceValidationError) as error:
        if caller == "guarded":
            await runtime.async_apply_guarded(0, expected=original, before_write=guard)
        elif caller == "explicit_gateway":
            await runtime.async_apply(
                0, confirm=True, expected_gateway=original.gateway_identity
            )
        else:
            await runtime.async_apply(0, confirm=True)

    assert error.value.translation_key == "export_limit_changed"
    assert runtime.snapshot is None
    assert runtime.pending is None
    assert runtime.request_status == "rejected"
    runtime._store.async_save.assert_awaited_with({"pending": None})
    client.async_set_export_limit.assert_not_awaited()
    guard.assert_not_called()


async def test_expected_gateway_service_write_uses_send_boundary(runtime):
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.enphase_ev.services import async_setup_services

    coord = runtime.coordinator
    object.__setattr__(coord.config_entry, "state", ConfigEntryState.LOADED)
    async_setup_services(coord.hass)
    original = await runtime.async_prepare()
    client = coord.client

    async def write(_fields, watts, _slew, *, before_write):
        before_write()
        client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=watts
        )

    client.async_set_export_limit.side_effect = write
    await coord.hass.services.async_call(
        DOMAIN,
        "set_export_limit",
        {
            "config_entry_id": coord.config_entry.entry_id,
            "expected_gateway": original.gateway_identity,
            "limit_watts": 0,
        },
        blocking=True,
    )

    client.async_set_export_limit.assert_awaited_once()
    assert runtime.request_status == "confirmed"
    assert runtime.pending is None


async def test_failed_final_inventory_read_retires_unsent_intent(runtime):
    client = runtime.coordinator.client
    original = await runtime.async_prepare()
    client.devices_details.side_effect = [
        client.devices_details.return_value,
        TimeoutError(),
    ]

    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply(
            0, confirm=True, expected_gateway=original.gateway_identity
        )

    assert error.value.translation_key == "export_limit_unavailable"
    assert runtime.snapshot is None
    assert runtime.pending is None
    client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("service", ["set", "disable"])
@pytest.mark.parametrize("reason", ["export_limit_pending", "export_limit_mismatch"])
async def test_identity_bound_service_preparation_rejects_before_saving_or_sending(
    runtime, service, reason
):
    from homeassistant.config_entries import ConfigEntryState

    from custom_components.enphase_ev.services import async_setup_services

    coord = runtime.coordinator
    entry = coord.config_entry
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    async_setup_services(coord.hass)
    original = await runtime.async_prepare()
    if reason == "export_limit_pending":
        await runtime.async_apply(3000, confirm=True)
    else:
        coord.client.async_get_export_limit_form.return_value = parse_form(
            form().replace('value="5000"', 'value="9000"'), "123"
        )
    runtime._store.async_save.reset_mock()
    coord.client.async_set_export_limit.reset_mock()

    with pytest.raises(ServiceValidationError) as error:
        await coord.hass.services.async_call(
            DOMAIN,
            f"{service}_export_limit",
            {
                "config_entry_id": entry.entry_id,
                "expected_gateway": original.gateway_identity,
                **({"limit_watts": 0} if service == "set" else {}),
            },
            blocking=True,
        )
    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == reason
    runtime._store.async_save.assert_not_awaited()
    coord.client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("prepare", [False, True])
@pytest.mark.parametrize("pending", [False, True])
async def test_stale_single_settings_row_cannot_confirm_replaced_gateway(
    runtime, prepare, pending
):
    client = runtime.coordinator.client
    original = await runtime.async_prepare()
    assert runtime.verifies_export_limit_gateway
    assert runtime.attributes()["gateway_identity_verified"] is True
    last_readback = runtime.last_readback
    if pending:
        runtime.pending = {
            "gateway": original.gateway,
            "watts": original.watts,
            "slew": original.slew,
            "started": time.time(),
        }
        runtime.request_status = "pending"

    # The inventory changes while settings still return the original gateway
    # and a value that would satisfy a retry, confirmation or restoration.
    client.devices_details.return_value["envoys"][0]["id"] = 300
    if prepare:
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_prepare()
        assert error.value.translation_key == "export_limit_unavailable"
    else:
        await runtime.async_refresh()
    assert runtime.attributes()["gateway_identity"] is None
    assert runtime.attributes()["gateway_identity_verified"] is False
    assert runtime.last_readback == last_readback
    assert (runtime.pending is not None) is pending
    runtime._store.async_save.assert_not_awaited()
    client.async_set_export_limit.assert_not_awaited()

    settings = payload()
    settings["data"]["gateway_settings"][0]["device_id"] = "300"
    client.async_get_export_limit_settings.return_value = settings
    await runtime.async_refresh()
    assert runtime.attributes()["gateway_identity"] != original.gateway_identity
    assert (runtime.pending is not None) is pending


@pytest.mark.parametrize(
    "case",
    [
        "replacement",
        "legacy",
        "settled",
        "too_early",
        "same_gateway",
        "wrong_original",
        "wrong_replacement",
        "stale_settings",
        "unsupported",
        "save_failed",
    ],
)
async def test_operator_can_retire_only_expired_intent_for_a_verified_replaced_gateway(
    runtime, case
):
    from custom_components.enphase_ev.export_limit_runtime import OBSERVATION_SECONDS

    client = runtime.coordinator.client
    original = await runtime.async_prepare()
    await runtime.async_apply(
        0, confirm=True, expected_gateway=original.gateway_identity
    )
    assert runtime.pending is not None
    if case == "settled":
        runtime.pending = None
    elif case != "too_early":
        runtime.pending["started"] -= OBSERVATION_SECONDS + 1
    pending = runtime.pending
    client.async_set_export_limit.reset_mock()
    runtime._store.async_save.reset_mock()
    if case != "same_gateway":
        client.devices_details.return_value["envoys"][0]["id"] = 300
        if case != "stale_settings":
            settings = payload(enable_dynamic_limiting=case == "unsupported")
            settings["data"]["gateway_settings"][0]["device_id"] = "300"
            client.async_get_export_limit_settings.return_value = settings
    from hashlib import sha256

    replacement = sha256(b"300").hexdigest()
    if case == "same_gateway":
        replacement = original.gateway_identity
    elif case == "wrong_replacement":
        replacement = "b" * 64
    expected_original = (
        None
        if case in {"legacy", "same_gateway"}
        else "a" * 64 if case == "wrong_original" else original.gateway_identity
    )
    if case == "save_failed":
        runtime._store.async_save.side_effect = OSError
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_retire_replaced_intent(
                replacement, original_gateway=expected_original
            )
        assert error.value.translation_key == "export_limit_unavailable"
        assert runtime.pending is pending
        runtime._store.async_save.side_effect = None
        runtime._store.async_save.reset_mock()
    retired = await runtime.async_retire_replaced_intent(
        replacement, original_gateway=expected_original
    )
    assert retired is (case in {"replacement", "legacy", "settled", "save_failed"})
    assert runtime.pending is (None if retired else pending)
    client.async_set_export_limit.assert_not_awaited()
    if retired and pending is not None:
        runtime._store.async_save.assert_awaited_once_with({"pending": None})
        assert runtime.attributes()["request_status"] == "unconfirmed"
        assert runtime.attributes()["gateway_identity"] == replacement
    else:
        runtime._store.async_save.assert_not_awaited()


@pytest.mark.parametrize("status", [422, 302])
async def test_export_write_classifies_rejection_without_waiting_for_body(
    runtime, monkeypatch, loopback_sockets, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client.export_limit_surface import (
        export_limit_write_trace,
    )

    release_body = asyncio.Event()
    headers_sent = asyncio.Event()

    async def put(request):
        headers = {"Location": "/login"} if status == 302 else {}
        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)
        headers_sent.set()
        await release_body.wait()
        return response

    app = web.Application()
    app.router.add_put("/site_pel_settings/123", put)
    async with TestServer(app) as server:
        monkeypatch.setattr(
            "custom_components.enphase_ev.api_client.export_limit_surface.BASE_URL",
            str(server.make_url("/")).rstrip("/"),
        )
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[export_limit_write_trace()],
        ) as session:
            client = EnphaseEVClient(
                session, "123", "token", "cookie", cookie_header_session=session
            )
            snapshot = await runtime.async_prepare()
            runtime.coordinator.client.async_set_export_limit.side_effect = (
                client.async_set_export_limit
            )
            guard = MagicMock()
            try:
                with (
                    patch.object(
                        type(runtime.coordinator.config_entry), "async_start_reauth"
                    ),
                    pytest.raises(ServiceValidationError) as error,
                ):
                    async with asyncio.timeout(1):
                        await runtime.async_apply_guarded(
                            0, expected=snapshot, before_write=guard
                        )
                assert headers_sent.is_set()
                assert error.value.translation_key == (
                    "export_limit_session_expired"
                    if status == 302
                    else "export_limit_unavailable"
                )
                guard.assert_called_once_with()
                assert runtime.pending is None
                runtime._store.async_save.assert_awaited_with({"pending": None})
            finally:
                release_body.set()


@pytest.mark.parametrize("failure", ["timeout", "cancelled", "guard_cleanup"])
async def test_guarded_unsent_intent_cleanup_preserves_failure(runtime, failure):
    client = runtime.coordinator.client
    snapshot = await runtime.async_prepare()
    denial = ServiceValidationError("Planner withdrew authority")
    original = {
        "timeout": TimeoutError(),
        "cancelled": asyncio.CancelledError(),
        "guard_cleanup": denial,
    }[failure]
    if failure == "guard_cleanup":
        runtime._store.async_save.side_effect = [
            None,
            OSError("disk"),
            OSError("disk"),
            None,
        ]

    def guard():
        raise denial

    async def write(fields, watts, slew, *, before_write):
        if failure == "guard_cleanup":
            before_write()
        raise original

    client.async_set_export_limit.side_effect = write
    with pytest.raises(type(original)) as error:
        await runtime.async_apply_guarded(0, expected=snapshot, before_write=guard)
    assert error.value is original
    if failure == "guard_cleanup":
        assert runtime.pending["watts"] == 0
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh()
        await runtime.async_refresh()
    assert runtime.pending is None
    assert runtime.request_status == "rejected"
    runtime._store.async_save.assert_awaited_with({"pending": None})


@pytest.mark.parametrize(
    ("reload_during_cleanup", "cleanup_fails"),
    [(False, True), (True, True), (True, False)],
)
async def test_failed_unsent_intent_cleanup_survives_runtime_reload(
    runtime, reload_during_cleanup, cleanup_fails
):
    coord = runtime.coordinator
    snapshot = await runtime.async_prepare()
    entered, release = asyncio.Event(), asyncio.Event()
    saved = None
    cleanup_attempts = 0

    async def save(data):
        nonlocal saved, cleanup_attempts
        if data["pending"] is None:
            cleanup_attempts += 1
            if cleanup_attempts == 1:
                entered.set()
                await release.wait()
                if cleanup_fails:
                    raise OSError("cleanup unavailable")
        saved = data

    async def load():
        return saved

    def deny():
        raise ServiceValidationError("Planner withdrew authority")

    async def write(fields, watts, slew, *, before_write):
        before_write()

    runtime._store.async_save.side_effect = save
    runtime._store.async_load.side_effect = load
    coord.client.async_set_export_limit.side_effect = write
    rejected = asyncio.create_task(
        runtime.async_apply_guarded(0, expected=snapshot, before_write=deny)
    )
    await asyncio.wait_for(entered.wait(), 1)
    assert saved["pending"]["watts"] == 0
    runtime.stop()
    restored = ExportLimitRuntime(coord)
    restored._store = runtime._store
    with patch.object(restored, "_schedule"):
        if reload_during_cleanup:
            refresh = asyncio.create_task(restored.async_refresh())
            await asyncio.sleep(0)
            assert not refresh.done()
        release.set()
        with pytest.raises(ServiceValidationError, match="Planner withdrew authority"):
            await rejected
        if reload_during_cleanup:
            await refresh
        else:
            await restored.async_refresh()
        assert saved == {"pending": None}
        assert restored.pending is None
        assert restored.request_status == ("rejected" if cleanup_fails else "idle")
        assert cleanup_attempts == 1 + cleanup_fails
        assert not restored._unsent_cleanup_pending
        coord.client.async_set_export_limit.assert_awaited_once()
    restored.stop()


async def test_config_entry_reload_waits_for_retiring_guarded_write(runtime, hass):
    from custom_components.enphase_ev import async_setup_entry, async_unload_entry

    coord = runtime.coordinator
    entry = coord.config_entry
    snapshot = await runtime.async_prepare()
    write_waiting, release_write, setup_waiting = (asyncio.Event() for _ in range(3))
    saved = None

    async def save(data):
        nonlocal saved
        saved = data

    async def write(fields, watts, slew, *, before_write):
        write_waiting.set()
        await release_write.wait()
        before_write()

    async def cleanup():
        runtime.stop()

    runtime._store.async_save.side_effect = save
    coord.client.async_set_export_limit.side_effect = write
    coord.async_cleanup_runtime_state = cleanup
    guard = MagicMock()

    async def setup_replacement(hass, entry, snapshot):
        replacement = ExportLimitRuntime(coord)

        async def load():
            return saved

        replacement._store = SimpleNamespace(async_load=AsyncMock(side_effect=load))
        coord.export_limit_runtime = replacement
        entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        setup_waiting.set()
        with patch.object(replacement, "_schedule"):
            await replacement.async_start()
        return True

    old_write = asyncio.create_task(
        runtime.async_apply_guarded(0, expected=snapshot, before_write=guard)
    )
    await asyncio.wait_for(write_waiting.wait(), 1)
    assert saved["pending"]["watts"] == 0
    with patch.object(hass.config_entries, "async_unload_platforms_or_raise"):
        assert await async_unload_entry(hass, entry)
    with patch(
        "custom_components.enphase_ev._async_setup_entry_impl",
        side_effect=setup_replacement,
    ):
        reloading = asyncio.create_task(async_setup_entry(hass, entry))
        await asyncio.wait_for(setup_waiting.wait(), 1)
        replacement = coord.export_limit_runtime
        assert not reloading.done()
        replacement._store.async_load.assert_not_awaited()
        release_write.set()
        with pytest.raises(ServiceValidationError) as error:
            await old_write
        assert error.value.translation_key == "export_limit_disabled"
        assert await reloading

    guard.assert_not_called()
    assert saved == {"pending": None}
    assert replacement.pending is None
    assert replacement.request_status == "idle"


async def test_background_poll_respects_retry_after(runtime, monkeypatch):
    from custom_components.enphase_ev import export_limit_runtime

    client = runtime.coordinator.client
    client.async_get_export_limit_settings.side_effect = [
        aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "600"}
        ),
        payload(),
    ]
    clock = 1000.0
    delays = []

    async def wait(delay):
        nonlocal clock
        delays.append(delay)
        clock += delay
        if len(delays) == 3:
            runtime.stop()

    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    monkeypatch.setattr(runtime, "_wait_for_poll", wait)
    await runtime._poll()
    assert delays == [60.0, 600.0, 60.0]
    assert client.async_get_export_limit_settings.await_count == 2
    assert runtime.snapshot is not None


async def test_background_refresh_skips_activation_and_scopes_readback(
    runtime, monkeypatch
):
    from custom_components.enphase_ev import export_limit_runtime

    clock = 1000.0
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    client = runtime.coordinator.client
    client.activation_auth_revision = 0
    changed = Mock()
    readback = Mock()
    remove_changed = runtime.async_add_listener(changed)
    runtime.async_add_listener(readback, include_readback=True)

    await runtime.async_refresh(background=True)
    clock += 60
    await runtime.async_refresh(background=True)
    assert readback.call_count == 2
    changed.assert_called_once()

    client.activation_auth_revision += 1
    clock += 60
    await runtime.async_refresh(background=True)
    remove_changed()
    await runtime.async_refresh()
    client.async_get_activation_device_list.assert_not_awaited()
    client.async_get_export_limit_summary.assert_awaited_once()
    changed.assert_called_once()
    runtime.coordinator.async_update_listeners.assert_not_called()


async def test_failing_listener_does_not_strand_export_intent(runtime, caplog):
    client = runtime.coordinator.client
    await runtime.async_prepare()

    def check_pending():
        if runtime.request_status == "pending":
            raise RuntimeError("subscriber failure")

    observed = []
    runtime.async_add_listener(check_pending)
    runtime.async_add_listener(lambda: observed.append(runtime.request_status))

    async def apply(*_args, before_write):
        before_write()
        client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=0
        )

    client.async_set_export_limit.side_effect = apply
    result = await runtime.async_apply(0, confirm=True)

    client.async_set_export_limit.assert_awaited_once()
    assert observed == ["pending", "confirmed"]
    assert result["request_status"] == "confirmed"
    runtime._store.async_save.assert_awaited_with({"pending": None})
    assert "subscriber failure" in caplog.text


async def test_manual_retry_after_delays_background_export_poll(runtime, monkeypatch):
    from custom_components.enphase_ev import export_limit_runtime

    client = runtime.coordinator.client
    clock = 1000.0
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    for delay in (600, 120):
        client.async_get_export_limit_settings.side_effect = (
            aiohttp.ClientResponseError(
                None, (), status=429, headers={"Retry-After": str(delay)}
            )
        )
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh()
        assert runtime._poll_delay() == 1600 - clock
        clock += 60

    client.async_get_export_limit_settings.side_effect = None
    await runtime.async_refresh(background=True)
    assert client.async_get_export_limit_settings.await_count == 2
    clock = 1600
    await runtime.async_refresh(background=True)
    assert client.async_get_export_limit_settings.await_count == 3


@pytest.mark.parametrize(
    "operation", ["prepare", "pre_write", "post_write", "final_inventory"]
)
async def test_retry_after_from_export_limit_checks_delays_poll(
    runtime, monkeypatch, operation
):
    from custom_components.enphase_ev import export_limit_runtime

    client = runtime.coordinator.client
    original = await runtime.async_prepare()
    clock = 1000.0
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    error = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "600"}
    )
    if operation == "prepare":
        client.async_get_export_limit_form.side_effect = error
        with pytest.raises(ServiceValidationError):
            await runtime.async_prepare()
        client.async_get_export_limit_form.side_effect = None
    elif operation == "pre_write":
        client.async_get_export_limit_settings.side_effect = error
        with pytest.raises(ServiceValidationError):
            await runtime.async_apply(0, confirm=True)
    elif operation == "post_write":
        client.async_get_export_limit_settings.side_effect = [payload(), error]
        runtime._task = asyncio.current_task()
        try:
            await runtime.async_apply(0, confirm=True)
            assert runtime._wake.is_set()
        finally:
            runtime._task = None
    else:
        client.devices_details.side_effect = [
            client.devices_details.return_value,
            error,
        ]
        with pytest.raises(ServiceValidationError) as caught:
            await runtime.async_apply(
                0, confirm=True, expected_gateway=original.gateway_identity
            )
        assert caught.value.translation_key == "export_limit_unavailable"
        assert runtime.pending is None
        client.devices_details.side_effect = None
        client.async_set_export_limit.assert_not_awaited()

    before_poll = client.async_get_export_limit_settings.await_count
    client.async_get_export_limit_settings.side_effect = None
    assert runtime._poll_delay() == 600
    await runtime.async_refresh(background=True)
    assert client.async_get_export_limit_settings.await_count == before_poll
    clock += 600
    await runtime.async_refresh(background=True)
    assert client.async_get_export_limit_settings.await_count == before_poll + 1


async def test_rate_limited_write_defers_readback_without_replay(runtime, monkeypatch):
    from custom_components.enphase_ev import export_limit_runtime

    clock = 1000.0
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    client = runtime.coordinator.client
    client.async_set_export_limit.side_effect = _export_write_failure(
        aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "600"}
        )
    )

    result = await runtime.async_apply(0, confirm=True)

    assert result["request_status"] == "unconfirmed"
    assert result["requested_watts"] == 0
    assert result["confirmed_watts"] == 5000
    assert result["last_successful_readback"] == 1000.0
    assert runtime._poll_delay() == 600
    client.async_get_export_limit_settings.assert_awaited_once()
    pending = {"gateway": "200", "watts": 0, "slew": 6000, "started": 1000.0}
    assert runtime._store.async_save.await_args_list == [
        call({"pending": pending}),
        call({"pending": {**pending, "retry_at_utc": 1600.0}}),
    ]

    client.async_get_export_limit_settings.return_value = payload(free_limit_value=0)
    clock += 599
    for background in (False, True):
        result = await runtime.async_refresh(background=background)
        assert result["pending"] is True
        assert result["last_successful_readback"] == 1000.0
    assert not await runtime.async_retire_replaced_intent(
        "different", original_gateway=None
    )
    with pytest.raises(ServiceValidationError) as prepare_error:
        await runtime.async_prepare()
    assert prepare_error.value.translation_key == "export_limit_pending"
    with pytest.raises(ServiceValidationError) as apply_error:
        await runtime.async_apply(1000, confirm=True)
    assert apply_error.value.translation_key == "export_limit_pending"
    client.async_get_export_limit_settings.assert_awaited_once()
    client.async_get_activation_device_list.assert_not_awaited()
    client.async_get_export_limit_form.assert_awaited_once()

    clock += 1
    result = await runtime.async_refresh(background=True)
    assert result["request_status"] == "confirmed"
    assert result["confirmed_watts"] == 0
    assert result["pending"] is False
    assert result["last_successful_readback"] == 1600.0
    assert client.async_get_export_limit_settings.await_count == 2
    runtime._store.async_save.assert_awaited_with({"pending": None})
    client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("elapsed", [599, 600])
@pytest.mark.parametrize("fail_first_deadline_save", [False, True])
@pytest.mark.parametrize("http_status", [302, 503])
async def test_export_limit_restores_dispatched_retry_deadline(
    runtime, monkeypatch, elapsed, fail_first_deadline_save, http_status
):
    from custom_components.enphase_ev import export_limit_runtime

    clock = 1000.0
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    coord = runtime.coordinator
    client = coord.client
    client.async_set_export_limit.side_effect = _export_write_failure(
        aiohttp.ClientResponseError(
            None, (), status=http_status, headers={"Retry-After": "600"}
        )
    )
    with patch.object(ExportLimitRuntime, "_schedule") as schedule:
        previous = ExportLimitRuntime(coord)
        save = previous._store.async_save

        async def save_pending(data):
            if "retry_at_utc" in data["pending"] and fail_first_deadline_save:
                raise OSError("temporary storage failure")
            await save(data)

        monkeypatch.setattr(previous._store, "async_save", save_pending)
        await previous.async_apply(0, confirm=True)
        saved = (await previous._store.async_load())["pending"]
        assert saved.get("retry_at_utc") == (
            None if fail_first_deadline_save else 1600.0
        )

        previous.stop()
        clock += elapsed
        client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=0
        )
        restored = ExportLimitRuntime(coord)
        schedule.reset_mock()
        await restored.async_start()
        schedule.assert_called_once()

        if elapsed < 600:
            assert restored.pending is not None
            assert restored._poll_delay() == 1
            assert (await restored._store.async_load())["pending"][
                "retry_at_utc"
            ] == 1600.0
            client.async_get_export_limit_settings.assert_awaited_once()
            clock += 1
            await restored.async_refresh(background=True)
        client.async_get_export_limit_settings.assert_awaited_with()
    assert restored.request_status == "confirmed"
    assert await restored._store.async_load() == {"pending": None}
    client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize(
    "status, location",
    [
        (202, None),
        (302, "/systems/123/details"),
        (302, "/login"),
        (429, None),
        (503, None),
    ],
)
async def test_export_limit_http_retry_after_does_not_wait_for_response_body(
    status, location, monkeypatch, loopback_sockets
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev.api_client import export_limit_surface
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    release_response = asyncio.Event()

    async def reply(request):
        headers = {"Retry-After": "600"}
        if location:
            headers["Location"] = location
        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)
        await release_response.wait()
        return response

    app = web.Application()
    app.router.add_put("/site_pel_settings/123", reply)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        origin = str(server.make_url("/")).rstrip("/")
        fields = parse_form(form(), "123")
        monkeypatch.setattr(export_limit_surface, "BASE_URL", origin)
        client = EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        try:
            expected = (
                ActivationSessionExpired
                if location == "/login"
                else aiohttp.ClientResponseError
            )
            with pytest.raises(expected) as error:
                await asyncio.wait_for(
                    write_settings(client, fields, 0, 6000), timeout=2
                )
            if isinstance(error.value, aiohttp.ClientResponseError):
                assert error.value.status == status
            assert retry_after_delay(error.value) == 600
        finally:
            release_response.set()


@pytest.mark.parametrize("status", [202, 403])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_export_limit_keeps_retry_after_interrupted_html_probe(
    runtime, monkeypatch, loopback_sockets, status, cancelled
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev import export_limit_runtime
    from custom_components.enphase_ev.api_client import (
        export_limit_surface,
        request_surface,
    )
    from custom_components.enphase_ev.api_client.common import guarded_write_trace

    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: 1000.0, monotonic=lambda: 1000.0),
    )
    reading_body = asyncio.Event()
    release = asyncio.Event()
    probe = request_surface._probe_html_login

    async def observe_probe(response):
        reading_body.set()
        return await probe(response)

    monkeypatch.setattr(request_surface, "_probe_html_login", observe_probe)

    async def reply(request):
        response = web.StreamResponse(
            status=status, headers={"Content-Type": "text/html", "Retry-After": "600"}
        )
        await response.prepare(request)
        await release.wait()
        return response

    app = web.Application()
    app.router.add_put("/site_pel_settings/123", reply)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(), trace_configs=[guarded_write_trace()]
        ) as session,
    ):
        monkeypatch.setattr(
            export_limit_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        http = EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        http._timeout = 1 if cancelled else 0.2
        client = runtime.coordinator.client
        client.async_set_export_limit.side_effect = http.async_set_export_limit
        try:
            apply = asyncio.create_task(runtime.async_apply(0, confirm=True))
            await asyncio.wait_for(reading_body.wait(), timeout=2)
            if cancelled:
                apply.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await apply
            elif status == 403:
                with pytest.raises(ServiceValidationError) as rejected:
                    await apply
                assert rejected.value.translation_key == "export_limit_unavailable"
            else:
                await apply
            assert runtime._write_retry_active()
            (saved,), _ = runtime._store.async_save.call_args
            if status == 403:
                assert runtime.pending is None
                assert saved == {"pending": None, "retry_at_utc": 1600.0}
            else:
                assert runtime.request_status == "unconfirmed"
                assert saved["pending"]["retry_at_utc"] == 1600.0
            await runtime.async_refresh(background=True)
            client.async_get_export_limit_settings.assert_awaited_once()
            client.async_set_export_limit.assert_awaited_once()
        finally:
            release.set()


async def test_export_limit_failed_retry_save_keeps_intent_blocked(runtime, caplog):
    client = runtime.coordinator.client
    client.async_set_export_limit.side_effect = _export_write_failure(
        aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "600"}
        )
    )
    runtime._store.async_save.side_effect = [None, OSError("offline")]

    result = await runtime.async_apply(0, confirm=True)

    assert result["request_status"] == "unconfirmed"
    assert "Could not save the Export Limit retry deadline" in caplog.text
    await runtime.async_refresh()
    client.async_get_export_limit_settings.assert_awaited_once()
    client.async_set_export_limit.assert_awaited_once()


async def test_pending_observation_expires_while_readback_is_rate_limited(
    runtime, monkeypatch
):
    from custom_components.enphase_ev import export_limit_runtime

    clock = 1000.0
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.side_effect = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "600"}
    )
    runtime.pending = {
        "gateway": "gateway",
        "started": clock - 590,
        "watts": 0,
        "slew": 6000,
    }
    runtime.request_status = "pending"
    listener = Mock()
    runtime.async_add_listener(listener)

    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    listener.assert_called_once()
    assert runtime._poll_delay() == 10
    clock += 10
    await runtime.async_refresh(background=True)
    await runtime.async_refresh(background=True)
    assert runtime.request_status == "unconfirmed"
    assert listener.call_count == 2
    assert runtime._poll_delay() == 590
    client.async_get_export_limit_settings.assert_awaited_once()
    client.async_get_export_limit_settings.side_effect = None
    await runtime.async_refresh()
    assert runtime._poll_delay() == 590


async def test_poll_exits_without_read_when_runtime_is_disabled(runtime, hass):
    hass.config_entries.async_update_entry(runtime.coordinator.config_entry, options={})
    await runtime._poll()
    runtime.coordinator.client.async_get_export_limit_settings.assert_not_awaited()


async def test_export_entities_subscribe_only_to_relevant_updates(
    hass, config_entry, coordinator_factory, monkeypatch
):
    from homeassistant.helpers.entity_component import EntityComponent
    import logging

    from custom_components.enphase_ev.select import ExportLimitSelect
    from custom_components.enphase_ev.sensor_control_updates import (
        EnphaseDeviceUpdateStatusSensor,
    )

    coord = coordinator_factory()
    coord.config_entry = config_entry
    coord.last_update_success = True
    hass.config_entries.async_update_entry(
        config_entry, options={OPT_EXPORT_LIMIT_CONTROLS_ENABLED: True}
    )
    coord.client.async_prepare_activation_auth = AsyncMock(return_value=True)
    coord.client.async_get_activation_device_list = AsyncMock(return_value={})
    settings = payload()
    settings["data"]["gateway_settings"][0]["site_id"] = str(coord.site_id)
    coord.client.async_get_export_limit_settings = AsyncMock(return_value=settings)
    coord.client.devices_details = AsyncMock(
        return_value={"envoys": [{"id": 200, "serial_number": "test-envoy"}]}
    )
    runtime = coord.export_limit_runtime
    runtime._store = SimpleNamespace(async_load=AsyncMock(return_value=None))
    monkeypatch.setattr(runtime, "_schedule", Mock())
    monkeypatch.setattr(
        "custom_components.enphase_ev.sensor_base.inventory_type_available",
        lambda *_args: True,
    )
    clock = 1000.0
    monkeypatch.setattr(
        "custom_components.enphase_ev.export_limit_runtime.time.time", lambda: clock
    )
    export_sensor = EnphaseExportLimitSensor(coord)
    status_sensor = EnphaseDeviceUpdateStatusSensor(coord, "envoy")
    battery_status_sensor = EnphaseDeviceUpdateStatusSensor(coord, "encharge")
    export_select = ExportLimitSelect(coord)
    sensor_component = EntityComponent(logging.getLogger(__name__), "sensor", hass)
    select_component = EntityComponent(logging.getLogger(__name__), "select", hass)
    sensor_component._platforms["sensor"].config_entry = config_entry
    select_component._platforms["select"].config_entry = config_entry
    await sensor_component.async_add_entities(
        [export_sensor, status_sensor, battery_status_sensor]
    )
    await select_component.async_add_entities([export_select])
    unrelated = Mock()
    remove_unrelated = coord.async_add_listener(unrelated)
    try:
        await runtime.async_refresh(background=True)
        assert hass.states.get(export_sensor.entity_id).state == "limited"
        assert hass.states.get(export_select.entity_id).state == "enable_limit"
        previous_battery_status = hass.states.get(battery_status_sensor.entity_id)

        clock += 60
        await runtime.async_refresh(background=True)
        assert (
            hass.states.get(export_sensor.entity_id).attributes[
                "last_successful_readback"
            ]
            == clock
        )
        assert (
            hass.states.get(export_select.entity_id).attributes[
                "last_successful_readback"
            ]
            == clock
        )
        assert (
            hass.states.get(status_sensor.entity_id).attributes["updates"][
                "export_limit"
            ]["last_successful_readback"]
            == clock
        )
        assert (
            hass.states.get(battery_status_sensor.entity_id) is previous_battery_status
        )
        coord.client.devices_details.side_effect = TimeoutError()
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh(background=True)
        stale = hass.states.get(export_sensor.entity_id)
        assert stale.state == "limited"
        assert stale.attributes["readback_stale"] is True
        assert stale.attributes["last_successful_readback"] == clock
        assert hass.states.get(export_select.entity_id).state == "unavailable"
        update = hass.states.get(status_sensor.entity_id).attributes["updates"][
            "export_limit"
        ]
        assert update["read_error"] == {
            "stage": "gateway identity",
            "reason": "TimeoutError",
        }
        assert update["next_retry_at"]
        runtime._expire_readback()
        assert hass.states.get(export_sensor.entity_id).state == "unavailable"
        assert hass.states.get(export_select.entity_id).state == "unavailable"
        coord.client.devices_details.side_effect = None
        await runtime.async_refresh()
        assert hass.states.get(export_sensor.entity_id).state == "limited"
        assert hass.states.get(export_select.entity_id).state == "enable_limit"
        unrelated.assert_not_called()
    finally:
        remove_unrelated()
        await sensor_component.async_remove_entity(export_sensor.entity_id)
        await sensor_component.async_remove_entity(status_sensor.entity_id)
        await sensor_component.async_remove_entity(battery_status_sensor.entity_id)
        await select_component.async_remove_entity(export_select.entity_id)
    assert not runtime._listeners


async def test_export_limit_proxy_rejection_before_dispatch_preserves_http_retry(
    runtime, monkeypatch
):
    from custom_components.enphase_ev import export_limit_runtime

    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(monotonic=lambda: 1000.0, time=lambda: 1000.0),
    )
    client = runtime.coordinator.client
    rejection = aiohttp.ClientHttpProxyError(
        None, (), status=503, headers={"Retry-After": "600"}
    )
    client.async_set_export_limit.side_effect = rejection

    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply(0, confirm=True)

    assert error.value.translation_key == "export_limit_unavailable"
    assert error.value.__cause__ is rejection
    assert error.value.__cause__.status == 503
    assert retry_after_delay(error.value) == 600
    assert runtime.pending is None
    assert runtime.request_status == "rejected"
    assert runtime._poll_delay() == 600
    assert [
        saved.args[0].get("pending")
        for saved in runtime._store.async_save.await_args_list
    ] == [
        {"gateway": "200", "watts": 0, "slew": 6000, "started": 1000.0},
        None,
    ]
    client.async_set_export_limit.assert_awaited_once()
    client.async_get_export_limit_settings.assert_awaited_once()


@pytest.mark.parametrize("status", [429, 503])
async def test_export_limit_form_retry_is_chained_without_discarding_verified_readback(
    runtime, status
):
    client = runtime.coordinator.client
    throttle = aiohttp.ClientResponseError(
        None, (), status=status, headers={"Retry-After": "600"}
    )
    client.async_get_export_limit_form.side_effect = throttle

    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_prepare()

    assert error.value.translation_key == "export_limit_unavailable"
    assert error.value.__cause__ is throttle
    assert retry_after_delay(error.value) == 600
    assert runtime.snapshot is not None
    assert not runtime.write_access_available
    attrs = runtime.attributes()
    assert attrs["read_error"] == {"stage": "form", "status": status}
    assert attrs["next_retry_at"]
    client.async_get_activation_device_list.assert_not_awaited()
    client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("status", [302, 418])
async def test_export_limit_form_http_retry_defers_the_next_settings_read(
    runtime, monkeypatch, loopback_sockets, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.enphase_ev import export_limit_runtime
    from custom_components.enphase_ev.api_client import export_limit_surface

    clock = 1000.0
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock, monotonic=lambda: clock),
    )
    release = asyncio.Event()
    paths = []

    async def reply(request):
        paths.append(request.path_qs)
        response = web.StreamResponse(
            status=status,
            headers={"Location": "/settings", "Retry-After": "600"},
        )
        await response.prepare(request)
        await release.wait()
        return response

    app = web.Application()
    app.router.add_get("/site_pel_settings/123/edit", reply)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        monkeypatch.setattr(
            export_limit_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        http = EnphaseEVClient(
            session, "123", "saved", None, cookie_header_session=session
        )
        client = runtime.coordinator.client
        client.async_get_export_limit_form.side_effect = (
            http.async_get_export_limit_form
        )
        try:
            with pytest.raises(ServiceValidationError) as error:
                await asyncio.wait_for(runtime.async_prepare(), timeout=2)
            assert error.value.translation_key == "export_limit_unavailable"
            assert retry_after_delay(error.value) == 600
            await runtime.async_refresh(background=True)
            client.async_get_export_limit_settings.assert_awaited_once()
            clock += 600
            await runtime.async_refresh(background=True)
            assert client.async_get_export_limit_settings.await_count == 2
            assert paths == ["/site_pel_settings/123/edit?settings_view=true"]
            client.async_set_export_limit.assert_not_awaited()
        finally:
            release.set()


@pytest.mark.parametrize(
    "stage", ["async_get_export_limit_settings", "devices_details"]
)
@pytest.mark.parametrize("error", [TimeoutError, aiohttp.ClientPayloadError])
async def test_transient_poll_retains_only_verified_readback(
    runtime, stage, caplog, error
):
    client = runtime.coordinator.client
    await runtime.async_refresh()
    original = runtime.snapshot
    stamp = runtime.last_readback
    read = getattr(client, stage)
    read.side_effect = error("private response")
    listener = Mock()
    runtime.async_add_listener(listener)
    with caplog.at_level(
        "DEBUG", logger="custom_components.enphase_ev.export_limit_runtime"
    ):
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh(background=True)
    assert "private response" not in caplog.text
    assert f"read failed ({error.__name__})" in caplog.text
    listener.assert_called_once()
    assert runtime.snapshot is original
    assert runtime.attributes()["readback_stale"] is True
    assert runtime.attributes()["gateway_identity_verified"] is False
    assert runtime.diagnostics() == {
        "gateway_identity_verified": False,
        "portal_summary": None,
    }
    assert runtime.last_readback == stamp
    timer = runtime._readback_timer
    assert timer.when() == runtime._readback_deadline
    runtime._retry_at = 0
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime._readback_timer is timer
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    client.async_set_export_limit.assert_not_awaited()
    assert runtime.snapshot is None
    assert timer.cancelled()


async def test_settings_404_preserves_only_bounded_display_and_recovers(runtime):
    client = runtime.coordinator.client
    read = client.async_get_export_limit_settings
    missing = aiohttp.ClientResponseError(None, (), status=404, message="private")
    read.side_effect = missing
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime.snapshot is None
    assert runtime.diagnostics()["read_error"] == {"stage": "settings", "status": 404}
    client.devices_details.assert_not_awaited()

    read.side_effect = None
    await runtime.async_refresh()
    assert "read_error" not in runtime.diagnostics()
    snapshot = runtime.snapshot
    stamp = runtime.last_readback
    deadline = runtime._readback_deadline
    read.side_effect = missing
    runtime._retry_at = 0
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime.snapshot is snapshot
    assert runtime.last_readback == stamp
    assert runtime.attributes()["readback_stale"]
    assert not runtime.attributes()["gateway_identity_verified"]
    assert runtime._readback_timer.when() == deadline
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    client.async_set_export_limit.assert_not_awaited()
    assert runtime.snapshot is None

    read.side_effect = None
    client.devices_details.side_effect = missing
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh()
    assert runtime.diagnostics()["read_error"] == {
        "stage": "gateway identity",
        "status": 404,
    }
    client.devices_details.side_effect = None
    assert (await runtime.async_refresh())["gateway_identity_verified"]
    assert "read_error" not in runtime.diagnostics()


async def test_export_poll_expires_without_extending_pending_or_retry(runtime):
    client = runtime.coordinator.client
    await runtime.async_refresh()
    runtime.pending = {
        "gateway": "200",
        "started": time.time(),
        "watts": 0,
        "slew": 6000,
    }
    runtime.request_status = "pending"
    client.devices_details.side_effect = aiohttp.ClientResponseError(
        None, (), status=503, headers={"Retry-After": "900"}
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime._poll_delay() > 590
    runtime._expire_readback()
    assert runtime.snapshot is None
    assert runtime.request_status == "pending"
    await runtime.async_refresh(background=True)
    assert client.devices_details.await_count == 2
    assert runtime._readback_timer is None


@pytest.mark.parametrize(
    "failure",
    [
        Unauthorized(),
        aiohttp.ClientResponseError(None, (), status=403),
        aiohttp.ClientResponseError(None, (), status=404),
        aiohttp.ClientSSLError(None, OSError()),
        aiohttp.ServerFingerprintMismatch(b"a", b"b", "example", 443),
        TimeoutError(),
    ],
)
async def test_export_poll_rejects_denied_or_expired_cache(runtime, failure):
    await runtime.async_refresh()
    if isinstance(failure, TimeoutError):
        runtime._readback_deadline = 0
    runtime.coordinator.client.devices_details.side_effect = failure
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime.snapshot is None
    assert runtime._readback_timer is None


async def test_export_poll_recovery_and_stop_cancel_expiry(runtime):
    client = runtime.coordinator.client
    await runtime.async_refresh()
    for stop in (False, True):
        runtime._retry_at = 0
        client.devices_details.side_effect = ConnectionError()
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh(background=True)
        timer = runtime._readback_timer
        if stop:
            runtime.stop()
            assert runtime.snapshot is None
            assert not runtime.attributes()["gateway_identity_verified"]
        else:
            client.devices_details.side_effect = None
            result = await runtime.async_refresh()
            assert result["readback_stale"] is False
            assert result["gateway_identity_verified"] is True
        assert timer.cancelled()


async def test_dispatched_retry_expires_prewrite_readback(runtime):
    client = runtime.coordinator.client
    client.async_set_export_limit.side_effect = _export_write_failure(
        aiohttp.ClientResponseError(
            None, (), status=503, headers={"Retry-After": "900"}
        )
    )
    result = await runtime.async_apply(0, confirm=True)
    assert result["readback_stale"] and not result["gateway_identity_verified"]
    assert result["request_status"] == "unconfirmed"
    assert runtime._readback_timer.when() == runtime._readback_deadline
    runtime._expire_readback()
    await runtime.async_refresh(background=True)
    assert runtime.snapshot is None
    client.async_get_export_limit_settings.assert_awaited_once()
    client.async_set_export_limit.assert_awaited_once()


async def test_explicit_success_during_provider_cooldown_is_fresh_but_bounded(runtime):
    client = runtime.coordinator.client
    await runtime.async_refresh()
    client.async_get_export_limit_settings.side_effect = aiohttp.ClientResponseError(
        None, (), status=503, headers={"Retry-After": "900"}
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    old = runtime._readback_timer
    client.async_get_export_limit_settings.side_effect = None
    result = await runtime.async_refresh()
    assert old.cancelled()
    assert not result["readback_stale"] and result["gateway_identity_verified"]
    assert runtime._readback_timer.when() == runtime._readback_deadline
    assert runtime._poll_delay() > 600
    runtime._expire_readback()
    await runtime.async_refresh(background=True)
    assert runtime.snapshot is None
    assert client.async_get_export_limit_settings.await_count == 3


@pytest.fixture
def enphase_retry_clock(monkeypatch):
    """Advance the observation window without changing Home Assistant's clock."""
    from custom_components.enphase_ev import export_limit_runtime

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        export_limit_runtime,
        "time",
        SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now),
    )
    return clock


@pytest.fixture
def loaded_enphase_export_entry(runtime):
    from homeassistant.config_entries import ConfigEntryState

    entry = runtime.coordinator.config_entry
    previous = entry.state
    object.__setattr__(entry, "state", ConfigEntryState.LOADED)
    yield entry
    object.__setattr__(entry, "state", previous)


@pytest.mark.parametrize("watts", [0, 1500, None])
async def test_export_limit_dropdown_retries_same_request(
    runtime, hass, select_component, enphase_retry_clock, watts
):
    from homeassistant.core import Context
    from custom_components.enphase_ev.select import ExportLimitSelect
    from custom_components.enphase_ev.sensor_control_updates import (
        EnphaseDeviceUpdateStatusSensor,
    )

    coord = runtime.coordinator
    coord.async_add_listener = MagicMock(return_value=lambda: None)
    coord.inventory_view = SimpleNamespace(type_identifier=lambda key: key)
    coord.control_updates = SimpleNamespace(attributes=dict)
    coord.grid_profile_runtime = SimpleNamespace(pending_profile_id=None)
    status = EnphaseDeviceUpdateStatusSensor(coord, "envoy")
    entry = coord.config_entry
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_EXPORT_LIMIT_DEFAULT_WATTS: watts or 0}
    )
    _, fields = _zero_slew_form(runtime, enabled=watts is None)
    original = await runtime.async_apply(watts, confirm=True)
    entity = ExportLimitSelect(coord)
    entity.entity_id = "select.export_limit_retry"
    select_component._platforms["select"].config_entry = entry
    await select_component.async_add_entities([entity])
    user = await hass.auth.async_create_user("Gateway operator")
    target = "disable_limit" if watts is None else "enable_limit"
    previous = "enable_limit" if watts is None else "disable_limit"

    async def choose(option=target, *, context=None):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity.entity_id, "option": option},
            blocking=True,
            context=context or Context(user_id=user.id),
        )

    enphase_retry_clock.now += 599
    with pytest.raises(ServiceValidationError):
        await choose()
    enphase_retry_clock.now += 1
    await runtime.async_refresh()
    assert status.native_value == "unconfirmed"
    async with runtime._lock:
        with pytest.raises(ServiceValidationError):
            await asyncio.wait_for(choose(), timeout=2)
    assert hass.states.get(entity.entity_id).state == previous
    for context in (Context(), Context(user_id=user.id, parent_id="automation")):
        with pytest.raises(ServiceValidationError):
            await choose(context=context)
    with pytest.raises(ServiceValidationError):
        await choose(previous)
    if watts is not None:
        saved = dict(entry.options)
        for key, value in (
            (OPT_EXPORT_LIMIT_DEFAULT_WATTS, 1200),
            (OPT_EXPORT_LIMIT_SLEW_RATE, 80),
        ):
            hass.config_entries.async_update_entry(entry, options={**saved, key: value})
            with pytest.raises(ServiceValidationError):
                await choose()
        hass.config_entries.async_update_entry(entry, options=saved)
    coord.client.async_set_export_limit.assert_awaited_once()

    coord.client.async_get_export_limit_settings.side_effect = (
        aiohttp.ClientResponseError(
            None, (), status=429, headers={"Retry-After": "1200"}
        )
    )
    with pytest.raises(ServiceValidationError):
        await choose()
    assert not entity.available
    coord.client.async_get_export_limit_settings.side_effect = None
    enphase_retry_clock.now += 1199
    # A successful manual refresh restores the dropdown, not write permission.
    await runtime.async_refresh()
    assert entity.available
    with pytest.raises(ServiceValidationError):
        await choose()
    assert status.native_value == "unconfirmed"
    enphase_retry_clock.now += 1
    await choose()
    assert hass.states.get(entity.entity_id).state == target
    assert status.native_value == "pending"
    assert (
        runtime.attributes()["pending_requested_at"] != original["pending_requested_at"]
    )
    assert runtime.attributes()["retry_used"] is True
    with pytest.raises(ServiceValidationError):
        await choose()
    enphase_retry_clock.now += 600
    await runtime.async_refresh()
    assert hass.states.get(entity.entity_id).state == previous
    coord.client.async_get_export_limit_settings.return_value = (
        _confirmed_export_settings(watts)
    )
    await choose()
    assert status.native_value == "idle"
    assert runtime.request_status == "confirmed"
    assert runtime.pending is None
    assert hass.states.get(entity.entity_id).state == target
    assert (
        coord.client.async_set_export_limit.await_args_list
        == [call(fields, watts, 6980, before_write=ANY)] * 2
    )


@pytest.mark.parametrize("watts", [0, 1500, None])
async def test_explicit_retry_through_admin_action(
    runtime, hass, enphase_retry_clock, watts, loaded_enphase_export_entry
):
    from custom_components.enphase_ev.services import async_setup_services

    _, fields = _zero_slew_form(runtime, enabled=watts is None)
    entry = loaded_enphase_export_entry
    async_setup_services(hass)
    client = runtime.coordinator.client
    original = await runtime.async_apply(watts, confirm=True)
    assert original["retry_used"] is False
    enphase_retry_clock.now += 600
    refreshed = await runtime.async_refresh()
    assert refreshed["request_status"] == "unconfirmed"
    client.async_set_export_limit.assert_awaited_once()

    async def retry(timestamp):
        return await hass.services.async_call(
            DOMAIN,
            "disable_export_limit" if watts is None else "set_export_limit",
            {
                "config_entry_id": entry.entry_id,
                "retry_pending_at": timestamp,
                "expected_gateway": original["gateway_identity"],
                **({"limit_watts": watts} if watts is not None else {}),
            },
            blocking=True,
            return_response=True,
        )

    timestamp = original["pending_requested_at"]
    for attempts in (2, 3, 4):
        results = await asyncio.gather(
            retry(timestamp), retry(timestamp), return_exceptions=True
        )
        assert sum(isinstance(r, ServiceValidationError) for r in results) == 1
        response = next(r for r in results if isinstance(r, dict))
        assert response["request_status"] == "pending"
        assert response["pending_requested_at"] != timestamp
        assert response["retry_used"] is True
        assert (
            client.async_set_export_limit.await_args_list
            == [call(fields, watts, 6980, before_write=ANY)] * attempts
        )
        enphase_retry_clock.now += 599
        with pytest.raises(ServiceValidationError) as early:
            await retry(response["pending_requested_at"])
        assert early.value.translation_key == "export_limit_pending"
        enphase_retry_clock.now += 1
        with pytest.raises(ServiceValidationError) as stale:
            await retry(timestamp)
        assert stale.value.translation_key == "export_limit_changed"
        timestamp = response["pending_requested_at"]

    client.async_get_export_limit_settings.return_value = _confirmed_export_settings(
        watts
    )
    confirmed = await retry(timestamp)
    assert confirmed["request_status"] == "confirmed"
    assert confirmed["pending"] is False
    assert confirmed["retry_used"] is False
    with pytest.raises(ServiceValidationError):
        await retry(timestamp)
    assert client.async_set_export_limit.await_count == 4


async def test_retry_requires_exact_expired_request(runtime, enphase_retry_clock):
    client = runtime.coordinator.client
    original = await runtime.async_apply(0, confirm=True)
    timestamp = original["pending_requested_at"]
    enphase_retry_clock.now += 599
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True, retry_pending_at=timestamp)
    enphase_retry_clock.now += 1
    for kwargs in (
        {},
        {"from_select": True},
        {"retry_pending_at": "stale"},
        {"retry_pending_at": timestamp, "slew_rate": 12},
        {"retry_pending_at": timestamp, "expected_gateway": "a" * 64},
    ):
        with pytest.raises(ServiceValidationError):
            await runtime.async_apply(0, confirm=True, **kwargs)
    for watts in (None, 1):
        with pytest.raises(ServiceValidationError):
            await runtime.async_apply(watts, confirm=True, retry_pending_at=timestamp)
    client.async_get_export_limit_settings.side_effect = TimeoutError()
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True, retry_pending_at=timestamp)
    client.async_get_export_limit_settings.side_effect = None
    _zero_slew_form(runtime)
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True, retry_pending_at=timestamp)
    assert runtime.attributes()["pending_requested_at"] == timestamp
    client.async_set_export_limit.assert_awaited_once()
    runtime._store.async_save.assert_awaited_once()


async def _expired_zero_export(runtime, enphase_retry_clock):
    original = await runtime.async_apply(0, confirm=True)
    enphase_retry_clock.now += 600
    return original


async def test_retry_late_confirmation_avoids_second_submission(
    runtime, enphase_retry_clock
):
    client = runtime.coordinator.client
    original = await _expired_zero_export(runtime, enphase_retry_clock)
    client.async_get_export_limit_settings.return_value = payload(free_limit_value=0)
    result = await runtime.async_apply(
        0, confirm=True, retry_pending_at=original["pending_requested_at"]
    )
    assert result["request_status"] == "confirmed"
    client.async_get_export_limit_form.assert_awaited_once()
    client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("error", [OSError(), asyncio.CancelledError()])
async def test_retry_reservation_failure_keeps_original(
    runtime, enphase_retry_clock, error
):
    original = await _expired_zero_export(runtime, enphase_retry_clock)
    runtime._store.async_save.side_effect = error
    with pytest.raises(
        asyncio.CancelledError
        if isinstance(error, asyncio.CancelledError)
        else ServiceValidationError
    ):
        await runtime.async_apply(
            0, confirm=True, retry_pending_at=original["pending_requested_at"]
        )
    assert (
        runtime.attributes()["pending_requested_at"] == original["pending_requested_at"]
    )
    assert runtime._store.async_save.await_count == 2
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "1200"}])
async def test_rejected_retry_preserves_uncertain_original_across_reload(
    runtime, enphase_retry_clock, headers
):
    coord = runtime.coordinator
    client = coord.client
    with patch.object(ExportLimitRuntime, "_schedule"):
        first = ExportLimitRuntime(coord)
        original = await first.async_apply(0, confirm=True)
        first.stop()
        enphase_retry_clock.now += 601
        second = ExportLimitRuntime(coord)
        submit = client.async_set_export_limit.side_effect
        client.async_set_export_limit.side_effect = _export_write_failure(
            aiohttp.ClientResponseError(None, (), status=422, headers=headers)
        )
        with pytest.raises(ServiceValidationError):
            await second.async_apply(
                0, confirm=True, retry_pending_at=original["pending_requested_at"]
            )
        assert second.request_status == "unconfirmed"
        second.stop()
        restored = ExportLimitRuntime(coord)
        enphase_retry_clock.now += 601
        result = await restored.async_refresh()
        assert result["retry_used"] is True
        assert result["requested_watts"] == 0
        client.async_set_export_limit.side_effect = submit
        timestamp = result["pending_requested_at"]
        if headers:
            assert result["last_successful_readback"] is None
            with pytest.raises(ServiceValidationError):
                await restored.async_apply(0, confirm=True, retry_pending_at=timestamp)
            enphase_retry_clock.now += 600
        with pytest.raises(ServiceValidationError):
            await restored.async_apply(None, confirm=True)
        assert client.async_set_export_limit.await_count == 2
        retried = await restored.async_apply(
            0, confirm=True, retry_pending_at=timestamp
        )
        assert retried["pending_requested_at"] != timestamp
        assert client.async_set_export_limit.await_count == 3
        client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=0
        )
        assert (await restored.async_refresh())["request_status"] == "confirmed"
        restored.stop()


async def test_retry_honors_provider_backoff_and_preserves_explicit_slew(
    runtime, enphase_retry_clock
):
    client = runtime.coordinator.client
    original = await runtime.async_apply(0, confirm=True, slew_rate=1234)
    timestamp = original["pending_requested_at"]
    client.async_get_export_limit_settings.side_effect = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "1200"}
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    client.async_get_export_limit_settings.side_effect = None
    enphase_retry_clock.now += 601
    reads = client.async_get_export_limit_settings.await_count
    with pytest.raises(ServiceValidationError) as waiting:
        await runtime.async_apply(
            0, confirm=True, slew_rate=1234, retry_pending_at=timestamp
        )
    assert waiting.value.translation_key == "export_limit_pending"
    assert client.async_get_export_limit_settings.await_count == reads
    enphase_retry_clock.now += 600
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True, retry_pending_at=timestamp)
    client.async_set_export_limit.assert_awaited_once()
    await runtime.async_apply(
        0, confirm=True, slew_rate=1234, retry_pending_at=timestamp
    )
    client.async_set_export_limit.assert_awaited_with(
        parse_form(form(), "123"), 0, 1234, before_write=ANY
    )


async def test_retry_rechecks_gateway_after_durable_reservation(
    runtime, enphase_retry_clock
):
    client = runtime.coordinator.client
    original = await _expired_zero_export(runtime, enphase_retry_clock)
    client.devices_details.side_effect = [
        client.devices_details.return_value,
        {"envoys": [{"id": 999, "serial_number": "replacement-envoy"}]},
    ]
    with pytest.raises(ServiceValidationError) as changed:
        await runtime.async_apply(
            0, confirm=True, retry_pending_at=original["pending_requested_at"]
        )
    assert changed.value.translation_key == "export_limit_changed"
    assert runtime.attributes()["retry_used"] is True
    assert runtime.request_status == "unconfirmed"
    assert runtime._store.async_save.await_args.args[0]["pending"] == runtime.pending
    client.async_set_export_limit.assert_awaited_once()


async def test_retry_second_read_confirms_zero_slew_form(runtime, enphase_retry_clock):
    settings, _ = _zero_slew_form(runtime)
    original = await _expired_zero_export(runtime, enphase_retry_clock)
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.side_effect = [
        settings,
        _confirmed_export_settings(0),
    ]
    result = await runtime.async_apply(
        0, confirm=True, retry_pending_at=original["pending_requested_at"]
    )
    assert result["request_status"] == "confirmed"
    assert result["confirmed_watts"] == 0
    assert result["pending"] is False
    client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize(
    "mismatch", [{"expected_gateway": "f" * 64}, {"slew_rate": 100}]
)
async def test_retry_rejects_wrong_target_even_with_late_confirmation(
    runtime, enphase_retry_clock, mismatch
):
    original = await _expired_zero_export(runtime, enphase_retry_clock)
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.return_value = payload(free_limit_value=0)
    with pytest.raises(ServiceValidationError) as changed:
        await runtime.async_apply(
            0,
            confirm=True,
            retry_pending_at=original["pending_requested_at"],
            **mismatch,
        )
    assert changed.value.translation_key == "export_limit_changed"
    assert (await runtime.async_refresh())["request_status"] == "confirmed"
    client.async_set_export_limit.assert_awaited_once()


async def _cancel_during_export_save(current, operation, *, skip=0):
    entered, release = asyncio.Event(), asyncio.Event()
    write_data = current._store._async_write_data

    async def slow_write(data):
        nonlocal skip
        if skip:
            skip -= 1
        else:
            entered.set()
            await release.wait()
        await write_data(data)

    with patch.object(current._store, "_async_write_data", side_effect=slow_write):
        task = asyncio.create_task(operation)
        try:
            await asyncio.wait_for(entered.wait(), 2)
        finally:
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task


async def test_cancelled_retry_save_keeps_reservation_and_ignored_repair(
    runtime, hass, enphase_retry_clock
):
    from homeassistant.helpers import issue_registry as ir

    coord = runtime.coordinator
    current = ExportLimitRuntime(coord)
    issue_id = f"export_limit_pending_{coord.config_entry.entry_id}"
    registry = ir.async_get(hass)
    with patch.object(ExportLimitRuntime, "_schedule"):
        original = await _expired_zero_export(current, enphase_retry_clock)
        await current.async_refresh()
        ir.async_ignore_issue(hass, DOMAIN, issue_id, True)
        ignored = registry.async_get_issue(DOMAIN, issue_id).dismissed_version
        assert ignored is not None
        await _cancel_during_export_save(
            current,
            current.async_apply(
                0, confirm=True, retry_pending_at=original["pending_requested_at"]
            ),
        )
        assert current.attributes()["retry_used"] is True
        assert current.request_status == "unconfirmed"
        assert current.pending == (await current._store.async_load())["pending"]
        assert registry.async_get_issue(DOMAIN, issue_id).dismissed_version == ignored
        with pytest.raises(ServiceValidationError):
            await current.async_apply(
                0, confirm=True, retry_pending_at=original["pending_requested_at"]
            )
        current.stop()
        restored = ExportLimitRuntime(coord)
        assert (await restored.async_refresh())["retry_used"] is True
        assert registry.async_get_issue(DOMAIN, issue_id).dismissed_version == ignored
        coord.client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=0
        )
        await restored.async_refresh()
        assert registry.async_get_issue(DOMAIN, issue_id) is None
        restored.stop()
    coord.client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("fail_save", [False, True])
@pytest.mark.parametrize("stage", ["settings", "form", "post_write", "cancelled_form"])
async def test_retry_read_cooldown_survives_reload(
    runtime, enphase_retry_clock, stage, fail_save, caplog
):
    """A provider deadline survives reload even when its first save fails."""
    coord = runtime.coordinator
    client = coord.client
    throttle = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "1200"}
    )
    with patch.object(ExportLimitRuntime, "_schedule"):
        current = ExportLimitRuntime(coord)
        save = current._store.async_save

        async def save_with_failure(data):
            if fail_save and "read_retry_at_utc" in data["pending"]:
                raise OSError("storage unavailable")
            await save(data)

        with patch.object(current._store, "async_save", side_effect=save_with_failure):
            if stage == "post_write":
                throttled_at = enphase_retry_clock.now
                client.async_get_export_limit_settings.side_effect = [
                    payload(),
                    throttle,
                ]
            original = await _expired_zero_export(current, enphase_retry_clock)
            timestamp = original["pending_requested_at"]
            if stage != "post_write":
                throttled_at = enphase_retry_clock.now
                read = (
                    client.async_get_export_limit_settings
                    if stage == "settings"
                    else client.async_get_export_limit_form
                )
                expected_error = ServiceValidationError
                if stage == "cancelled_form":

                    async def cancel_probe():
                        raise asyncio.CancelledError from throttle

                    read.side_effect = cancel_probe
                    expected_error = asyncio.CancelledError
                else:
                    read.side_effect = throttle
                with pytest.raises(expected_error):
                    await current.async_apply(
                        0, confirm=True, retry_pending_at=timestamp
                    )
                read.side_effect = None
            client.async_get_export_limit_settings.side_effect = None
        deadline = throttled_at + 1200
        saved = (await current._store.async_load())["pending"]
        assert saved.get("read_retry_at_utc") == (None if fail_save else deadline)
        assert (
            "Could not save the Export Limit retry deadline" in caplog.text
        ) == fail_save
        current.stop()
        restored = ExportLimitRuntime(coord)
        enphase_retry_clock.now = deadline - 1
        reads = client.async_get_export_limit_settings.await_count
        with pytest.raises(ServiceValidationError) as waiting:
            await restored.async_apply(0, confirm=True, retry_pending_at=timestamp)
        assert waiting.value.translation_key == "export_limit_pending"
        attrs = await restored.async_refresh(background=True)
        assert attrs["read_error"] == {"stage": "provider", "reason": "retry_after"}
        assert datetime.fromisoformat(attrs["next_retry_at"]).timestamp() == deadline
        assert client.async_get_export_limit_settings.await_count == reads
        assert (await restored._store.async_load())["pending"][
            "read_retry_at_utc"
        ] == deadline
        client.async_set_export_limit.assert_awaited_once()
        assert (await restored.async_refresh())[
            "last_successful_readback"
        ] == enphase_retry_clock.now
        enphase_retry_clock.now = deadline
        result = await restored.async_apply(0, confirm=True, retry_pending_at=timestamp)
        assert result["retry_used"] is True
        assert client.async_set_export_limit.await_count == 2
        restored.stop()


@pytest.mark.parametrize("failure", ["cancel", "storage"])
async def test_confirmed_retry_cannot_replay_after_interrupted_clear(
    runtime, enphase_retry_clock, failure
):
    coord = runtime.coordinator
    with patch.object(ExportLimitRuntime, "_schedule"):
        current = ExportLimitRuntime(coord)
        original = await _expired_zero_export(current, enphase_retry_clock)
        coord.client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=0
        )

        async def retry():
            return await current.async_apply(
                0, confirm=True, retry_pending_at=original["pending_requested_at"]
            )

        if failure == "cancel":
            await _cancel_during_export_save(current, retry())
            assert current.pending is None
            assert current.request_status == "confirmed"
        else:
            with patch.object(current._store, "async_save", side_effect=OSError()):
                with pytest.raises(ServiceValidationError):
                    await retry()
            current.stop()
            current = ExportLimitRuntime(coord)
        coord.client.async_get_export_limit_settings.return_value = payload()
        with pytest.raises(ServiceValidationError) as changed:
            await retry()
        assert changed.value.translation_key == "export_limit_changed"
        assert current.pending is None
        assert await current._store.async_load() == {"pending": None}
        current.stop()
    coord.client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("auth", [True, False])
async def test_retry_cancellation_during_cooldown_save(
    runtime, enphase_retry_clock, auth
):
    from custom_components.enphase_ev.api_client.errors import ActivationSessionExpired

    coord = runtime.coordinator
    with (
        patch.object(ExportLimitRuntime, "_schedule"),
        patch.object(type(coord.config_entry), "async_start_reauth") as reauth,
    ):
        current = ExportLimitRuntime(coord)
        error = aiohttp.ClientResponseError(
            None, (), status=401 if auth else 429, headers={"Retry-After": "1200"}
        )
        if auth:
            original = await _expired_zero_export(current, enphase_retry_clock)
            expired = ActivationSessionExpired("expired")
            expired.__cause__ = error
            coord.client.async_get_export_limit_form.side_effect = expired
            operation = current.async_apply(
                0, confirm=True, retry_pending_at=original["pending_requested_at"]
            )
        else:
            coord.client.async_get_export_limit_settings.side_effect = [
                payload(),
                error,
            ]
            operation = current.async_apply(0, confirm=True)
        await _cancel_during_export_save(current, operation, skip=0 if auth else 1)
        assert current.request_status == "unconfirmed"
        assert current.snapshot is None
        assert (await current._store.async_load())["pending"][
            "read_retry_at_utc"
        ] == enphase_retry_clock.now + 1200
        assert reauth.call_count == int(auth)
        current.stop()
    coord.client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("status", [200, 401, 403, 404, 429])
async def test_retry_inventory_honors_deadline_before_dashboard_fallback(
    runtime, enphase_retry_clock, monkeypatch, loopback_sockets, status
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from custom_components.enphase_ev.api_client import dashboard_surface

    client = runtime.coordinator.client
    original = await _expired_zero_export(runtime, enphase_retry_clock)
    paths = []
    release = asyncio.Event()

    async def inventory(request):
        paths.append(request.path)
        if status == 200 or request.path.startswith("/pv/"):
            return web.json_response(
                {"envoys": [{"id": 200, "serial_number": "test-envoy"}]}
            )
        response = web.StreamResponse(status=status, headers={"Retry-After": "1200"})
        await response.prepare(request)
        await release.wait()
        return response

    app = web.Application()
    app.router.add_get("/{path:.*}", inventory)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            dashboard_surface, "BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        http = EnphaseEVClient(session, "123", "token", None)
        # The request deadline can expire before a stalled login probe finishes.
        http._timeout = 0.2
        client.devices_details.side_effect = http.devices_details
        try:
            if status == 200:
                await runtime.async_refresh()
                assert runtime.attributes()["gateway_identity_verified"]
            else:
                with patch.object(
                    type(runtime.coordinator.config_entry), "async_start_reauth"
                ) as reauth:
                    with pytest.raises(ServiceValidationError) as error:
                        await asyncio.wait_for(
                            runtime.async_apply(
                                0,
                                confirm=True,
                                retry_pending_at=original["pending_requested_at"],
                            ),
                            2,
                        )
                    assert retry_after_delay(error.value) == 1200
                    assert reauth.call_count == int(status == 401)
                assert (
                    runtime.pending["read_retry_at_utc"]
                    == enphase_retry_clock.now + 1200
                )
            assert len(paths) == 1
            client.async_set_export_limit.assert_awaited_once()
        finally:
            release.set()


@pytest.mark.parametrize("inventory", [False, True])
@pytest.mark.parametrize(
    ("status", "login"),
    [(429, False), (307, False), (200, False), (200, True), (403, True)],
)
async def test_retry_deadline_blocks_redirect_and_survives_reload(
    runtime,
    enphase_retry_clock,
    monkeypatch,
    loopback_sockets,
    request,
    inventory,
    status,
    login,
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from custom_components.enphase_ev.api_client import (
        dashboard_surface,
        export_limit_surface,
    )

    paths = []

    async def delayed_response(request):
        paths.append(request.path)
        if status == 429:
            current.stop()
        data = (
            {"envoys": [{"id": 200, "serial_number": "test-envoy"}]}
            if inventory
            else payload()
        )
        if login:
            return web.Response(
                status=status,
                content_type="text/html",
                text='<html><form action="/login/login"></form></html>',
                headers={"Retry-After": "1200"},
            )
        if request.path == "/next":
            return web.json_response(data)
        return web.json_response(
            data, status=status, headers={"Retry-After": "1200", "Location": "/next"}
        )

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", delayed_response)
    coord = runtime.coordinator
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        surface = dashboard_surface if inventory else export_limit_surface
        monkeypatch.setattr(surface, "BASE_URL", str(server.make_url("/")).rstrip("/"))
        http = EnphaseEVClient(session, "123", "token", None)
        with patch.object(ExportLimitRuntime, "_schedule"):
            current = ExportLimitRuntime(coord)
            request.addfinalizer(current.stop)
            original = await _expired_zero_export(current, enphase_retry_clock)
            timestamp = original["pending_requested_at"]
            if inventory:
                coord.client.devices_details.side_effect = http.devices_details
            else:
                coord.client.async_get_export_limit_settings.side_effect = (
                    http.async_get_export_limit_settings
                )
            with (
                patch.object(type(coord.config_entry), "async_start_reauth") as reauth,
                pytest.raises(
                    asyncio.CancelledError if status == 429 else ServiceValidationError
                ) as error,
            ):
                await asyncio.wait_for(
                    current.async_apply(0, confirm=True, retry_pending_at=timestamp), 2
                )
            assert reauth.call_count == int(login)
            if login:
                assert error.value.translation_key == "export_limit_session_expired"
            assert len(paths) == 1
            current.stop()
            restored = ExportLimitRuntime(coord)
            request.addfinalizer(restored.stop)
            with pytest.raises(ServiceValidationError) as blocked:
                await restored.async_apply(0, confirm=True, retry_pending_at=timestamp)
            assert blocked.value.translation_key == "export_limit_pending"
            assert (
                restored.pending["read_retry_at_utc"] == enphase_retry_clock.now + 1200
            )
            assert restored.attributes()["retry_used"] is False
    coord.client.async_set_export_limit.assert_awaited_once()


async def test_prolonged_unconfirmed_observation_never_replays_write(
    runtime, enphase_retry_clock
):
    _zero_slew_form(runtime, enabled=False)
    original = await runtime.async_apply(0, confirm=True)
    assert not original["prolonged_unconfirmed"]
    enphase_retry_clock.now += 1799
    assert not (await runtime.async_refresh())["prolonged_unconfirmed"]
    enphase_retry_clock.now += 1
    assert runtime.attributes()["prolonged_unconfirmed"]
    runtime.coordinator.client.async_set_export_limit.assert_awaited_once()


async def test_prolonged_unconfirmed_published_during_provider_cooldown(
    runtime, enphase_retry_clock
):
    _zero_slew_form(runtime, enabled=False)
    await runtime.async_apply(0, confirm=True)
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.side_effect = aiohttp.ClientResponseError(
        None, (), status=429, headers={"Retry-After": "7200"}
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    client.async_get_export_limit_settings.reset_mock()
    assert runtime._poll_delay() == 600
    enphase_retry_clock.now += 600
    attrs = await runtime.async_refresh(background=True)
    assert attrs["request_status"] == "unconfirmed"
    assert not attrs["prolonged_unconfirmed"]
    assert runtime._poll_delay() == 1200
    listener = Mock()
    runtime.async_add_listener(listener)
    enphase_retry_clock.now += 1200
    attrs = await runtime.async_refresh(background=True)
    assert attrs["prolonged_unconfirmed"]
    listener.assert_called_once()
    assert runtime._poll_delay() == 5400
    client.async_get_export_limit_settings.assert_not_awaited()
    client.async_set_export_limit.assert_awaited_once()


async def test_activation_config_zero_export(runtime):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    client = runtime.coordinator.client
    settings = SiteLimit("test-envoy", True, True, 0.0, 0.0)
    client.async_get_export_limit_settings.return_value = settings
    result = await runtime.async_refresh()
    assert result["confirmed_watts"] == 0
    assert result["slew_rate"] == 0
    assert runtime.snapshot.state == "zero_export"
    assert result["gateway_identity_verified"]
    assert result["readback_source"] == "site_config"
    client.devices_details.return_value["envoys"][0]["serial_number"] = "other"
    assert not (await runtime.async_refresh())["gateway_identity_verified"]
    assert runtime.snapshot is None


def activation_payload():
    return {
        "pel_settings_config": {
            "data": {
                "enable": True,
                "enable_dynamic_limiting": False,
                "export_limit": True,
                "limit_value_W": 0,
                "slew_rate": 0.0,
            }
        },
        "site_pel_settings_config": {
            "data": {
                "gateway_settings": [
                    {"envoy_serial_num": "test-envoy", "pel_settings": {"PEL": False}}
                ]
            }
        },
    }


@pytest.mark.parametrize(
    "change",
    [
        {"enable": 1},
        {"enable_dynamic_limiting": True},
        {"export_limit": False},
        {"export_limit": 1},
        {"limit_value_W": False},
        {"limit_value_W": -1},
        {"limit_value_W": 1.2},
        {"slew_rate": False},
        {"slew_rate": float("nan")},
    ],
)
def test_activation_config_invalid(change):
    from custom_components.enphase_ev.api_client.export_limit_surface import (
        parse_site_limit,
        OptionalEndpointUnavailable,
    )

    data = activation_payload()
    data["pel_settings_config"]["data"].update(change)
    with pytest.raises(OptionalEndpointUnavailable):
        parse_site_limit(data)


@pytest.mark.parametrize("serials", [[], ["a", "b"], [" "], [1]])
def test_activation_config_gateway(serials):
    from custom_components.enphase_ev.api_client.export_limit_surface import (
        parse_site_limit,
        OptionalEndpointUnavailable,
    )

    data = activation_payload()
    data["site_pel_settings_config"]["data"]["gateway_settings"] = [
        {"envoy_serial_num": s} for s in serials
    ]
    with pytest.raises(OptionalEndpointUnavailable):
        parse_site_limit(data)


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "redirect",
        "malformed",
        "token",
        "encoding",
        "auth",
        "retry",
        "throttled",
        "refresh",
        "rejected",
        "deferred",
        "concurrent",
    ],
)
async def test_activation_config_http(monkeypatch, loopback_sockets, case):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from custom_components.enphase_ev.api_client import export_limit_surface as surface

    calls = []

    async def reply(request):
        calls.append(request.path)
        if request.method == "POST":
            return web.Response(
                status=404, headers={"Retry-After": "300"} if case == "retry" else {}
            )
        assert not request.cookies
        if request.path == "/api/v4/oauth2_token":
            assert (
                request.headers["Authorization"]
                == request.headers["enlm-token"]
                == ("manager" if len(calls) == 2 else "renewed")
            )
            if case == "deferred":
                return web.Response(status=401, headers={"Retry-After": "300"})
            if case == "rejected" or (
                case in ("refresh", "concurrent") and len(calls) == 2
            ):
                if case == "concurrent":
                    client._activation_token = "renewed"
                return web.Response(status=401)
            if case == "redirect":
                raise web.HTTPFound("/unexpected")
            if case == "encoding":
                return web.Response(body=bytes([255]))
            return web.Response(text="wrong" if case == "token" else "one.two.three")
        assert request.headers["Authorization"] == "Bearer one.two.three"
        assert "enlm-token" not in request.headers
        assert (
            request.query["include"] == "pel_settings_config,site_pel_settings_config"
        )
        if case == "malformed":
            return web.Response(text="invalid")
        if case == "throttled":
            return web.Response(status=429, headers={"Retry-After": "300"})
        return web.json_response(activation_payload())

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", reply)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        for key in ("BASE_URL", "_ACTIVATION_API"):
            monkeypatch.setattr(surface, key, str(server.make_url("/")).rstrip("/"))
        client = EnphaseEVClient(
            session, "123", "saved", "other=private", cookie_header_session=session
        )
        client._activation_token = "manager"

        async def prepare(*, force, propagate_transient):
            assert propagate_transient
            if force:
                assert client._activation_token == (
                    "renewed" if case == "concurrent" else None
                )
                client._activation_token = "renewed"
            return case != "auth"

        client.async_prepare_activation_auth = AsyncMock(side_effect=prepare)
        if case in ("refresh", "concurrent"):
            assert (await read_settings(client)).enabled
            assert calls.count("/api/v4/oauth2_token") == 2
            client.async_prepare_activation_auth.assert_called_with(
                force=True, propagate_transient=True
            )
        elif case == "rejected":
            with pytest.raises(surface.ActivationSessionExpired):
                await read_settings(client)
            assert client._activation_token is None
            assert calls.count("/api/v4/oauth2_token") == 2
        elif case == "deferred":
            with pytest.raises(aiohttp.ClientResponseError) as error:
                await read_settings(client)
            assert retry_after_delay(error.value) == 300
            client.async_prepare_activation_auth.assert_called_once_with(
                force=False, propagate_transient=True
            )
        elif case == "success":
            assert await read_settings(client) == surface.SiteLimit(
                "test-envoy", True, True, 0, 0
            )
            assert calls == [
                "/service/site-device/api/v1/123/site-device-settings",
                "/api/v4/oauth2_token",
                "/api/v5/systems/123/system_config",
            ]
        elif case in ("redirect", "retry", "throttled"):
            with pytest.raises(aiohttp.ClientResponseError) as error:
                await read_settings(client)
            assert (
                error.value.status
                == {"redirect": 302, "retry": 404, "throttled": 429}[case]
            )
            assert "/unexpected" not in calls
            if case != "redirect":
                assert retry_after_delay(error.value) == 300
        else:
            with pytest.raises(surface.OptionalEndpointUnavailable):
                await read_settings(client)


@pytest.fixture
def enphase_export_limit_retry_settings(runtime, hass):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    entry = runtime.coordinator.config_entry
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.return_value = SiteLimit(
        "test-envoy", True, True, 0, 0
    )
    fields = parse_form(form().replace("6000", "0").replace("5000", "0"), "123")
    client.async_get_export_limit_form.return_value = fields

    def save_rate(rate):
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: rate}
        )

    save_rate(6980)
    return fields, save_rate


async def _prepare_dropdown_retry(runtime, clock, watts):
    """Wait out the original request and mirror the dropdown's rate selection."""
    original = await runtime.async_apply(watts, confirm=True)
    clock.now += 601

    async def retry():
        return await runtime.async_apply(
            watts,
            confirm=True,
            from_select=True,
            slew_rate=6980 if watts is not None else None,
            retry_pending_at=original["pending_requested_at"],
        )

    return retry


@pytest.mark.parametrize("watts", [None, 2000])
@pytest.mark.parametrize("stage", ["before", "form", "dispatch"])
async def test_site_retry_rechecks_default(
    runtime, enphase_export_limit_retry_settings, enphase_retry_clock, watts, stage
):
    fields, save_rate = enphase_export_limit_retry_settings
    client = runtime.coordinator.client
    retry = await _prepare_dropdown_retry(runtime, enphase_retry_clock, watts)

    def change_default():
        save_rate(7000)
        return fields

    async def change_before_dispatch(*args, before_write):
        save_rate(7000)
        before_write()
        pytest.fail("Retry dispatched after the saved rate changed")

    if stage == "before":
        save_rate(7000)
    elif stage == "form":
        client.async_get_export_limit_form.side_effect = change_default
    else:
        client.async_set_export_limit.side_effect = change_before_dispatch

    with pytest.raises(ServiceValidationError) as error:
        await retry()
    assert error.value.translation_key == "export_limit_changed"
    assert runtime.request_status == "unconfirmed"
    if stage != "dispatch":
        client.async_set_export_limit.assert_awaited_once()


@pytest.mark.parametrize("watts", [None, 2000])
async def test_site_retry_preserves_target_only_with_matching_reported_rate(
    runtime, enphase_export_limit_retry_settings, enphase_retry_clock, watts
):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    fields, _ = enphase_export_limit_retry_settings
    client = runtime.coordinator.client
    retry = await _prepare_dropdown_retry(runtime, enphase_retry_clock, watts)
    client.async_get_export_limit_settings.return_value = SiteLimit(
        "test-envoy", True, True, 0, 6980
    )
    await retry()
    client.async_set_export_limit.assert_awaited_with(
        fields, watts, 6980, before_write=ANY
    )
    client.async_get_export_limit_settings.return_value = SiteLimit(
        "test-envoy", watts is not None, watts is not None, watts or 0, 0
    )
    feedback = await runtime.async_refresh()
    assert feedback["request_status"] == "confirmed"
    assert not feedback["slew_rate_verified"]


@pytest.mark.parametrize(
    "initial_rate, retry_rate, pending",
    [(None, None, False), (6980, 6980, True), (None, 6980, True)],
)
async def test_site_config_disable_retry(
    runtime,
    enphase_export_limit_retry_settings,
    enphase_retry_clock,
    initial_rate,
    retry_rate,
    pending,
):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    fields, _ = enphase_export_limit_retry_settings
    client = runtime.coordinator.client
    original = await runtime.async_apply(None, confirm=True, slew_rate=initial_rate)
    enphase_retry_clock.now += 601
    timestamp = original["pending_requested_at"]
    if initial_rate is not None:
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply(
                None, confirm=True, from_select=True, retry_pending_at=timestamp
            )
        assert error.value.translation_key == "export_limit_changed"
    retry = await runtime.async_apply(
        None,
        confirm=True,
        slew_rate=retry_rate,
        from_select=retry_rate is None,
        retry_pending_at=timestamp,
    )
    assert retry["retry_used"]
    assert (
        client.async_set_export_limit.await_args_list
        == [call(fields, None, 6980, before_write=ANY)] * 2
    )
    client.async_get_export_limit_settings.return_value = SiteLimit(
        "test-envoy", False, False, 0, 0
    )
    feedback = await runtime.async_refresh()
    assert feedback["pending"] is pending
    assert feedback["slew_rate_verified"] is False


@pytest.mark.parametrize("explicit", [True, False])
async def test_activation_config_saved_slew(runtime, hass, explicit):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    client = runtime.coordinator.client
    client.async_get_export_limit_settings.return_value = SiteLimit(
        "test-envoy", True, True, 5000, 0
    )
    client.async_get_export_limit_form.return_value = parse_form(
        form().replace("6000", "0"), "123"
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(None, confirm=True)
    entry = runtime.coordinator.config_entry
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 6000}
    )
    await runtime.async_apply(5000, confirm=True)
    await runtime.async_apply(5000, confirm=True, slew_rate=6000, from_select=True)
    flow = OptionsFlowHandler(entry)
    flow.hass = hass
    flow._export_snapshot = runtime.snapshot
    assert flow._export_requested_slew() == 6000
    client.async_set_export_limit.assert_not_awaited()
    result = await runtime.async_apply(
        None, confirm=True, slew_rate=6600 if explicit else None
    )
    assert result["pending"]
    assert result["reported_slew_rate"] == 0
    assert client.async_set_export_limit.await_args.args[1:] == (
        None,
        6600 if explicit else 6000,
    )
    from custom_components.enphase_ev.api_client.export_limit_surface import (
        parse_site_limit,
    )

    data = activation_payload()
    data["pel_settings_config"]["data"] = {"enable": False}
    client.async_get_export_limit_settings.return_value = parse_site_limit(data)
    feedback = await runtime.async_refresh()
    assert feedback["pending"] is explicit
    assert feedback["reported_slew_rate"] is None
    assert feedback["slew_rate"] == 6000
    assert feedback["slew_rate_source"] == "saved_override"
    assert not feedback["slew_rate_verified"]
    if not explicit:
        assert feedback["request_status"] == "confirmed"
        assert feedback["confirmed_watts"] is None


@pytest.mark.parametrize("watts", [None, 0])
@pytest.mark.parametrize("changed", [False, True, "added"])
async def test_guided_site_target_with_saved_rate(runtime, hass, watts, changed):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    entry = runtime.coordinator.config_entry
    client = runtime.coordinator.client
    client.async_get_export_limit_settings.return_value = SiteLimit(
        "test-envoy", True, True, 5000, 0
    )
    client.async_get_export_limit_form.return_value = parse_form(
        form().replace("6000", "0"), "123"
    )
    if changed != "added":
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 6000}
        )
    flow = OptionsFlowHandler(entry)
    flow.hass = hass
    await flow.async_step_export_limit()
    if watts is None:
        await flow.async_step_export_limit_disable()
    else:
        await flow.async_step_export_limit_set({"limit_watts": watts})
    if changed:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, OPT_EXPORT_LIMIT_SLEW_RATE: 7000}
        )
    result = await flow.async_step_export_limit_confirm({"confirm": True})
    if changed:
        assert result["errors"]["base"] == "export_limit_changed"
        client.async_set_export_limit.assert_not_awaited()
        return
    assert result["step_id"] == "export_limit_submitted"
    assert client.async_set_export_limit.await_args.args[1:] == (watts, 6000)
    client.async_get_export_limit_settings.return_value = SiteLimit(
        "test-envoy", watts is not None, watts is not None, 0, 0
    )
    feedback = await runtime.async_refresh()
    assert feedback["request_status"] == "confirmed"
    assert not feedback["slew_rate_verified"]


@pytest.mark.parametrize("site_config", [False, True])
async def test_export_restart_preserves_only_remaining_display_grace(
    runtime, enphase_retry_clock, site_config
):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    coord = runtime.coordinator
    client = coord.client
    if site_config:
        client.async_get_export_limit_settings.return_value = SiteLimit(
            "test-envoy", True, True, 5000.0, 6000.0
        )
    await runtime.async_refresh()
    runtime.stop()
    enphase_retry_clock.now += 540
    client.devices_details.side_effect = aiohttp.ClientResponseError(
        None, (), status=500
    )
    restored = ExportLimitRuntime(coord)
    coord.export_limit_runtime = restored
    with patch.object(restored, "_schedule"):
        try:
            await restored.async_start()
            attrs = restored.attributes()
            assert restored.snapshot.state == "limited"
            assert attrs["last_successful_readback"] == 1000
            assert attrs["readback_stale"] and not attrs["gateway_identity_verified"]
            assert not restored.write_access_available
            assert attrs["read_error"] == {"stage": "gateway identity", "status": 500}
            assert (
                restored._readback_timer.when() - coord.hass.loop.time()
                == pytest.approx(60, abs=1)
            )
            assert restored._readback_deadline == restored._readback_timer.when()
            assert "test-envoy" not in str(await restored._display_store.async_load())
            client.async_set_export_limit.assert_not_awaited()
            client.devices_details.side_effect = None
            result = await restored.async_refresh()
            assert result["gateway_identity_verified"]
            assert restored.write_access_available
            assert "read_error" not in result and "next_retry_at" not in result
        finally:
            restored.stop()


@pytest.mark.parametrize("site_config", [False, True])
async def test_export_cache_identity_mismatch_discards_display(runtime, site_config):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    await runtime.async_refresh()
    client = runtime.coordinator.client
    if site_config:
        client.async_get_export_limit_settings.return_value = SiteLimit(
            "replacement", True, True, 0.0, 0.0
        )
    else:
        client.async_get_export_limit_settings.return_value["data"]["gateway_settings"][
            0
        ]["device_id"] = "201"
    client.devices_details.side_effect = aiohttp.ClientResponseError(
        None, (), status=500
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime.snapshot is None
    assert await runtime._display_store.async_load() is None


@pytest.mark.parametrize("age", [600, -1, None])
async def test_export_display_rejects_expired_future_or_invalid_cache(
    runtime, enphase_retry_clock, age
):
    await runtime.async_refresh()
    if age is None:
        await runtime._display_store.async_save({"site": "123"})
    else:
        enphase_retry_clock.now += age
    restored = ExportLimitRuntime(runtime.coordinator)
    await restored._load()
    assert restored.snapshot is None
    assert restored.last_readback is None


async def test_export_display_storage_failure_is_optional(runtime, caplog):
    with (
        patch.object(runtime._display_store, "async_load", side_effect=OSError()),
        patch.object(runtime._display_store, "async_save", side_effect=OSError()),
    ):
        attrs = await runtime.async_refresh()
    assert attrs["gateway_identity_verified"]
    assert "Could not load the Export Limit display cache" in caplog.text
    assert "Could not persist the Export Limit display cache" in caplog.text


async def test_export_retry_cap_honors_provider_and_keeps_pending(
    runtime, enphase_retry_clock
):
    await runtime.async_refresh()
    runtime.pending = {"gateway": "200", "started": 1000.0, "watts": 5000, "slew": 6000}
    runtime.request_status = "pending"
    runtime._read_failures = 6
    client = runtime.coordinator.client
    for delay in (300, 900):
        client.devices_details.side_effect = aiohttp.ClientResponseError(
            None, (), status=500, headers={"Retry-After": "900"} if delay == 900 else {}
        )
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh(background=True)
        assert runtime.pending is not None
        assert (
            datetime.fromisoformat(runtime.attributes()["next_retry_at"]).timestamp()
            == enphase_retry_clock.now + delay
        )
        assert runtime._retry_at == enphase_retry_clock.now + delay
        enphase_retry_clock.now += delay
    client.async_set_export_limit.assert_not_awaited()


async def test_rejection_expiry_retains_export_retry_details(runtime):
    await runtime._clear_unsent_intent()
    runtime.coordinator.client.devices_details.side_effect = (
        aiohttp.ClientResponseError(None, (), status=500)
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    retry = runtime.attributes()["next_retry_at"]
    runtime._rejection_timer.cancel()
    runtime._expire_rejection()
    assert not runtime.rejection_visible
    assert runtime.attributes()["next_retry_at"] == retry


def _gateway_status():
    return {
        "envoys": [
            {"envoy_id": 200, "serial_number": "test-envoy", "status": "normal"}
        ],
        "envoy_serial_numbers": ["test-envoy"],
        "provisioned_envoys": [{"envoy_serial_number": "test-envoy"}],
    }


@pytest.mark.parametrize(
    "change",
    [
        {"errors": ["partial"]},
        {"system_id": 321},
        {"site_id": "other"},
        {"envoys": []},
        {"envoys": {}},
        {"envoys": [None]},
        {"envoys": _gateway_status()["envoys"] * 2},
        {"provisioned_envoys": []},
        {"provisioned_envoys": [None]},
        {"provisioned_envoys": [{"envoy_serial_number": "other"}]},
        {
            "provisioned_envoys": [
                {"envoy_serial_number": "test-envoy", "envoy_id": 300}
            ]
        },
        {"envoy_serial_numbers": ["test-envoy", "other"]},
        {"envoy_serial_numbers": ["other"]},
    ],
)
def test_activation_status_requires_one_consistent_gateway(change):
    from custom_components.enphase_ev.api_client.export_limit_surface import (
        parse_gateway_status,
        OptionalEndpointUnavailable,
    )

    with pytest.raises(OptionalEndpointUnavailable):
        parse_gateway_status({**_gateway_status(), **change}, "123")


@pytest.mark.parametrize(
    ("bucket", "change"),
    [
        ("envoys", {"status": "retired"}),
        ("envoys", {"status": "offline"}),
        ("envoys", {"serial_num": "other"}),
        ("envoys", {"serial_number": " "}),
        ("envoys", {"serial_number": None}),
        ("envoys", {"envoy_id": False}),
        ("envoys", {"envoy_id": 0}),
        ("envoys", {"envoy_id": "bad"}),
        *(
            (bucket, flag)
            for bucket in ("envoys", "provisioned_envoys")
            for flag in (
                {"serialNum": "other"},
                {"envoySerialNumber": "other"},
                {"active": False},
                {"retired": True},
                {"is_retired": True},
                {"isRetired": True},
            )
        ),
    ],
)
def test_activation_status_rejects_invalid_gateway(bucket, change):
    from custom_components.enphase_ev.api_client.export_limit_surface import (
        parse_gateway_status,
        OptionalEndpointUnavailable,
    )

    data = _gateway_status()
    data[bucket][0].update(change)
    with pytest.raises(OptionalEndpointUnavailable):
        parse_gateway_status(data, "123")


@pytest.mark.parametrize(
    "mode", ["direct", "site", "throttled", "ambiguous", "conflict"]
)
async def test_activation_status_http_fallback(
    runtime, monkeypatch, loopback_sockets, mode
):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from custom_components.enphase_ev.api_client import (
        dashboard_surface,
        export_limit_surface as surface,
    )

    calls = []
    inventory = (
        "/service/system_dashboard/api_internal/dashboard/sites/123/devices_details"
    )
    settings = "/service/site-device/api/v1/123/site-device-settings"
    exchange = "/api/v4/oauth2_token"
    config = "/api/v5/systems/123/system_config"

    async def reply(request):
        calls.append(request.path)
        if request.path == settings:
            assert request.method == "POST" and await request.json() == {}
            if mode == "site":
                return web.Response(status=404)
            return web.json_response(payload())
        if request.path == inventory:
            assert request.method == "GET"
            return web.Response(status=500)
        assert request.method == "GET" and not request.cookies
        if request.path == "/api/v4/oauth2_token":
            assert (
                request.headers["Authorization"]
                == request.headers["enlm-token"]
                == "manager"
            )
            return web.Response(text="one.two.three")
        assert request.headers["Authorization"] == "Bearer one.two.three"
        assert "enlm-token" not in request.headers
        if request.path == config:
            data = activation_payload()
            data["pel_settings_config"]["data"]["limit_value_W"] = 5000
            return web.json_response(data)
        assert request.path == "/api/gateway/v4/systems/123/status"
        assert dict(request.query) == {
            "exclude": "integrator_gateways,arrays,battery_arrays,enstore_orders",
            "locale": "en",
        }
        if mode == "throttled":
            return web.Response(status=503, headers={"Retry-After": "900"})
        data = _gateway_status()
        if mode == "ambiguous":
            data["envoys"] *= 2
        if mode == "conflict":
            data["envoys"][0]["serialNumber"] = "replacement"
        return web.json_response(data)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", reply)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session,
    ):
        monkeypatch.setattr(
            surface, "_ACTIVATION_API", str(server.make_url("/")).rstrip("/")
        )
        monkeypatch.setattr(dashboard_surface, "BASE_URL", surface._ACTIVATION_API)
        monkeypatch.setattr(surface, "BASE_URL", surface._ACTIVATION_API)
        http = EnphaseEVClient(
            session, "123", "saved", "other=private", cookie_header_session=session
        )
        http._activation_token = "manager"
        http.async_prepare_activation_auth = AsyncMock(return_value=True)
        client = runtime.coordinator.client
        client.devices_details.side_effect = http.devices_details
        client.async_get_export_limit_settings.side_effect = (
            http.async_get_export_limit_settings
        )
        client.async_get_export_limit_gateway.side_effect = (
            http.async_get_export_limit_gateway
        )
        if mode == "conflict":
            with pytest.raises(ServiceValidationError):
                await runtime.async_apply(0, confirm=True)
            assert runtime.snapshot is None and runtime.pending is None
        elif mode in ("throttled", "ambiguous"):
            with pytest.raises(ServiceValidationError) as error:
                await runtime.async_refresh(background=True)
            assert runtime.snapshot is None
            if mode == "throttled":
                assert retry_after_delay(error.value) == 900
                assert runtime._poll_delay() > 890
        else:
            attrs = await runtime.async_refresh(background=True)
            assert attrs["gateway_identity_verified"] and not attrs["readback_stale"]
            assert attrs["confirmed_watts"] == 5000
            assert runtime.snapshot.gateway == "200"
            assert "read_error" not in attrs
            assert "test-envoy" not in str(runtime.diagnostics())
        assert calls == [
            settings,
            *([exchange, config] if mode == "site" else []),
            inventory,
            exchange,
            "/api/gateway/v4/systems/123/status",
        ]
        client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("status", [401, 403, 404, 429, 503])
async def test_export_gateway_fallback_respects_denials_and_deadlines(runtime, status):
    client = runtime.coordinator.client
    client.devices_details.side_effect = aiohttp.ClientResponseError(
        None, (), status=status, headers={"Retry-After": "300"} if status == 503 else {}
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    client.async_get_export_limit_gateway.assert_not_awaited()


@pytest.mark.parametrize("site_config", [False, True])
async def test_activation_status_must_match_settings(runtime, site_config):
    from custom_components.enphase_ev.api_client.export_limit_surface import SiteLimit

    client = runtime.coordinator.client
    client.devices_details.side_effect = aiohttp.ClientResponseError(
        None, (), status=502
    )
    client.async_get_export_limit_gateway.side_effect = None
    client.async_get_export_limit_gateway.return_value = {
        "envoys": [{"id": 201, "serial_number": "different"}]
    }
    if site_config:
        client.async_get_export_limit_settings.return_value = SiteLimit(
            "test-envoy", True, True, 5000.0, 6000.0
        )
    result = await runtime.async_refresh(background=True)
    assert not result["gateway_identity_verified"]
    assert result["read_error"] == {
        "stage": "gateway identity",
        "reason": "unverified_gateway" if site_config else "settings_mismatch",
    }
    assert result["next_retry_at"]
    assert 59 < runtime._poll_delay() <= 66
    assert runtime.snapshot is None
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("change", [None, "serial", "id"])
async def test_activation_status_rechecked_before_export_write(runtime, change):
    client = runtime.coordinator.client
    client.devices_details.side_effect = aiohttp.ClientResponseError(
        None, (), status=503
    )
    gateway = client.devices_details.return_value
    final = {
        "id": 201 if change == "id" else 200,
        "serial_number": "other" if change == "serial" else "test-envoy",
    }
    client.async_get_export_limit_gateway.side_effect = [
        gateway,
        {"envoys": [final]},
        gateway,
    ]
    if change:
        with pytest.raises(ServiceValidationError) as error:
            await runtime.async_apply(0, confirm=True)
        assert error.value.translation_key == "export_limit_changed"
        client.async_set_export_limit.assert_not_awaited()
        assert runtime.pending is None and runtime.snapshot is None
        assert client.async_get_export_limit_gateway.await_count == 2
        assert runtime.attributes()["read_error"]["reason"] == "gateway_changed"
        assert runtime.attributes()["next_retry_at"]
    else:
        assert (await runtime.async_apply(0, confirm=True))["pending"]
        client.async_set_export_limit.assert_awaited_once()
        assert client.async_get_export_limit_gateway.await_count == 3
        client.devices_details.side_effect = None
        client.async_get_export_limit_settings.return_value = payload(
            free_limit_value=0
        )
        result = await runtime.async_refresh()
        assert not result["pending"] and result["confirmed_watts"] == 0
        assert client.async_get_export_limit_gateway.await_count == 3


async def test_invalid_activation_recheck_removes_cached_identity(runtime):
    from custom_components.enphase_ev.api_client.errors import (
        OptionalEndpointUnavailable,
    )

    client = runtime.coordinator.client
    client.devices_details.side_effect = [
        client.devices_details.return_value,
        aiohttp.ClientResponseError(None, (), status=500),
    ]
    client.async_get_export_limit_gateway.side_effect = OptionalEndpointUnavailable(
        "Unverified Activation gateway"
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_apply(0, confirm=True)
    client.async_set_export_limit.assert_not_awaited()
    assert runtime.pending is None
    assert runtime.snapshot is None
    assert await runtime._display_store.async_load() is None
    assert runtime.attributes()["read_error"] == {
        "stage": "gateway identity",
        "reason": "OptionalEndpointUnavailable",
    }
    assert runtime.attributes()["next_retry_at"]


async def test_manual_confirmation_updates_persistent_display(
    runtime, enphase_retry_clock
):
    await runtime.async_refresh(background=True)
    enphase_retry_clock.now += 540
    await runtime.async_refresh()
    enphase_retry_clock.now += 120
    restored = ExportLimitRuntime(runtime.coordinator)
    try:
        await restored._load()
        assert restored.last_readback == 1540
        assert restored.snapshot == runtime.snapshot
        assert restored.attributes()["readback_stale"]
        assert not restored.write_access_available
    finally:
        restored.stop()


async def test_out_of_range_retry_deadline_does_not_stop_export_poll(runtime):
    runtime.coordinator.client.devices_details.side_effect = (
        aiohttp.ClientResponseError(
            None, (), status=503, headers={"Retry-After": "999999999999"}
        )
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime.attributes()["next_retry_at"] is None
    assert runtime._poll_delay() > 999999999990


@pytest.mark.parametrize("retry_after", [None, 10, 900])
async def test_foreground_gateway_error_reports_scheduled_poll(
    runtime, enphase_retry_clock, retry_after
):
    sleeping = asyncio.create_task(runtime._wait_for_poll(60))
    await asyncio.sleep(0)
    runtime._task = sleeping
    try:
        enphase_retry_clock.now += 5
        runtime.coordinator.client.async_get_export_limit_settings.side_effect = (
            aiohttp.ClientResponseError(
                None,
                (),
                status=500,
                headers={"Retry-After": str(retry_after)} if retry_after else {},
            )
        )
        with pytest.raises(ServiceValidationError):
            await runtime.async_refresh()
        retry = datetime.fromisoformat(runtime.attributes()["next_retry_at"])
        assert retry.timestamp() == 1005 + (retry_after or 55)
        if retry_after:
            await asyncio.wait_for(sleeping, timeout=1)
            assert runtime._poll_delay() == retry_after
        else:
            assert not sleeping.done()
    finally:
        runtime._task = None
        sleeping.cancel()
        await asyncio.gather(sleeping, return_exceptions=True)


async def test_manual_failure_caps_long_poll_sleep(runtime, enphase_retry_clock):
    runtime._poll_due = enphase_retry_clock.now + 600
    runtime.coordinator.client.async_get_export_limit_settings.side_effect = (
        TimeoutError()
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh()
    assert runtime._poll_delay() == 300


async def test_post_submit_timeout_reports_next_poll(runtime):
    runtime.coordinator.client.async_get_export_limit_settings.side_effect = [
        payload(),
        TimeoutError(),
    ]
    result = await runtime.async_apply(0, confirm=True)
    assert result["read_error"] == {"stage": "settings", "reason": "TimeoutError"}
    assert result["next_retry_at"]
    assert result["pending"]


async def test_zero_slew_recheck_rejects_changed_serial_on_activation(runtime):
    _zero_slew_form(runtime)
    client = runtime.coordinator.client
    client.devices_details.side_effect = [
        client.devices_details.return_value,
        aiohttp.ClientResponseError(None, (), status=500),
    ]
    client.async_get_export_limit_gateway.side_effect = None
    client.async_get_export_limit_gateway.return_value = {
        "envoys": [{"id": 300, "serial_number": "replacement"}]
    }
    with pytest.raises(ServiceValidationError) as error:
        await runtime.async_apply(0, confirm=True)
    assert error.value.translation_key == "export_limit_changed"
    assert runtime.attributes()["read_error"]["reason"] == "gateway_changed"
    assert runtime.attributes()["next_retry_at"]
    assert runtime.snapshot is None
    assert await runtime._display_store.async_load() is None
    runtime._store.async_save.assert_not_awaited()
    client.async_set_export_limit.assert_not_awaited()


@pytest.mark.parametrize("failure", ["timeout", "server", "denied"])
async def test_cold_activation_bootstrap_respects_display_and_cooldown(
    runtime, failure
):
    await runtime.async_refresh()
    coord = runtime.coordinator
    runtime.stop()
    restored = ExportLimitRuntime(coord)
    client = coord.client
    client.devices_details.side_effect = aiohttp.ClientResponseError(
        None, (), status=500
    )
    async with aiohttp.ClientSession() as session:
        http = EnphaseEVClient(session, "123", "session", None)
        error = (
            TimeoutError()
            if failure == "timeout"
            else aiohttp.ClientResponseError(
                None,
                (),
                status=503 if failure == "server" else 403,
                headers={"Retry-After": "900"} if failure == "server" else {},
            )
        )
        http._text = AsyncMock(side_effect=error)
        client.async_get_export_limit_gateway.side_effect = (
            http.async_get_export_limit_gateway
        )
        with patch.object(restored, "_schedule"):
            try:
                await restored.async_start()
                assert not restored.attributes()["gateway_identity_verified"]
                if failure == "denied":
                    assert restored.snapshot is None
                    assert await restored._display_store.async_load() is None
                else:
                    assert restored.snapshot.state == "limited"
                    assert restored.attributes()["readback_stale"]
                    assert not restored.write_access_available
                    if failure == "server":
                        assert restored._poll_delay() > 890
                        assert restored.attributes()["read_error"]["status"] == 503
                        with pytest.raises(ServiceValidationError) as deferred:
                            await restored.async_refresh()
                        assert retry_after_delay(deferred.value) > 890
                http._text.assert_awaited_once()
            finally:
                restored.stop()


@pytest.mark.parametrize("cached", [True, False])
async def test_activation_retry_after_survives_idle_restart(
    runtime, enphase_retry_clock, cached
):
    coord = runtime.coordinator
    client = coord.client
    if cached:
        await runtime.async_refresh()
    client.devices_details.side_effect = aiohttp.ClientResponseError(
        None, (), status=500
    )
    client.async_get_export_limit_gateway.side_effect = aiohttp.ClientResponseError(
        None, (), status=503, headers={"Retry-After": "900"}
    )
    with pytest.raises(ServiceValidationError):
        await runtime.async_refresh(background=True)
    assert runtime.pending is None
    runtime.stop()
    enphase_retry_clock.now += 120
    restored = ExportLimitRuntime(coord)
    with patch.object(restored, "_schedule"):
        try:
            await restored.async_start()
            assert restored._poll_delay() == 780
            attrs = restored.attributes()
            assert attrs["readback_stale"] is cached
            assert attrs["read_error"]["reason"] == "retry_after"
            assert datetime.fromisoformat(attrs["next_retry_at"]).timestamp() == 1900
            enphase_retry_clock.now += 779
            await restored.async_refresh(background=True)
            client.async_get_export_limit_gateway.assert_awaited_once()
            enphase_retry_clock.now += 1
            client.devices_details.side_effect = None
            result = await restored.async_refresh(background=True)
            assert result["gateway_identity_verified"]
            assert "read_error" not in result
            assert "read_retry_at_utc" not in await restored._display_store.async_load()
        finally:
            restored.stop()
