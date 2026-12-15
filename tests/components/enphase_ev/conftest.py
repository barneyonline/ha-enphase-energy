"""Shared pytest fixtures for the Enphase Energy custom integration."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Callable
from contextlib import ExitStack, asynccontextmanager
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_socket
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from unittest.mock import AsyncMock, patch

try:
    from custom_components.enphase_ev.const import (
        CONF_COOKIE,
        CONF_EAUTH,
        CONF_EMAIL,
        CONF_PASSWORD,
        CONF_REMEMBER_PASSWORD,
        CONF_SCAN_INTERVAL,
        CONF_SERIALS,
        CONF_SESSION_ID,
        CONF_SITE_ID,
        CONF_SITE_NAME,
        CONF_SITE_ONLY,
        CONF_TOKEN_EXPIRES_AT,
        DOMAIN,
    )
except ModuleNotFoundError:  # pragma: no cover - fallback for local test runs
    ROOT = Path(__file__).resolve().parents[3]
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from custom_components.enphase_ev.const import (
        CONF_COOKIE,
        CONF_EAUTH,
        CONF_EMAIL,
        CONF_PASSWORD,
        CONF_REMEMBER_PASSWORD,
        CONF_SCAN_INTERVAL,
        CONF_SERIALS,
        CONF_SESSION_ID,
        CONF_SITE_ID,
        CONF_SITE_NAME,
        CONF_SITE_ONLY,
        CONF_TOKEN_EXPIRES_AT,
        DOMAIN,
    )

from .random_ids import RANDOM_SERIAL, RANDOM_SITE_ID

FIXTURE_DIR = Path(__file__).parent / "fixtures"
_LIFECYCLE_LOGS = pytest.StashKey[logging.Handler]()


@pytest.fixture
async def advance_enphase_loop_time(monkeypatch) -> Callable[[float], None]:
    """Advance asyncio deadlines while allowing the real clock to keep ticking."""
    loop = asyncio.get_running_loop()
    clock = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)

    def advance(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    return advance


@pytest.fixture
async def select_component(hass):
    """Register Home Assistant's real select actions for entity tests."""
    from homeassistant.components import select
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "select", {})
    return hass.data[select.DATA_COMPONENT]


