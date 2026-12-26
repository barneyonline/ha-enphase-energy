from __future__ import annotations

import base64
import http.client
import importlib.util
import json
from pathlib import Path
import sys
import urllib.error
from unittest.mock import MagicMock

import pytest


@pytest.fixture(scope="module")
def service_status_module():
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "service_status.py"
    spec = importlib.util.spec_from_file_location("service_status", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["service_status"] = module
    spec.loader.exec_module(module)
    return module


def _jwt(payload: dict[str, object]) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode(
        "utf-8"
    )
    return f"header.{encoded.rstrip('=')}.sig"


def test_build_history_samples_prunes_and_dedupes(service_status_module) -> None:
    previous_samples = [
        {
            "checked_at": "2026-01-01T00:00:00Z",
            "status": "Down",
            "checks_failed": 2,
            "failed_check_names": ["auth_login", "charger_status"],
        },
        {
            "checked_at": "2026-03-01T08:00:00Z",
            "status": "Down",
            "checks_failed": 1,
            "failed_check_names": ["charger_status"],
        },
        {
            "checked_at": "2026-03-06T08:00:00Z",
            "status": "Degraded",
            "checks_failed": 1,
            "failed_check_names": ["site_energy"],
        },
    ]
    current_payload = {
        "checked_at": "2026-03-07T08:00:00Z",
        "status": "Fully Operational",
        "summary": {"checks_failed": 0},
        "checks": [],
    }

    samples = service_status_module._build_history_samples(
        previous_samples,
        current_payload,
        retention_days=30,
    )

    assert [sample["checked_at"] for sample in samples] == [
        "2026-03-01T08:00:00Z",
        "2026-03-06T08:00:00Z",
        "2026-03-07T08:00:00Z",
    ]
    assert samples[-1]["status"] == "Fully Operational"
    assert samples[-1]["checks_failed"] == 0


def test_build_incidents_merges_and_splits(service_status_module) -> None:
    samples = [
        {
            "checked_at": "2026-03-01T00:00:00Z",
            "status": "Fully Operational",
            "checks_failed": 0,
            "failed_check_names": [],
        },
        {
            "checked_at": "2026-03-01T01:00:00Z",
            "status": "Degraded",
            "checks_failed": 1,
            "failed_check_names": ["site_energy"],
        },
        {
            "checked_at": "2026-03-01T02:00:00Z",
            "status": "Degraded",
            "checks_failed": 2,
            "failed_check_names": ["auth_settings", "site_energy"],
        },
        {
            "checked_at": "2026-03-01T03:00:00Z",
            "status": "Down",
            "checks_failed": 1,
            "failed_check_names": ["charger_status"],
        },
        {
            "checked_at": "2026-03-01T04:00:00Z",
            "status": "Fully Operational",
            "checks_failed": 0,
            "failed_check_names": [],
        },
    ]

    incidents = service_status_module._build_incidents(samples)

    assert incidents == [
        {
            "status": "Degraded",
            "started_at": "2026-03-01T01:00:00Z",
            "ended_at": "2026-03-01T03:00:00Z",
            "last_seen_at": "2026-03-01T02:00:00Z",
            "duration_minutes": 120,
            "active": False,
            "failed_checks": ["auth_settings", "site_energy"],
        },
        {
            "status": "Down",
            "started_at": "2026-03-01T03:00:00Z",
            "ended_at": "2026-03-01T04:00:00Z",
            "last_seen_at": "2026-03-01T03:00:00Z",
            "duration_minutes": 60,
            "active": False,
            "failed_checks": ["charger_status"],
        },
    ]


def test_build_incidents_splits_same_status_when_samples_are_missing(
    service_status_module,
) -> None:
    samples = [
        {
            "checked_at": "2026-03-01T01:00:00Z",
            "status": "Degraded",
            "checks_failed": 1,
            "failed_check_names": ["site_energy"],
        },
        {
            "checked_at": "2026-03-01T05:00:00Z",
            "status": "Degraded",
            "checks_failed": 1,
            "failed_check_names": ["site_energy"],
        },
    ]

    incidents = service_status_module._build_incidents(samples)

    assert len(incidents) == 2
    assert incidents[0]["started_at"] == "2026-03-01T01:00:00Z"
    assert incidents[0]["ended_at"] is None
    assert incidents[0]["active"] is False
    assert incidents[1]["started_at"] == "2026-03-01T05:00:00Z"
    assert incidents[1]["ended_at"] is None
    assert incidents[1]["active"] is True


def test_load_history_samples_handles_missing_and_corrupt(
    service_status_module, tmp_path: Path
) -> None:
    missing = service_status_module._load_history(str(tmp_path / "missing.json"))
    assert missing == ([], {})

    corrupt_path = tmp_path / "history.json"
    corrupt_path.write_text("{not-json\n", encoding="utf-8")

    corrupt = service_status_module._load_history(str(corrupt_path))
    assert corrupt == ([], {})


def test_render_wiki_page_with_no_incidents(service_status_module, monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    payload = {
        "checked_at": "2026-03-07T08:00:00Z",
        "status": "Fully Operational",
        "summary": {"checks_failed": 0},
        "checks": [],
    }

    content = service_status_module._render_wiki_page(
        payload=payload,
        history_samples=[
            {
                "checked_at": "2026-03-07T08:00:00Z",
                "status": "Fully Operational",
                "checks_failed": 0,
                "failed_check_names": [],
            }
        ],
        incidents=[],
        raw_base_url=service_status_module._default_raw_base_url(),
    )

    assert content.startswith(
        '<img src="images/banners/energy-manager/service-status-history.png" '
        'alt="Service status history" width="100%">\n\n'
    )
    assert "No incidents observed" in content
    assert "```mermaid" in content
    assert (
        "https://raw.githubusercontent.com/barneyonline/ha-energy-manager-for-enphase/"
        "service-status/history.json"
    ) in content
    assert "incidents.json" in content


def test_render_incident_table_marks_active_incidents(service_status_module) -> None:
    content = service_status_module._render_incident_table(
        [
            {
                "status": "Degraded",
                "started_at": "2026-03-07T08:00:00Z",
                "ended_at": None,
                "last_seen_at": "2026-03-07T08:00:00Z",
                "duration_minutes": 0,
                "active": True,
                "failed_checks": ["auth_settings"],
            }
        ]
    )

    assert "Ongoing (last seen 2026-03-07 08:00 UTC)" in content
    assert "Observed at latest check" in content


def test_render_mermaid_timeline_uses_colon_safe_labels(service_status_module) -> None:
    content = service_status_module._render_mermaid_timeline(
        [
            {
                "status": "Degraded",
                "started_at": "2026-03-12T16:50:43Z",
                "duration_minutes": 60,
            }
        ],
        checked_at="2026-03-12T17:50:43Z",
    )

    assert "Degraded 1 (2026-03-12 1650 UTC) :active" in content
    assert "Degraded 1 (2026-03-12 16:50 UTC)" not in content


def test_render_mermaid_timeline_anchors_to_30_day_window(
    service_status_module,
) -> None:
    content = service_status_module._render_mermaid_timeline(
        [
            {
                "status": "Degraded",
                "started_at": "2026-03-12T16:50:43Z",
                "duration_minutes": 60,
            }
        ],
        checked_at="2026-03-18T23:23:31Z",
    )

    assert "Window start :vert, window-start, 2026-02-16T23:23:31, 0ms" in content
    assert "Window end :vert, window-end, 2026-03-18T23:23:31, 0ms" in content
    assert "section Window" not in content


def test_nested_payload_and_timeline_helpers(
    service_status_module, monkeypatch
) -> None:
    payload = {
        "devices": [
            "bad",
            {"type": "heat_pump", "device_uid": "HP-1"},
            {"device_type": "iq_er", "uid": "ER-1"},
        ]
    }

    assert (
        service_status_module._first_device_uid(
            payload, type_tokens=("heat_pump", "heatpump")
        )
        == "HP-1"
    )
    assert service_status_module._first_device_uid({}, type_tokens=("missing",)) is None
    assert service_status_module._extract_summary_hems_flag("bad") is None
    assert service_status_module._extract_summary_hems_flag({"is_hems": True}) is True

    window_start, window_end = service_status_module._timeline_window(checked_at="bad")
    assert window_start < window_end

    monkeypatch.setattr(service_status_module, "DEFAULT_HISTORY_DAYS", -1)
    window_start, window_end = service_status_module._timeline_window(
        checked_at="2026-03-18T23:23:31Z"
    )
    assert window_start == "2026-03-18T22:23:31"
    assert window_end == "2026-03-18T23:23:31"


def test_write_outputs_generates_status_history_and_wiki(
    service_status_module, tmp_path: Path
) -> None:
    previous_history = tmp_path / "previous-history.json"
    previous_history.write_text(
        json.dumps(
            {
                "samples": [
                    {
                        "checked_at": "2026-03-06T08:00:00Z",
                        "status": "Degraded",
                        "checks_failed": 1,
                        "failed_check_names": ["site_energy"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    payload = {
        "checked_at": "2026-03-07T08:00:00Z",
        "status": "Fully Operational",
        "summary": {"checks_failed": 0},
        "checks": [],
        "endpoints": [],
    }

    service_status_module._write_outputs(
        str(tmp_path / "out"),
        status="Fully Operational",
        payload=payload,
        previous_samples=service_status_module._load_history(str(previous_history))[0],
        raw_base_url="https://example.invalid/service-status",
    )

    history_payload = json.loads((tmp_path / "out" / "history.json").read_text())
    incidents_payload = json.loads((tmp_path / "out" / "incidents.json").read_text())
    wiki_text = (tmp_path / "out" / "wiki" / "Service-Status-History.md").read_text()

    assert (tmp_path / "out" / "status.svg").exists()
    badge_payload = json.loads((tmp_path / "out" / "status_badge.json").read_text())
    assert badge_payload == {
        "schemaVersion": 1,
        "label": "Enphase Service Status",
        "message": "Fully Operational",
        "color": "#4c1",
    }
    assert history_payload["samples"][-1]["checked_at"] == "2026-03-07T08:00:00Z"
    assert incidents_payload["incidents"][0]["status"] == "Degraded"
    assert "Current status.json" in wiki_text
    assert "https://example.invalid/service-status/history.json" in wiki_text


def test_request_and_jwt_helpers(service_status_module) -> None:
    token = _jwt({"data": {"userId": "user-1", "session_id": "session-2"}})

    assert service_status_module._jwt_user_id(token) == "user-1"
    assert service_status_module._jwt_session_id(token) == "session-2"
    assert service_status_module._decode_jwt_payload("not-a-jwt") is None

    class ErrorOpener:
        def open(self, request, timeout=0):  # noqa: ARG002
            raise urllib.error.URLError("boom")

    status, headers, body, error = service_status_module._request(
        ErrorOpener(),
        "GET",
        "https://example.invalid",
    )
    assert status is None
    assert headers == {}
    assert body == b""
    assert "boom" in str(error)


@pytest.mark.parametrize("failure_stage", ["open", "read"])
def test_request_remote_disconnected_returns_failure(
    service_status_module, failure_stage: str
) -> None:
    error_message = "Remote end closed connection without response"
    opener = MagicMock()
    if failure_stage == "open":
        opener.open.side_effect = http.client.RemoteDisconnected(error_message)
    else:
        response = opener.open.return_value.__enter__.return_value
        response.read.side_effect = http.client.RemoteDisconnected(error_message)

    result = service_status_module._request(
        opener, "GET", "https://example.invalid", timeout=5
    )

    assert result == (None, {}, b"", error_message)
    opener.open.assert_called_once()
    assert opener.open.call_args.kwargs == {"timeout": 5}


def test_helper_edge_branches(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    assert service_status_module._parse_iso_utc(None) is None
    assert service_status_module._parse_iso_utc("not-iso") is None
    assert service_status_module._format_utc(None) == "-"
    assert service_status_module._format_mermaid_label_utc(None) == "-"
    assert (
        service_status_module._format_mermaid_label_utc("2026-03-07T08:05:00Z")
        == "2026-03-07 0805 UTC"
    )
    assert len(service_status_module._mermaid_datetime(None)) == 19
    assert service_status_module._duration_label(0) == "0m"
    assert service_status_module._duration_label(65) == "1h 5m"
    assert service_status_module._duration_label(120) == "2h"
    assert service_status_module._duration_label(5) == "5m"
    assert service_status_module._safe_slug("Hello, world!") == "hello-world"
    assert service_status_module._safe_slug("!!!") == "item"
    assert service_status_module._reason_failure_name(None) is None
    assert service_status_module._reason_failure_name("unknown") is None

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    assert (
        service_status_module._default_raw_base_url()
        == "https://raw.githubusercontent.com/owner/repo/service-status"
    )
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)

    assert service_status_module._decode_jwt_payload("bad.token") is None
    assert service_status_module._decode_jwt_payload("header.bm90LWpzb24.sig") is None
    assert service_status_module._jwt_user_id(None) is None
    assert service_status_module._jwt_user_id("not-a-jwt") is None
    assert service_status_module._jwt_user_id(_jwt({"foo": "bar"})) is None
    assert service_status_module._jwt_session_id(None) is None
    assert service_status_module._jwt_session_id("not-a-jwt") is None
    assert service_status_module._jwt_session_id(_jwt({"foo": "bar"})) is None
    assert service_status_module._jwt_user_id(_jwt({"userid": "user-2"})) == "user-2"
    assert (
        service_status_module._jwt_session_id(_jwt({"session": "session-3"}))
        == "session-3"
    )

    class FailingJar:
        def add_cookie_header(self, request):  # noqa: ARG002
            raise RuntimeError("nope")

    assert (
        service_status_module._cookie_header_for(
            "https://example.invalid", FailingJar()
        )
        == ""
    )

    class NoCookieJar:
        def add_cookie_header(self, request):  # noqa: ARG002
            return None

    assert (
        service_status_module._cookie_header_for(
            "https://example.invalid", NoCookieJar()
        )
        == ""
    )
    assert service_status_module._cookie_map("foo; a=1; XSRF-TOKEN=x") == {
        "a": "1",
        "XSRF-TOKEN": "x",
    }
    assert service_status_module._extract_xsrf_token({"foo": "bar"}) is None
    assert service_status_module._extract_bearer({}) is None

    class HeaderResp:
        def __init__(self):
            self.headers = {"x-header": "value"}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def getcode(self):
            return 201

        def read(self):
            return b'{"ok":true}'

    class SuccessOpener:
        def open(self, request, timeout=0):  # noqa: ARG002
            assert request.data == b'{"a": 1}'
            assert request.get_header("Content-type") == "application/json"
            return HeaderResp()

    status, headers, body, error = service_status_module._request(
        SuccessOpener(),
        "POST",
        "https://example.invalid",
        json_body={"a": 1},
    )
    assert (status, headers["x-header"], body, error) == (
        201,
        "value",
        b'{"ok":true}',
        None,
    )

    class SuccessFormOpener:
        def open(self, request, timeout=0):  # noqa: ARG002
            assert request.data == b"a=1"
            assert (
                request.get_header("Content-type")
                == "application/x-www-form-urlencoded; charset=UTF-8"
            )
            return HeaderResp()

    status, _, _, _ = service_status_module._request(
        SuccessFormOpener(),
        "POST",
        "https://example.invalid",
        form={"a": 1},
    )
    assert status == 201

    class ReadFailHttpError(urllib.error.HTTPError):
        def read(self):
            raise RuntimeError("boom")

    class HttpErrorOpener:
        def open(self, request, timeout=0):  # noqa: ARG002
            raise ReadFailHttpError(
                "https://example.invalid", 500, "bad", hdrs={}, fp=None
            )

    status, _, body, error = service_status_module._request(
        HttpErrorOpener(),
        "GET",
        "https://example.invalid",
    )
    assert status == 500
    assert body == b""
    assert error == "HTTP 500"

    assert service_status_module._parse_json(b"") is None
    assert service_status_module._parse_json(b"{bad") is None
    assert service_status_module._read_json_file(tmp_path / "missing.json") is None
    assert (
        service_status_module._with_query("https://example.invalid")
        == "https://example.invalid"
    )
    assert (
        service_status_module._with_query("https://example.invalid", {})
        == "https://example.invalid"
    )
    monkeypatch.setattr(
        service_status_module.urllib.parse, "urlencode", lambda params: ""
    )
    assert (
        service_status_module._with_query("https://example.invalid", {"a": "b"})
        == "https://example.invalid"
    )
    assert service_status_module._normalize_sites(
        {"items": ["bad", {"id": "site-1"}]}
    ) == ["site-1"]
    assert service_status_module._normalize_chargers(
        {"chargers": ["bad", {"serialNumber": "serial-1"}]}
    ) == ["serial-1"]

    status, details = service_status_module._evaluate_status(
        [
            {
                "name": "alt",
                "group": "other",
                "ok": False,
                "affects_status": True,
                "check_group": "bundle",
                "check_mode": "any",
            },
            {
                "name": "primary",
                "group": "other",
                "ok": True,
                "affects_status": True,
                "check_group": "bundle",
                "check_mode": "any",
            },
        ]
    )
    assert status == "Fully Operational"
    assert details["summary"]["checks_ok"] == 1

    summary, checks = service_status_module._derive_payload_details(
        results=[],
        status="Down",
        summary=None,
        checks=None,
        reason="Missing ENPHASE_EMAIL or ENPHASE_PASSWORD",
    )
    assert summary["checks_failed"] == 1
    assert checks[0]["name"] == "missing_credentials"
    summary, checks = service_status_module._derive_payload_details(
        results=[],
        status="Fully Operational",
        summary=None,
        checks=None,
        reason=None,
    )
    assert summary["checks_total"] == 0
    assert checks == []

    sample = service_status_module._history_sample_from_payload(
        {
            "checked_at": "2026-03-07T08:00:00Z",
            "status": "Down",
            "summary": {},
            "checks": [{"name": "a", "ok": False}],
        }
    )
    assert sample["checks_failed"] == 1

    assert service_status_module._normalize_history_sample("bad") is None
    assert (
        service_status_module._normalize_history_sample(
            {"checked_at": "bad", "status": "Down"}
        )
        is None
    )
    normalized = service_status_module._normalize_history_sample(
        {
            "checked_at": "2026-03-07T08:00:00Z",
            "status": "Down",
            "checks_failed": "bad",
            "failed_check_names": "bad",
        }
    )
    assert normalized["checks_failed"] == 0
    assert normalized["failed_check_names"] == []

    payload_path = tmp_path / "history.json"
    payload_path.write_text(json.dumps({"samples": "bad"}), encoding="utf-8")
    assert service_status_module._load_history(str(payload_path)) == ([], {})
    service_status_module._write_json_file(
        tmp_path / "nested" / "payload.json", {"a": 1}
    )
    assert json.loads((tmp_path / "nested" / "payload.json").read_text()) == {"a": 1}
    assert (
        service_status_module._build_incidents(
            [{"checked_at": "bad", "status": "Down", "failed_check_names": []}]
        )
        == []
    )


def test_endpoint_result_and_status_evaluation(service_status_module) -> None:
    spec = service_status_module.EndpointSpec(
        name="charger_status",
        method="GET",
        url="https://example.invalid/service/SITE/SERIAL?site=SITE&serial=SERIAL",
        group="main",
        category="evse_runtime",
    )
    endpoint = service_status_module._endpoint_result(
        spec,
        500,
        "HTTP 500",
        site_id="SITE",
        serial="SERIAL",
    )
    assert endpoint["url"] == "/service/{site_id}/{serial}"
    optional_spec = service_status_module.EndpointSpec(
        name="battery_status",
        method="GET",
        url="https://example.invalid/app-api/SITE/battery_status.json",
        group="degraded",
        category="battery_runtime",
        affects_status=False,
    )
    optional_endpoint = service_status_module._endpoint_result(
        optional_spec,
        500,
        "HTTP 500",
        site_id="SITE",
        serial="SERIAL",
    )
    assert optional_endpoint["affects_status"] is False
    assert optional_endpoint["affects_broad_outage"] is True

    status, details = service_status_module._evaluate_status(
        [
            {
                "name": "charger_status",
                "group": "main",
                "ok": False,
                "affects_status": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "battery_status",
                "group": "degraded",
                "ok": True,
                "affects_status": False,
                "check_group": None,
                "check_mode": "all",
            },
        ]
    )
    assert status == "Down"
    assert details["summary"]["checks_failed"] == 1
    assert details["summary"]["checks_failed_affecting"] == 1


def test_evaluate_status_keeps_multiple_degraded_failures_degraded(
    service_status_module,
) -> None:
    status, details = service_status_module._evaluate_status(
        [
            {
                "name": "site_energy",
                "group": "degraded",
                "ok": False,
                "affects_status": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "auth_settings",
                "group": "degraded",
                "ok": False,
                "affects_status": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "charger_status",
                "group": "main",
                "ok": True,
                "affects_status": True,
                "check_group": None,
                "check_mode": "all",
            },
        ]
    )

    assert status == "Degraded"
    assert details["summary"]["checks_failed"] == 2
    assert details["summary"]["checks_failed_affecting"] == 2


def test_evaluate_status_keeps_broad_non_affecting_outage_degraded(
    service_status_module,
) -> None:
    status, details = service_status_module._evaluate_status(
        [
            {
                "name": "charger_status",
                "group": "main",
                "ok": True,
                "affects_status": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "battery_config",
                "group": "degraded",
                "ok": False,
                "affects_status": False,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "battery_runtime",
                "group": "degraded",
                "ok": False,
                "affects_status": False,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "microinverters",
                "group": "degraded",
                "ok": False,
                "affects_status": False,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
        ]
    )

    assert status == "Degraded"
    assert details["summary"]["checks_failed"] == 3
    assert details["summary"]["checks_failed_affecting"] == 0
    assert details["summary"]["checks_failed_non_affecting"] == 3
    assert details["summary"]["checks_failed_broad_outage"] == 3


def test_evaluate_status_keeps_healthy_runtime_with_failed_subservices_degraded(
    service_status_module,
) -> None:
    status, details = service_status_module._evaluate_status(
        [
            {
                "name": "auth",
                "group": "other",
                "ok": True,
                "affects_status": True,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "discovery",
                "group": "other",
                "ok": True,
                "affects_status": True,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "charger_status",
                "group": "main",
                "ok": True,
                "affects_status": True,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "evse_scheduler",
                "group": "degraded",
                "ok": False,
                "affects_status": True,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "session_history",
                "group": "degraded",
                "ok": False,
                "affects_status": True,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "battery_config",
                "group": "degraded",
                "ok": False,
                "affects_status": False,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "auth_settings",
                "group": "degraded",
                "ok": False,
                "affects_status": True,
                "affects_broad_outage": True,
                "check_group": None,
                "check_mode": "all",
            },
        ]
    )

    assert status == "Degraded"
    assert details["summary"]["checks_failed"] == 4
    assert details["summary"]["checks_failed_affecting"] == 3
    assert details["summary"]["checks_failed_broad_outage"] == 4


def test_evaluate_status_ignores_non_affecting_non_broad_outage_failures(
    service_status_module,
) -> None:
    status, details = service_status_module._evaluate_status(
        [
            {
                "name": "charger_status",
                "group": "main",
                "ok": True,
                "affects_status": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "optional_a",
                "group": "degraded",
                "ok": False,
                "affects_status": False,
                "affects_broad_outage": False,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "optional_b",
                "group": "degraded",
                "ok": False,
                "affects_status": False,
                "affects_broad_outage": False,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "optional_c",
                "group": "degraded",
                "ok": False,
                "affects_status": False,
                "affects_broad_outage": False,
                "check_group": None,
                "check_mode": "all",
            },
        ]
    )

    assert status == "Fully Operational"
    assert details["summary"]["checks_failed"] == 3
    assert details["summary"]["checks_failed_broad_outage"] == 0


def test_evaluate_status_keeps_single_degraded_failure_degraded(
    service_status_module,
) -> None:
    status, details = service_status_module._evaluate_status(
        [
            {
                "name": "site_energy",
                "group": "degraded",
                "ok": False,
                "affects_status": True,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "battery_config",
                "group": "degraded",
                "ok": False,
                "affects_status": False,
                "check_group": None,
                "check_mode": "all",
            },
            {
                "name": "charger_status",
                "group": "main",
                "ok": True,
                "affects_status": True,
                "check_group": None,
                "check_mode": "all",
            },
        ]
    )

    assert status == "Degraded"
    assert details["summary"]["checks_failed"] == 2
    assert details["summary"]["checks_failed_affecting"] == 1


def test_render_table_unknown_gap_and_incident_duration_default(
    service_status_module,
) -> None:
    assert (
        service_status_module._incident_mermaid_duration({"duration_minutes": "bad"})
        == service_status_module.MIN_VISIBLE_INCIDENT_MINUTES
    )
    content = service_status_module._render_incident_table(
        [
            {
                "status": "Down",
                "started_at": "2026-03-07T08:00:00Z",
                "ended_at": None,
                "last_seen_at": "2026-03-07T09:00:00Z",
                "duration_minutes": 60,
                "active": False,
                "failed_checks": [],
            }
        ]
    )
    assert "Unknown after last seen 2026-03-07 09:00 UTC" in content
    assert "Observed 1h" in content
    content = service_status_module._render_incident_table(
        [
            {
                "status": "Down",
                "started_at": "2026-03-07T08:00:00Z",
                "ended_at": None,
                "last_seen_at": "2026-03-07T10:00:00Z",
                "duration_minutes": 120,
                "active": True,
                "failed_checks": [],
            }
        ]
    )
    assert "Observed 2h" in content


def test_main_missing_credentials_generates_history(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("ENPHASE_EMAIL", raising=False)
    monkeypatch.delenv("ENPHASE_PASSWORD", raising=False)
    monkeypatch.delenv("ENPHASE_SITE_ID", raising=False)
    monkeypatch.delenv("ENPHASE_SERIAL", raising=False)
    monkeypatch.delenv("ENPHASE_LOCALE", raising=False)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    status_payload = json.loads((tmp_path / "out" / "status.json").read_text())
    history_payload = json.loads((tmp_path / "out" / "history.json").read_text())

    assert result == 0
    assert status_payload["status"] == "Down"
    assert "Missing ENPHASE_EMAIL" in status_payload["reason"]
    assert history_payload["samples"][0]["status"] == "Down"
    assert history_payload["samples"][0]["failed_check_names"] == [
        "missing_credentials"
    ]


def test_main_mfa_required_generates_synthetic_failure(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")

    def fake_request(opener, method, url, **kwargs):  # noqa: ARG001
        if url == service_status_module.LOGIN_URL:
            return 200, {}, b'{"requires_mfa":true}', None
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(service_status_module, "_request", fake_request)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    status_payload = json.loads((tmp_path / "out" / "status.json").read_text())
    history_payload = json.loads((tmp_path / "out" / "history.json").read_text())

    assert result == 0
    assert status_payload["status"] == "Down"
    assert status_payload["summary"]["checks_failed"] == 1
    assert {check["name"] for check in status_payload["checks"]} == {
        "auth_mfa_required",
    }
    assert history_payload["samples"][0]["failed_check_names"] == ["auth_mfa_required"]


@pytest.mark.parametrize(
    ("login_body", "expected_reason", "expected_failed_check"),
    [
        ('{"success":false}', "Login rejected", "login_rejected"),
        ('{"isBlocked":true}', "Account is blocked", "account_blocked"),
    ],
)
def test_main_login_rejected_paths_generate_synthetic_failures(
    service_status_module,
    tmp_path: Path,
    monkeypatch,
    login_body: str,
    expected_reason: str,
    expected_failed_check: str,
) -> None:
    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")

    def fake_request(opener, method, url, **kwargs):  # noqa: ARG001
        if url == service_status_module.LOGIN_URL:
            return 200, {}, login_body.encode("utf-8"), None
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(service_status_module, "_request", fake_request)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    status_payload = json.loads((tmp_path / "out" / "status.json").read_text())
    history_payload = json.loads((tmp_path / "out" / "history.json").read_text())

    assert result == 0
    assert status_payload["reason"] == expected_reason
    assert status_payload["endpoints"][0]["ok"] is None
    assert history_payload["samples"][0]["services"] == {}
    assert history_payload["samples"][0]["failed_check_names"] == [
        expected_failed_check
    ]


def test_main_login_failed_status_code_generates_synthetic_failure(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")

    def fake_request(opener, method, url, **kwargs):  # noqa: ARG001
        if url == service_status_module.LOGIN_URL:
            return 401, {}, b"{}", "HTTP 401"
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(service_status_module, "_request", fake_request)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    history_payload = json.loads((tmp_path / "out" / "history.json").read_text())

    assert result == 0
    assert history_payload["samples"][0]["failed_check_names"] == ["auth"]


def test_main_site_discovery_and_serial_discovery_failures(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    token = _jwt({"user_id": "user-1"})
    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")
    monkeypatch.delenv("ENPHASE_SITE_ID", raising=False)
    monkeypatch.delenv("ENPHASE_SERIAL", raising=False)
    monkeypatch.setattr(
        service_status_module,
        "_cookie_header_for",
        lambda url, jar: (
            f"XSRF-TOKEN=xsrf-token; enlighten_manager_token_production={token}"
            if "enlighten" in url
            else ""
        ),
    )

    def fake_request_discovery(opener, method, url, **kwargs):  # noqa: ARG001
        if url == service_status_module.LOGIN_URL:
            return 200, {}, b'{"success":true}', None
        if url == service_status_module.SELF_TOKEN_URL:
            return 200, {}, json.dumps({"token": token}).encode(), None
        if url == service_status_module.SITE_SEARCH_URL:
            return 200, {}, b"[]", None
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(service_status_module, "_request", fake_request_discovery)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "discovery-out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    discovery_payload = json.loads(
        (tmp_path / "discovery-out" / "history.json").read_text()
    )
    assert result == 0
    assert discovery_payload["samples"][0]["failed_check_names"] == ["site_discovery"]

    def fake_request_serial(opener, method, url, **kwargs):  # noqa: ARG001
        if url == service_status_module.LOGIN_URL:
            return 200, {}, b'{"session_id":"session-1","success":true}', None
        if url == service_status_module.SELF_TOKEN_URL:
            return 200, {}, json.dumps({"token": token}).encode("utf-8"), None
        if url == service_status_module.SITE_SEARCH_URL:
            return 200, {}, b'[{"site_id":"SITE"}]', None
        if "ev_chargers/summary" in url:
            return 200, {}, b'{"data":[]}', None
        if url.endswith("/ev_chargers/status"):
            return 200, {}, b'{"evChargerData":[]}', None
        assert "//preference" not in url and "/sessions//" not in url
        return _healthy_probe(url)

    monkeypatch.setattr(service_status_module, "_request", fake_request_serial)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "serial-out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    serial_payload = json.loads((tmp_path / "serial-out" / "history.json").read_text())
    assert result == 0
    assert "serial_discovery" not in serial_payload["samples"][0]["services"]
    assert serial_payload["samples"][0]["services"]["export_limit"]
    assert serial_payload["samples"][0]["status"] == "Degraded"
    assert serial_payload["samples"][0]["failed_check_names"] == ["serial_discovery"]


def _healthy_probe(url):
    fixtures = {
        "/devices/list": [{"envoyCombiner": {"IQ Gateway": ["test"]}}],
        "show_livestream": {"live_status": False},
        "/schedules/isValid": {"isValid": True},
        "/lifetime_energy": {"production": [None, 0]},
        "/hems_consumption_lifetime": {"heatpump": [None]},
        "get_latest_power": {"latest_power": {"value": 0}},
        "/fwDetails/": [],
        "/preference": {"data": {"modes": {"manualCharging": {"enabled": True}}}},
        "/SCHEDULED_CHARGING/": {"data": {"slots": []}},
        "/arrays": {"arrays": []},
        "phase_map_multiple_envoy": {"gateway": {"totalPhase": 3}},
        "off_grid_due_to_grid_outage": {"is_grid_outage": False},
        "data.json?app=": {"app": {"selector": "app"}},
        "billing-details": {"billingFrequency": "MONTH"},
        "/tariff?": {"purchase": {"typeKind": "single"}},
        "/tariffs?": {
            "data": {
                "currency": "$",
                "buyback": [{"start": 0, "end": 59, "rate": 0.05}],
            }
        },
        "grid_profiles_filtered": {"grid_profiles": {}},
        "site-device-settings": {"data": {"gateway_settings": []}},
        "get_pel_details": {"pel_type": "example"},
    }
    for path, payload in fixtures.items():
        if path in url:
            return 200, {}, json.dumps(payload).encode(), None
    if url.endswith("/details"):
        return 200, {}, b'<select id="pv_module_model_1">', None
    if "search_sites.json" in url:
        return 200, {}, b'[{"site_id":"SITE"}]', None
    if "weather.json" in url:
        return 200, {}, b'{"temperature":{"value":20}}', None
    if url.endswith("/users/self/token"):
        return 200, {}, b'{"token":"test"}', None
    if "/enrolled/" in url:
        return 200, {}, b'{"data":null}', None
    if "/events?" in url:
        return 200, {}, b'{"events":[]}', None
    if "/alarms?" in url:
        return 200, {}, b'{"alarms":[]}', None
    if url.endswith("/ev_chargers/status"):
        return 200, {}, b'{"evChargerData":[]}', None
    if "livestream.json" in url:
        return (
            200,
            {},
            b'{"aws_iot_endpoint":"host","live_stream_topic":"topic","aws_authorizer":"name","aws_token_key":"key","aws_token_value":"secret","aws_digest":"signature"}',
            None,
        )
    return 200, {}, b'{"data":[]}', None


def test_main_site_id_preseed_and_status_payload_serial_discovery(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    token = _jwt({"user_id": "user-1", "session_id": "session-1"})
    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")
    monkeypatch.setenv("ENPHASE_SITE_ID", "SITE")
    monkeypatch.delenv("ENPHASE_SERIAL", raising=False)
    seen_referers: list[str] = []
    monkeypatch.setattr(
        service_status_module,
        "_cookie_header_for",
        lambda url, jar: (
            f"XSRF-TOKEN=xsrf-token; enlighten_manager_token_production={token}"
            if "enlighten" in url
            else ""
        ),
    )

    def fake_request(opener, method, url, **kwargs):  # noqa: ARG001
        headers = kwargs.get("headers") or {}
        if "Referer" in headers:
            seen_referers.append(headers["Referer"])
        if url == service_status_module.LOGIN_URL:
            return 200, {}, b'{"session_id":"session-1","success":true}', None
        if url == service_status_module.SELF_TOKEN_URL:
            return 200, {}, json.dumps({"token": token}).encode("utf-8"), None
        if url == service_status_module.SITE_SEARCH_URL:
            return 200, {}, b'[{"site_id":"SITE"}]', None
        if "ev_chargers/summary" in url:
            return 200, {}, b'{"data":[]}', None
        if url.endswith("/ev_chargers/status"):
            return 200, {}, b'{"evChargerData":[{"serial":"SERIAL"}]}', None
        return _healthy_probe(url)

    monkeypatch.setattr(service_status_module, "_request", fake_request)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    status_payload = json.loads((tmp_path / "out" / "status.json").read_text())
    assert result == 0
    assert status_payload["status"] == "Fully Operational"
    assert any(
        referer.endswith("/pv/systems/SITE/summary") for referer in seen_referers
    )


def test_main_success_generates_history_and_wiki(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    token = _jwt({"user_id": "user-1", "session_id": "session-1"})
    previous_history = tmp_path / "previous-history.json"
    previous_history.write_text(
        json.dumps(
            {
                "samples": [
                    {
                        "checked_at": "2026-03-06T08:00:00Z",
                        "status": "Fully Operational",
                        "checks_failed": 0,
                        "failed_check_names": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")
    monkeypatch.delenv("ENPHASE_SITE_ID", raising=False)
    monkeypatch.delenv("ENPHASE_SERIAL", raising=False)
    monkeypatch.setattr(
        service_status_module,
        "_cookie_header_for",
        lambda url, jar: (
            f"XSRF-TOKEN=xsrf-token; enlighten_manager_token_production={token}"
            if "enlighten" in url
            else ""
        ),
    )

    def fake_request(opener, method, url, **kwargs):  # noqa: ARG001
        if url == service_status_module.LOGIN_URL:
            return 200, {}, b'{"session_id":"session-1","success":true}', None
        if url == service_status_module.SELF_TOKEN_URL:
            return 200, {}, json.dumps({"token": token}).encode("utf-8"), None
        if url == service_status_module.SITE_SEARCH_URL:
            return 200, {}, b'[{"site_id":"SITE"}]', None
        if "ev_chargers/summary" in url:
            return 200, {}, b'{"data":[{"serial":"SERIAL"}]}', None
        if url.endswith("/ev_chargers/status"):
            return 200, {}, b'{"evChargerData":[{"serial":"SERIAL"}]}', None
        if "auth_settings" in url or "ev_charger_config" in url:
            return 500, {}, b"{}", "HTTP 500"
        return _healthy_probe(url)

    monkeypatch.setattr(service_status_module, "_request", fake_request)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "out"),
        "--previous-history-file",
        str(previous_history),
        "--raw-base-url",
        "https://raw.example.invalid/service-status",
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    status_payload = json.loads((tmp_path / "out" / "status.json").read_text())
    history_payload = json.loads((tmp_path / "out" / "history.json").read_text())
    incidents_payload = json.loads((tmp_path / "out" / "incidents.json").read_text())
    wiki_text = (tmp_path / "out" / "wiki" / "Service-Status-History.md").read_text()

    assert result == 0
    assert status_payload["status"] == "Degraded"
    assert status_payload["summary"]["checks_failed"] == 1
    assert history_payload["samples"][-1]["status"] == "Degraded"
    assert incidents_payload["incidents"][-1]["status"] == "Degraded"
    assert incidents_payload["incidents"][-1]["active"] is True
    assert incidents_payload["incidents"][-1]["ended_at"] is None
    assert "evse_control" in wiki_text
    assert "Ongoing" in wiki_text
    expected_label = service_status_module._format_mermaid_label_utc(
        incidents_payload["incidents"][-1]["started_at"]
    )
    assert f"Degraded 1 ({expected_label}) :active" in wiki_text
    assert (
        f"Degraded 1 ({service_status_module._format_utc(incidents_payload['incidents'][-1]['started_at'])})"
        not in wiki_text
    )
    assert "raw.example.invalid/service-status/history.json" in wiki_text


def test_main_remote_disconnected_continues_probes_and_generates_reports(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    token = _jwt({"user_id": "user-1", "session_id": "session-1"})
    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")
    monkeypatch.setenv("ENPHASE_SITE_ID", "SITE")
    monkeypatch.setenv("ENPHASE_SERIAL", "SERIAL")
    monkeypatch.setattr(
        service_status_module,
        "_cookie_header_for",
        lambda url, jar: f"enlighten_manager_token_production={token}",
    )
    requested_urls: list[str] = []
    error_message = "Remote end closed connection without response"

    def fake_open(request, timeout):  # noqa: ARG001
        url = request.full_url
        requested_urls.append(url)
        if url.endswith("/SITE/SERIAL/preference"):
            raise http.client.RemoteDisconnected(error_message)
        payload = None
        if url == service_status_module.LOGIN_URL:
            payload = {"session_id": "session-1", "success": True}
        elif url == service_status_module.SELF_TOKEN_URL:
            payload = {"token": token}
        response = MagicMock()
        response.__enter__.return_value = response
        response.getcode.return_value = 200
        response.headers = {}
        response.read.return_value = (
            _healthy_probe(url)[2]
            if payload is None
            else json.dumps(payload).encode("utf-8")
        )
        return response

    opener = MagicMock()
    opener.open.side_effect = fake_open
    monkeypatch.setattr(
        service_status_module.urllib.request, "build_opener", lambda *args: opener
    )
    output_dir = tmp_path / "out"
    monkeypatch.setattr(
        sys, "argv", ["service_status.py", "--output-dir", str(output_dir)]
    )

    assert service_status_module.main() == 0

    status_payload = json.loads((output_dir / "status.json").read_text())
    endpoints = status_payload["endpoints"]
    failed = next(e for e in endpoints if e["name"] == "scheduler_charge_mode")
    assert failed["ok"] is False
    assert failed["status"] is None
    assert failed["error"] == error_message
    assert [e["name"] for e in endpoints if e["ok"] is False] == [
        "scheduler_charge_mode"
    ]
    assert any(e["name"] == "auth_settings" and e["ok"] for e in endpoints)
    assert (
        len(requested_urls)
        == len(set(requested_urls))
        == sum(e.get("outcome") != "skipped" for e in endpoints)
    )
    assert status_payload["status"] == "Degraded"
    assert status_payload["summary"]["checks_failed"] == 1
    history = json.loads((output_dir / "history.json").read_text())
    assert history["samples"][-1]["status"] == "Degraded"
    incidents = json.loads((output_dir / "incidents.json").read_text())
    assert incidents["incidents"][-1]["status"] == "Degraded"
    wiki_text = (output_dir / "wiki" / "Service-Status-History.md").read_text()
    assert "evse_scheduler" in wiki_text
    assert (output_dir / "status.svg").is_file()


def test_main_treats_optional_probe_4xx_responses_as_operational(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    token = _jwt({"user_id": "user-1", "session_id": "session-1"})

    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")
    monkeypatch.setenv("ENPHASE_SITE_ID", "SITE")
    monkeypatch.delenv("ENPHASE_SERIAL", raising=False)
    monkeypatch.setattr(
        service_status_module,
        "_cookie_header_for",
        lambda url, jar: (
            f"XSRF-TOKEN=xsrf-token; enlighten_manager_token_production={token}"
            if "enlighten" in url
            else ""
        ),
    )

    def fake_request(opener, method, url, **kwargs):  # noqa: ARG001
        if url == service_status_module.LOGIN_URL:
            return 200, {}, b'{"session_id":"session-1","success":true}', None
        if url == service_status_module.SELF_TOKEN_URL:
            return 400, {}, b"{}", "HTTP 400"
        if url == service_status_module.SITE_SEARCH_URL:
            return 200, {}, b'[{"site_id":"SITE"}]', None
        if "ev_chargers/summary" in url:
            return 200, {}, b'{"data":[{"serial":"SERIAL"}]}', None
        if url.endswith("/ev_chargers/status"):
            return 200, {}, b'{"evChargerData":[{"serial":"SERIAL"}]}', None
        if "/service/evse_scheduler/" in url:
            return 400, {}, b"{}", "HTTP 400"
        if "/service/enho_historical_events_ms/" in url and method == "POST":
            return 404, {}, b"{}", "HTTP 404"
        if url.endswith("/schedules/isValid"):
            return 403, {}, b"{}", "HTTP 403"
        if "ev_charger_config" in url:
            return 404, {}, b"{}", "HTTP 404"
        return _healthy_probe(url)

    monkeypatch.setattr(service_status_module, "_request", fake_request)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    status_payload = json.loads((tmp_path / "out" / "status.json").read_text())

    assert result == 0
    assert status_payload["status"] == "Fully Operational"
    assert status_payload["summary"]["checks_failed"] == 0
    assert status_payload["summary"]["endpoints_failed"] == 0


def test_main_checks_hems_endpoints_when_inventory_reports_hems(
    service_status_module, tmp_path: Path, monkeypatch
) -> None:
    token = _jwt({"user_id": "user-1", "session_id": "session-1"})
    seen_urls: list[str] = []

    monkeypatch.setenv("ENPHASE_EMAIL", "user@example.com")
    monkeypatch.setenv("ENPHASE_PASSWORD", "secret")
    monkeypatch.setenv("ENPHASE_SITE_ID", "SITE")
    monkeypatch.setenv("ENPHASE_SERIAL", "SERIAL")
    monkeypatch.setattr(
        service_status_module,
        "_cookie_header_for",
        lambda url, jar: (
            f"XSRF-TOKEN=xsrf-token; enlighten_manager_token_production={token}"
            if "enlighten" in url
            else ""
        ),
    )

    def fake_request(opener, method, url, **kwargs):  # noqa: ARG001
        seen_urls.append(url)
        if url == service_status_module.LOGIN_URL:
            return 200, {}, b'{"session_id":"session-1","success":true}', None
        if url == service_status_module.SELF_TOKEN_URL:
            return 200, {}, json.dumps({"token": token}).encode("utf-8"), None
        if url.endswith("/ev_chargers/status"):
            return 200, {}, b'{"evChargerData":[{"serial":"SERIAL"}]}', None
        if url.endswith("/devices.json"):
            return 200, {}, b'{"devices":[{"kind":"hems"}]}', None
        if "/system_dashboard/api_internal/cs/sites/" in url:
            return 500, {}, b"{}", "HTTP 500"
        if "hems-devices" in url:
            return (
                200,
                {},
                json.dumps(
                    {
                        "devices": [
                            {"type": "heat_pump", "device_uid": "HP-1"},
                            {"device_type": "iq_er", "uid": "ER-1"},
                        ]
                    }
                ).encode("utf-8"),
                None,
            )
        return _healthy_probe(url)

    monkeypatch.setattr(service_status_module, "_request", fake_request)

    argv = [
        "service_status.py",
        "--output-dir",
        str(tmp_path / "out"),
    ]
    old_argv = sys.argv
    sys.argv = argv
    try:
        result = service_status_module.main()
    finally:
        sys.argv = old_argv

    status_payload = json.loads((tmp_path / "out" / "status.json").read_text())
    endpoint_names = {endpoint["name"] for endpoint in status_payload["endpoints"]}

    assert result == 0
    assert status_payload["status"] == "Fully Operational"
    assert "hems_devices" in endpoint_names
    assert "hems_heatpump_state" in endpoint_names
    assert "hems_power_timeseries" in endpoint_names
    assert "heat_pump_events" in endpoint_names
    assert "iq_er_events" in endpoint_names
    assert any("hems_consumption_lifetime" in url for url in seen_urls)
    assert any("energy-consumption" in url for url in seen_urls)


def test_extended_monitor(service_status_module, tmp_path, monkeypatch):
    m = service_status_module
    for key, value in {
        "EMAIL": "test",
        "PASSWORD": "secret",
        "SITE_ID": "SITE",
        "SERIAL": "SERIAL",
        "GRID_COUNTRY": "AU",
        "GRID_STATE": "VIC",
        "GATEWAY_SERIAL": "privategateway",
    }.items():
        monkeypatch.setenv("ENPHASE_" + key, value)

    def cookie(url, jar):
        return (
            "session=rotated"
            if m.SELF_TOKEN_URL in calls
            else "_enlighten_4_session=initial"
        )

    monkeypatch.setattr(m, "_cookie_header_for", cookie)
    calls = []

    def request(opener, method, url, **kwargs):
        calls.append(url)
        if url == m.LOGIN_URL:
            return 200, {}, b"", None
        if url == m.SELF_TOKEN_URL:
            assert method == "GET" and kwargs["json_body"] is None
            return 200, {}, b'{"token":"secret"}', None
        if url.endswith("/details"):
            return (
                200,
                {},
                b'<select id="pv_module_model_1"><a href="/app/activation_ui/?token=secret.activation.jwt&amp;system_id=SITE">',
                None,
            )
        if "/service/activation_backend" in url:
            headers = kwargs["headers"]
            assert headers["Authorization"] == "Bearer secret.activation.jwt"
            assert (
                headers["Cookie"]
                == "session=rotated; enlighten_manager_token_production=secret.activation.jwt"
            )
            assert (
                headers["Referer"]
                == m.BASE_URL
                + "/app/activation_ui/?token=secret.activation.jwt&system_id=SITE"
            )
        if "/service/tariff/" in url:
            assert kwargs["headers"]["e-auth-token"] == "secret"
            assert kwargs["headers"]["Cookie"] == "session=rotated"
        if "gs.enphaseenergy" in url:
            assert kwargs["headers"]["Authorization"] == "secret"
            assert "Cookie" not in kwargs["headers"]
            if "/enrolled/" in url:
                return 200, {}, json.dumps({"data": "a" * 24}).encode(), None
            if "/enrollment/" in url:
                return (
                    200,
                    {},
                    json.dumps({"data": {"program_id": "b" * 24}}).encode(),
                    None,
                )
            assert "programId=" + "b" * 24 in url
        if "site-device-settings" in url:
            assert method == "POST" and kwargs["json_body"] == {}
            return 200, {}, b"<html>login</html>", None
        if "grid_profiles_filtered" in url:
            assert kwargs["json_body"] == {
                "country": "AU",
                "state": "VIC",
                "commonly_used": True,
            }
        if "weather.json" in url:
            return 429, {"retry-after": "7200"}, b"", "HTTP 429"
        if "ev_charger_config" in url:
            assert {"key": "DefaultChargeLevel"} in kwargs["json_body"]
        return _healthy_probe(url)

    monkeypatch.setattr(m, "_request", request)
    args = ["monitor", "--output-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", args)
    assert m.main() == 0
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["status"] == "Fully Operational"
    assert status["summary"]["rate_limited"] == 1
    assert status["summary"]["checks_failed_broad_outage"] == 0
    assert status["summary"]["endpoints_failed"] == 1
    assert (
        next(e for e in status["endpoints"] if e["name"] == "export_settings")["ok"]
        is False
    )
    assert next(e for e in status["endpoints"] if e["name"] == "weather")["ok"] is None
    assert any("privategateway" in url for url in calls)
    assert any("programId=" in url for url in calls)
    for file in tmp_path.rglob("*"):
        if file.is_file():
            for private in ["privategateway", "a" * 24, "b" * 24, "secret"]:
                assert private not in file.read_text()
    wiki = (tmp_path / "wiki" / "Service-Status-History.md").read_text()
    assert "export_limit | 0.00% | 1 | 1" in wiki
    assert "weather | weather | Informational | rate limited" in wiki
    calls.clear()
    args.extend(["--previous-history-file", str(tmp_path / "history.json")])
    assert m.main() == 0
    assert not any("weather.json" in u for u in calls)
    assert "cooldown" in (tmp_path / "wiki" / "Service-Status-History.md").read_text()


def test_monitor_validation(service_status_module):
    m = service_status_module
    now = m.datetime(2026, 1, 1, tzinfo=m.timezone.utc)
    assert m._retry_until({}, now) == now + m.timedelta(minutes=30)
    assert m._retry_until(
        {"Retry-After": "Thu, 01 Jan 2026 01:00:00 GMT"}, now
    ) == now + m.timedelta(hours=1)
    for kind, body, expected in [
        ("OBJECT", b'{"status":"error","code":500}', "invalid response"),
        ("OBJECT", b'{"code":503}', "invalid response"),
        ("LOGIN", b'{"unexpected":true}', "invalid response"),
        ("TOKEN", b'{"data":[]}', "invalid response"),
        (
            "ENERGY",
            b'{"production":"unavailable","consumption":false}',
            "invalid response",
        ),
        ("ENERGY", b'{"data":[]}', "invalid response"),
        ("ENERGY", b'{"data":{"consumption":[null,2]}}', None),
        ("POWER", b"[]", "invalid response"),
        ("POWER", b'{"data":{"latest_power":{"value":"42"}}}', None),
        ("POWER", b'{"value":0}', None),
        ("POWER", b'{"value":null}', "invalid response"),
        ("WEATHER", b'{"temperature":{"value":false}}', "invalid response"),
        ("WEATHER", b'{"temperature":{}}', "invalid response"),
        ("CHARGERS", b'{"data":[]}', "invalid response"),
        ("RATES", b'{"data":{"buyback":"unavailable"}}', "invalid response"),
        ("RATES", b'{"data":{"buyback":[]}}', None),
        ("RATES", b'{"data":{}}', "invalid response"),
        ("RATES", b'{"data":{"buyback":[{"start":0,"end":59}]}}', "invalid response"),
        ("ARRAYS", b'{"arrays":"unavailable"}', "invalid response"),
        ("GRID", b'{"is_grid_outage":[]}', "invalid response"),
        ("PHASE", b'{"gateway":"bad"}', "invalid response"),
        ("TARIFF", b'{"purchase":123}', "invalid response"),
        ("PEL", b'{"unknown":true}', "invalid response"),
        ("EXPORT", b'{"data":{}}', "invalid response"),
        ("CHARGERS", b'{"data":{"chargers":[{"serial":true}]}}', "invalid response"),
        ("CHARGER_SUMMARY", b'{"data":[{"serialNumber":"../"}]}', "invalid response"),
        ("PHASE", b'{"data":{"error":"unavailable"}}', "invalid response"),
        ("PHASE", b'{"gateway":{"error":"missing"}}', "invalid response"),
        ("CHARGERS", b"[]", "invalid response"),
        ("CHARGERS", b'{"data":{"chargers":[]}}', None),
        ("OBJECT", b"[]", "invalid response"),
        ("WEATHER", b"{}", "invalid response"),
        ("WEATHER", b'{"error":"login"}', "invalid response"),
        ("PANEL_HTML", b"<html>Maintenance</html>", "invalid response"),
        (
            "PANEL_HTML",
            b"<h2>Gateway - 1</h2>Grid Profile: default",
            "unsupported or missing",
        ),
        ("SITES", b'{"sites":"unexpected"}', "invalid response"),
        ("SITES", b'{"data":[{"id":123}]}', None),
        ("SITES", b'[{"site_id":{}}]', "invalid response"),
        ("PANEL_HTML", b"bad", "invalid response"),
        ("ENROLLMENT", b'{"data":"../"}', "invalid response"),
        ("PROGRAM", b'{"data":{}}', "invalid response"),
        ("LIVE_FLAGS", b"false", "invalid response"),
        ("LIVE_FLAGS", b'{"live_status":1}', "invalid response"),
        ("LIVE_FLAGS", b'{"live_vitals":false}', None),
        ("VALIDATION", b"true", "invalid response"),
        ("EVENTS", b"[]", "invalid response"),
        ("ALARMS", b'{"alarms":null}', "invalid response"),
        ("LIVESTREAM", b'{"data":[]}', "invalid response"),
        (
            "LIVESTREAM",
            b'{"aws_iot_endpoint":"host","live_stream_topic":"topic"}',
            "invalid response",
        ),
        ("LIVESTREAM", b"[]", "invalid response"),
        ("WEATHER", b'{"message":"temporarily unavailable"}', "invalid response"),
        ("WEATHER", b'{"data":null}', "invalid response"),
        ("DATA_LIST", b'{"data":{}}', "invalid response"),
        ("JSON", b"[]", None),
        ("FIRMWARE", b"null", "unavailable to account"),
        ("FIRMWARE", b"{}", "invalid response"),
        ("PREFERENCE", b"[1]", "invalid response"),
        ("PREFERENCE", b'{"data":[]}', "invalid response"),
        ("PREFERENCE", b'{"data":{}}', "invalid response"),
        ("SCHEDULE", b'{"data":{}}', "invalid response"),
        ("JSON", b'[{"error":"bad"}]', "invalid response"),
        ("ACTIVATION", b"[42]", "invalid response"),
        ("ACTIVATION", b'[{"error":"unauthorized"}]', "invalid response"),
        ("ACTIVATION", b'{"devices":[]}', "unavailable to account"),
        ("ACTIVATION", b'{"devices":[{"type":"other"}]}', "invalid response"),
        ("ACTIVATION", b'{"devices":[{"serial_num":"gw"}]}', None),
        ("EVENTS", b'{"events":[42]}', "invalid response"),
    ]:
        assert m._payload_outcome(m.ResponseKind[kind], body) == expected


def test_sparse_monitor_inputs(service_status_module, tmp_path):
    m = service_status_module
    assert m._jwt_user_id(_jwt({"data": {}})) is None
    assert m._jwt_session_id(_jwt({"data": {}})) is None
    assert m._cookie_map("=bad") == {}
    assert m._status_chargers(None) is None
    assert not m._normalize_sites([{}])
    assert not m._normalize_sites({"unrelated": []})
    assert not m._normalize_chargers([{}])
    assert (
        m._first_device_uid([{"type": "pump", "uid": " "}], type_tokens=("pump",))
        is None
    )
    path = tmp_path / "history.json"
    path.write_text("[{}]")
    assert m._load_history(str(path)) == ([{}], {})
    samples = m._build_history_samples(
        [{}],
        {"checked_at": "2026-12-10T00:00:00Z", "status": "Degraded"},
        retention_days=1,
    )
    samples.append(
        {"checked_at": "2026-12-10T00:30:00Z", "status": "Fully Operational"}
    )
    assert "30m" in m._render_incident_table(m._build_incidents(samples))


def _monitor_args(monkeypatch, directory: Path) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "monitor",
            "--output-dir",
            str(directory),
            "--previous-history-file",
            str(directory / "history.json"),
        ],
    )


@pytest.mark.parametrize("offline", [True, False])
def test_partial_discovery_with_expired_cooldown(
    service_status_module, tmp_path, monkeypatch, offline
):
    m = service_status_module
    for key, value in {
        "EMAIL": "test",
        "PASSWORD": "secret",
        "SITE_ID": "SITE",
        "SERIAL": "",
        "LOCALE": " ",
    }.items():
        monkeypatch.setenv("ENPHASE_" + key, value)
    path = tmp_path / "history.json"
    path.write_text('{"cooldowns":{"weather":"2020-01-01T00:00:00Z"}}')
    _monitor_args(monkeypatch, tmp_path)

    def request(opener, method, url, **kwargs):
        if url == m.LOGIN_URL:
            return 200, {}, b'{"session_id":"test"}', None
        if offline and (url.endswith("/users/self/token") or url == m.SITE_SEARCH_URL):
            return 503, {}, b"", "HTTP 503"
        if url.endswith("/SITE/summary"):
            return 200, {}, b'{"is_hems":true}', None
        if url.endswith("/ev_chargers/status"):
            return 429, {}, b"", "HTTP 429"
        return _healthy_probe(url)

    monkeypatch.setattr(m, "_request", request)
    assert m.main() == 0
    status = json.loads((tmp_path / "status.json").read_text())
    assert "weather" not in status["cooldowns"]
    assert any(e["name"] == "hems_devices" for e in status["endpoints"])


def test_throttled_login_is_unmeasured(service_status_module, tmp_path, monkeypatch):
    m = service_status_module
    monkeypatch.setenv("ENPHASE_EMAIL", "user")
    monkeypatch.setenv("ENPHASE_PASSWORD", "password")
    history = tmp_path / "history.json"
    _monitor_args(monkeypatch, tmp_path)
    request = MagicMock(return_value=(429, {"Retry-After": "3600"}, b"", "HTTP 429"))
    monkeypatch.setattr(m, "_request", request)
    for outcome in ("rate limited", "cooldown"):
        assert m.main() == 0
        status = json.loads((tmp_path / "status.json").read_text())
        assert status["status"] == "Down"
        assert status["endpoints"][0]["outcome"] == outcome
        assert json.loads(history.read_text())["samples"][-1]["services"] == {}
    request.assert_called_once()


def test_truncated_probe_is_isolated(service_status_module):
    opener = MagicMock()
    response = opener.open.return_value.__enter__.return_value
    response.getcode.return_value = 200
    response.headers = {}
    response.read.side_effect = [http.client.IncompleteRead(b"private"), b"[]"]
    url = "https://example.invalid/test"
    code, _, body, error = service_status_module._request(opener, "GET", url)
    assert code is None and body == b"" and "private" not in error
    assert service_status_module._request(opener, "GET", url) == (200, {}, b"[]", None)


@pytest.mark.parametrize("next_status", ["Degraded", "Fully Operational"])
@pytest.mark.parametrize("seconds", [0, 1])
def test_incident_gap_boundary(service_status_module, next_status, seconds):
    second = f"2026-03-01T01:30:{seconds:02d}Z"
    incidents = service_status_module._build_incidents(
        [
            {"checked_at": "2026-03-01T00:00:00Z", "status": "Degraded"},
            {"checked_at": second, "status": next_status},
        ]
    )
    if next_status == "Fully Operational":
        assert incidents[0]["ended_at"] == (None if seconds else second)
    else:
        assert len(incidents) == (2 if seconds else 1)
        assert incidents[0]["active"] is (seconds == 0)


def test_token_rejection_stops_probes(service_status_module, tmp_path, monkeypatch):
    m = service_status_module
    _monitor_args(monkeypatch, tmp_path)
    monkeypatch.setenv("ENPHASE_EMAIL", "user")
    monkeypatch.setenv("ENPHASE_PASSWORD", "password")
    request = MagicMock(
        side_effect=[(200, {}, b'{"success":true}', None), (403, {}, b"", "HTTP 403")]
    )
    monkeypatch.setattr(m, "_request", request)
    assert m.main() == 0
    payload = json.loads((tmp_path / "status.json").read_text())
    assert payload["status"] == "Down"
    assert payload["reason"] == "Token request rejected"
    assert request.call_count == 2


def test_monitor_cookie_login_and_activation_templates(service_status_module):
    m = service_status_module
    assert m._login_outcome(b"", {}) is m.ProbeOutcome.INVALID
    assert (
        m._login_outcome(b'{"success":true}', {"login_otp_nonce": "nonce"})
        is m.ProbeOutcome.MFA
    )
    assert (
        m._login_outcome(b"<html>", {"enlighten_session": "cookie"})
        is m.ProbeOutcome.INVALID
    )
    template = b'const token="abc.xyz.sig"; `https://activations-ui.enphaseenergy.com/?token=${token}&amp;serial=${serialnum}`'
    assert m._activation_context(template) is None
    assert m._activation_context(template + b'showGridProfileModal("GW")') == (
        "abc.xyz.sig",
        "https://activations-ui.enphaseenergy.com/?token=abc.xyz.sig&serial=GW",
    )
    assert (
        m._activation_context(
            b"https://example.invalid/app/activation_ui/?token=abc.xyz.sig"
        )
        is None
    )
    assert m._activation_context(b"/app/activation_ui/?token=bad") is None