class _LifecycleLogCapture(logging.Handler):
    """Retain unexpected HA lifecycle and malformed transport errors through teardown."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        error = record.exc_info[1] if record.exc_info else None
        if (
            (
                record.name == "homeassistant.helpers.frame"
                and "deprecated" in record.getMessage()
            )
            or (
                record.name == "homeassistant.config_entries"
                and record.getMessage().startswith("Error unloading entry")
            )
            or (
                record.name.startswith(f"custom_components.{DOMAIN}.")
                and isinstance(error, AttributeError)
                and error.name == "request"
                and type(error.obj) is object
            )
        ):
            self.records.append(record)


def _seed_default_type_buckets(coord: Any) -> None:
    """Populate default type buckets for coordinator stubs in tests."""
    setter = getattr(coord, "_set_type_device_buckets", None)
    if not callable(setter):
        inventory_runtime = getattr(coord, "inventory_runtime", None)
        setter = getattr(inventory_runtime, "_set_type_device_buckets", None)
    site_id = str(getattr(coord, "site_id", "site"))
    serials = [str(sn) for sn in (getattr(coord, "serials", set()) or set()) if sn]
    if not callable(setter):
        return
    iqevse_devices = [{"serial_number": sn, "name": f"Charger {sn}"} for sn in serials]
    grouped = {
        "envoy": {
            "type_key": "envoy",
            "type_label": "Gateway",
            "count": 1,
            "devices": [{"serial_number": f"GW-{site_id}", "name": "IQ Gateway"}],
        },
        "encharge": {
            "type_key": "encharge",
            "type_label": "Battery",
            "count": 1,
            "devices": [{"serial_number": f"BAT-{site_id}", "name": "IQ Battery"}],
        },
        "iqevse": {
            "type_key": "iqevse",
            "type_label": "EV Chargers",
            "count": len(iqevse_devices),
            "devices": iqevse_devices,
        },
    }
    if not serials:
        grouped.pop("iqevse")
    setter(grouped, list(grouped))


@pytest.fixture
def charger_auth_entity(hass, config_entry, monkeypatch):
    """Mount one authentication entity and fire its actual scheduled callback."""
    from homeassistant.helpers.entity_component import EntityComponent
    from homeassistant.util import dt as dt_util
    from custom_components.enphase_ev import entity as entity_module, evse_runtime

    now = 1000.0
    scheduled = {}

    def schedule(_hass, delay, callback):
        scheduled[callback] = delay
        return lambda: scheduled.pop(callback)

    def advance(seconds):
        nonlocal now
        (callback,) = scheduled
        assert scheduled.pop(callback) == seconds
        now += seconds
        callback(dt_util.utcnow())
        return now

    @asynccontextmanager
    async def mount(domain, entity, *, age=0):
        nonlocal now
        now += age
        component = EntityComponent(logging.getLogger(__name__), domain, hass)
        component._platforms[domain].config_entry = config_entry
        await component.async_add_entities([entity])
        try:
            yield advance
        finally:
            await component.async_remove_entity(entity.entity_id)
        assert not scheduled

    monkeypatch.setattr(entity_module, "async_call_later", schedule)
    monkeypatch.setattr(evse_runtime, "time", SimpleNamespace(monotonic=lambda: now))
    return mount, now


def seed_charger_auth(
    coord,
    serial: str,
    *,
    app: bool | None,
    observed_at: float,
    rfid: bool | None = None,
) -> None:
    """Seed a confirmed charger authentication response at a monotonic time."""
    coord.evse_runtime.state._auth_settings_cache[serial] = (
        app,
        rfid,
        True,
        rfid is not None,
        observed_at,
    )


def confirm_cached_reload_chargers(coord, *serials: str) -> None:
    """Seed the evidence a successful core refresh publishes for control tests."""
    from datetime import timedelta

    from homeassistant.util import dt as dt_util

    from custom_components.enphase_ev.const import EVSE_STATUS_VALID_UNTIL

    coord.evse_runtime.confirm_reload_status(serials)
    deadline = dt_util.utcnow() + timedelta(minutes=5)
    for serial in serials:
        coord.data.setdefault(serial, {})[EVSE_STATUS_VALID_UNTIL] = deadline


@pytest.fixture
def loopback_sockets():
    """Allow only loopback connections for real HTTP transport regression tests."""
    pytest_socket.enable_socket()
    pytest_socket.socket_allow_hosts(["127.0.0.1"], allow_unix_socket=True)
    try:
        yield
    finally:
        pytest_socket.disable_socket(allow_unix_socket=True)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item) -> None:
    """Capture unexpected lifecycle and transport errors."""
    handler = _LifecycleLogCapture()
    item.stash[_LIFECYCLE_LOGS] = handler
    logging.getLogger().addHandler(handler)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Fail on lifecycle errors and malformed doubles hidden by passing tests."""

    outcome = yield
    report = outcome.get_result()
    if report.when != "teardown":
        return
    handler = item.stash.get(_LIFECYCLE_LOGS, None)
    if handler is None:
        return
    logging.getLogger().removeHandler(handler)
    del item.stash[_LIFECYCLE_LOGS]
    if handler.records:
        detail = (
            "Unexpected integration lifecycle or test transport logs:\n"
            + "\n".join(
                f"{record.levelname} {record.name}: {record.getMessage()}"
                + (f" [{record.exc_info[1]}]" if record.exc_info else "")
                for record in handler.records
            )
        )
        report.outcome = "failed"
        report.longrepr = f"{report.longrepr}\n{detail}" if report.longrepr else detail


@pytest.fixture
def assert_expected_config_entry_unload_error(request):
    """Account for the error Core logs when an intentional unload failure returns."""

    def assert_error(
        entry_title: str, translation_key: str = "async_unload_entry_failed"
    ) -> None:
        handler = request.node.stash[_LIFECYCLE_LOGS]
        message = f"Error unloading entry {entry_title} for {DOMAIN}"
        expected = [
            record
            for record in handler.records
            if record.name == "homeassistant.config_entries"
            and record.getMessage() == message
            and record.exc_info
            and isinstance(record.exc_info[1], ConfigEntryError)
            and record.exc_info[1].translation_key == translation_key
        ]
        (record,) = expected
        handler.records.remove(record)

    return assert_error


@pytest.fixture
def expected_lingering_timers() -> bool:
    """Require test owners to cancel timers instead of the plugin discarding them."""
    return False


@pytest.fixture(autouse=True)
def cleanup_created_coordinators(monkeypatch):
    """Own coordinators created by factories and directly constructed in tests."""
    from custom_components.enphase_ev.coordinator import EnphaseCoordinator

    initialize = EnphaseCoordinator.__init__
    cleanup = EnphaseCoordinator.cleanup_runtime_state
    async_cleanup = EnphaseCoordinator.async_cleanup_runtime_state
    coordinators = []

    @wraps(initialize)
    def initialize_tracked(self, *args, **kwargs):
        initialize(self, *args, **kwargs)
        coordinators.append((self, self.hass))

    monkeypatch.setattr(EnphaseCoordinator, "__init__", initialize_tracked)
    yield
    for coord, hass in reversed(coordinators):
        # Tests may replace a cleanup method to exercise an error branch. The
        # fixture still owns the real resources and must use the real boundary.
        with (
            patch.object(coord, "hass", hass),
            patch.object(coord, "cleanup_runtime_state", cleanup.__get__(coord)),
        ):
            hass.loop.run_until_complete(async_cleanup(coord))


@pytest.fixture
def load_fixture() -> Callable[[str], dict[str, Any]]:
    """Return helper for loading JSON fixtures with anonymised IDs."""

    def _load(name: str) -> dict[str, Any]:
        raw = (FIXTURE_DIR / name).read_text(encoding="utf-8")
        scrubbed = raw.replace("499900000001", RANDOM_SERIAL).replace(
            "7812456", RANDOM_SITE_ID
        )
        return json.loads(scrubbed)

    return _load


@pytest.fixture
def bind_loaded_enphase_entry(config_entry):
    """Bind a test coordinator for services that require a loaded entry."""
    from homeassistant.config_entries import ConfigEntryState
    from custom_components.enphase_ev.runtime_data import EnphaseRuntimeData

    state = config_entry.state
    runtime = getattr(config_entry, "runtime_data", None)

    def bind(coord):
        config_entry.runtime_data = EnphaseRuntimeData(coordinator=coord)
        object.__setattr__(config_entry, "state", ConfigEntryState.LOADED)

    yield bind
    config_entry.runtime_data = runtime
    object.__setattr__(config_entry, "state", state)


@pytest.fixture
def config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Provide a fully-populated config entry added to hass."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SITE_ID: RANDOM_SITE_ID,
            CONF_SITE_NAME: "Garage Site",
            CONF_EMAIL: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_REMEMBER_PASSWORD: True,
            CONF_SERIALS: [RANDOM_SERIAL],
            CONF_SCAN_INTERVAL: 15,
            CONF_COOKIE: "cookie=1",
            CONF_EAUTH: "token123",
            CONF_SESSION_ID: "session-123",
            CONF_TOKEN_EXPIRES_AT: 1_700_000_000,
            CONF_SITE_ONLY: False,
        },
        title="Garage Site",
        unique_id=RANDOM_SITE_ID,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture(autouse=True)
def stub_coordinator_session_history(monkeypatch, request) -> None:
    """Avoid network lookups for session history unless explicitly requested."""
    from custom_components.enphase_ev import coordinator as coord_mod

    if request.node.get_closest_marker(
        "session_history_real"
    ) or request.node.get_closest_marker("no_enphase_session_stubs"):
        return

    async def _fake_sessions(self, sn: str, *, day_local=None):
        return []

    if hasattr(coord_mod.EnphaseCoordinator, "_async_fetch_sessions_today"):
        monkeypatch.setattr(
            coord_mod.EnphaseCoordinator,
            "_async_fetch_sessions_today",
            _fake_sessions,
        )
    else:
        from custom_components.enphase_ev import session_history as sh_mod

        monkeypatch.setattr(
            sh_mod.SessionHistoryManager,
            "_async_fetch_sessions_today",
            _fake_sessions,
        )


@pytest.fixture
def mock_issue_registry(monkeypatch) -> SimpleNamespace:
    """Capture coordinator issue registry calls without touching HA."""
    from homeassistant.helpers import issue_registry as issue_registry_mod

    created: list[tuple[str, str, dict[str, Any]]] = []
    deleted: list[tuple[str, str]] = []

    monkeypatch.setattr(
        issue_registry_mod,
        "async_create_issue",
        lambda hass, domain, issue_id, **kwargs: created.append(
            (domain, issue_id, kwargs)
        ),
        raising=False,
    )
    monkeypatch.setattr(
        issue_registry_mod,
        "async_delete_issue",
        lambda hass, domain, issue_id: deleted.append((domain, issue_id)),
        raising=False,
    )
    return SimpleNamespace(created=created, deleted=deleted)


@pytest.fixture(autouse=True)
def mock_clientsession(monkeypatch, request):
    """Stub out aiohttp client session factory used by the integration."""
    if request.node.get_closest_marker("no_enphase_session_stubs"):
        return None

    session = SimpleNamespace(cookie_jar=SimpleNamespace(filter_cookies=lambda _: {}))

    async def get_session(hass):
        return session

    class StatelessSession:
        closed = False

        def detach(self) -> None:
            self.closed = True

    stateless_session = StatelessSession()
    lifetime_session = StatelessSession()
    create_calls = []

    def create_session(*args, **kwargs):
        create_calls.append((args, kwargs))
        if kwargs.get("cookie_jar") is session.cookie_jar:
            return lifetime_session
        return stateless_session

    monkeypatch.setattr(
        "custom_components.enphase_ev.coordinator.async_get_clientsession",
        lambda *args, **kwargs: session,
        raising=False,
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.config_flow.async_get_clientsession",
        get_session,
        raising=False,
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.options_flow.async_get_clientsession",
        get_session,
        raising=False,
    )
    monkeypatch.setattr(
        "custom_components.enphase_ev.async_create_clientsession",
        create_session,
    )
    return SimpleNamespace(
        shared=session,
        stateless=stateless_session,
        create_calls=create_calls,
    )


@pytest.fixture
def site_retry_clock(monkeypatch) -> SimpleNamespace:
    """Advance site retry deadlines without changing the event loop clock."""
    from custom_components.enphase_ev import (
        cloud_retry,
        coordinator,
        energy,
        inventory_runtime,
        tariff,
    )

    now = SimpleNamespace(value=1000.0)
    timer = SimpleNamespace(monotonic=lambda: now.value)
    for module in (cloud_retry, coordinator, energy, inventory_runtime):
        monkeypatch.setattr(module, "time", timer)
    monkeypatch.setattr(tariff, "monotonic", timer.monotonic)
    return now


@pytest.fixture
def battery_owner_site_settings() -> dict[str, Any]:
    """A battery owner whose site exposes reserve controls."""
    return {
        "data": {
            "hasEncharge": True,
            "showBatteryBackupPercentage": True,
            "userDetails": {"isOwner": True},
        }
    }


@pytest.fixture
def coordinator_factory(hass, mock_clientsession, mock_issue_registry, monkeypatch):
    """Return a factory that builds a patched EnphaseCoordinator instance."""
    from custom_components.enphase_ev import coordinator as coord_mod
    from custom_components.enphase_ev.const import (
        CONF_COOKIE,
        CONF_EAUTH,
        CONF_SCAN_INTERVAL,
        CONF_SERIALS,
        CONF_SITE_ID,
    )
    from custom_components.enphase_ev.coordinator import EnphaseCoordinator

    monkeypatch.setattr(
        coord_mod,
        "async_call_later",
        lambda *_args, **_kwargs: (lambda: None),
    )

    def _factory(
        *,
        config: dict[str, Any] | None = None,
        serials: list[str] | None = None,
        client: Any | None = None,
        data: dict[str, Any] | None = None,
    ) -> EnphaseCoordinator:
        active_serials = [RANDOM_SERIAL] if serials is None else serials
        cfg = (
            config
            if config is not None
            else {
                CONF_SITE_ID: RANDOM_SITE_ID,
                CONF_SERIALS: active_serials,
                CONF_EAUTH: "EAUTH",
                CONF_COOKIE: "COOKIE",
                CONF_SCAN_INTERVAL: 15,
                CONF_SITE_ONLY: False,
            }
        )
        coord = EnphaseCoordinator(hass, cfg)
        # Most legacy coordinator tests exercise Grid Toggle behavior directly.
        # Individual opt-in tests override this to validate the production default.
        coord.serials = set(active_serials)
        coord.data = (
            data
            if data is not None
            else {sn: {"sn": sn, "name": f"Charger {sn}"} for sn in coord.serials}
        )
        _seed_default_type_buckets(coord)
        coord.last_set_amps = getattr(coord, "last_set_amps", {}) or {}
        if client is not None:
            coord.client = client
        else:
            coord.client.system_dashboard_events = AsyncMock(
                return_value={"events": []}
            )
            coord.client.system_dashboard_standing_alarms = AsyncMock(
                return_value={"alarms": []}
            )
        if not hasattr(coord.client, "storm_guard_profile"):
            coord.client.storm_guard_profile = AsyncMock(return_value={"data": {}})
        if not hasattr(coord.client, "storm_guard_alert"):
            coord.client.storm_guard_alert = AsyncMock(
                return_value={"criticalAlertActive": False, "stormAlerts": []}
            )
        if not hasattr(coord.client, "set_storm_guard"):
            coord.client.set_storm_guard = AsyncMock(return_value={"status": "ok"})
        coord.client.pv_system_today = AsyncMock(
            return_value={"stats": [{"heatpump": [0.0]}]}
        )
        if client is None:
            coord.client.battery_site_settings = AsyncMock(
                return_value={
                    "data": {"userDetails": {"isOwner": True, "isInstaller": False}}
                }
            )
        return coord

    return _factory


@pytest.fixture
def grid_profile_coordinator_factory(coordinator_factory):
    """Build a coordinator with the default-off Grid Profile feature enabled."""
    from custom_components.enphase_ev.const import OPT_GRID_PROFILE_CONTROLS_ENABLED

    def create(**kwargs):
        coordinator = coordinator_factory(**kwargs)
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={CONF_SITE_ID: str(coordinator.site_id)},
            options={OPT_GRID_PROFILE_CONTROLS_ENABLED: True},
        )
        entry.add_to_hass(coordinator.hass)
        coordinator.config_entry = entry
        return coordinator

    return create


@pytest.fixture
def setup_integration(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_clientsession,
    mock_issue_registry,
):
    """Return helper to fully set up the integration via HA config entries."""

    async def _setup(
        *,
        client: Any | None = None,
        first_refresh_result: Any = None,
    ) -> dict[str, Any]:
        forward_calls: list[list[str]] = []
        unload_mock = AsyncMock(return_value=True)
        with ExitStack() as stack:
            if client is not None:
                stack.enter_context(
                    patch(
                        "custom_components.enphase_ev.coordinator.EnphaseEVClient",
                        return_value=client,
                    )
                )

            async def _fake_first_refresh(self):
                _seed_default_type_buckets(self)
                return first_refresh_result

            stack.enter_context(
                patch(
                    "custom_components.enphase_ev.coordinator.EnphaseCoordinator.async_config_entry_first_refresh",
                    new=_fake_first_refresh,
                )
            )
            stack.enter_context(
                patch(
                    "custom_components.enphase_ev.discovery_snapshot.DiscoverySnapshotManager.async_restore_state",
                    new=AsyncMock(return_value=None),
                )
            )
            stack.enter_context(
                patch(
                    "custom_components.enphase_ev.refresh_runner.CoordinatorRefreshRunner.async_start_startup_warmup",
                    new=AsyncMock(return_value=None),
                )
            )
            stack.enter_context(
                patch.object(
                    hass.config_entries,
                    "async_forward_entry_setups",
                    AsyncMock(
                        side_effect=lambda entry, platforms: forward_calls.append(
                            list(platforms)
                        )
                    ),
                )
            )
            stack.enter_context(
                patch.object(
                    hass.config_entries,
                    "async_unload_platforms",
                    unload_mock,
                )
            )
            assert await hass.config_entries.async_setup(config_entry.entry_id)
            await hass.async_block_till_done()
        entry_data = getattr(config_entry, "runtime_data", None)
        return {
            "entry_data": entry_data,
            "forwarded": forward_calls,
            "unload_mock": unload_mock,
        }

    return _setup
