from importlib.metadata import requires, version
import json
import pathlib

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
import pytest
import yaml

MIN_HOME_ASSISTANT_VERSION = "2026.12.0"


def test_manifest_keys_present():
    manifest_path = (
        pathlib.Path(__file__).resolve().parents[3]
        / "custom_components"
        / "enphase_ev"
        / "manifest.json"
    )
    raw = manifest_path.read_text()
    data = json.loads(raw)

    assert data.get("version"), "manifest must include version"
    assert data.get("config_flow") is True, "config_flow must be true"
    assert data.get("integration_type") == "hub", "integration_type should be 'hub'"
    assert (
        data.get("iot_class") == "cloud_polling"
    ), "iot_class should be 'cloud_polling'"
    assert data.get("quality_scale") == "platinum", "quality_scale should be 'platinum'"
    assert data.get("after_dependencies") == ["http", "logbook", "recorder"]
    assert data.get("categories") == ["energy.solar_batteries", "energy.ev_charging"]
    repository = "https://github.com/barneyonline/ha-energy-manager-for-enphase"
    assert data["documentation"] == repository
    assert data["issue_tracker"] == f"{repository}/issues"


def test_branding_name_is_aligned_across_manifest_hacs_and_strings():
    root = pathlib.Path(__file__).resolve().parents[3]
    expected_name = "Energy Manager for Enphase"

    manifest = json.loads(
        (root / "custom_components" / "enphase_ev" / "manifest.json").read_text()
    )
    hacs = json.loads((root / "hacs.json").read_text())
    strings = json.loads(
        (root / "custom_components" / "enphase_ev" / "strings.json").read_text()
    )

    assert manifest.get("name") == expected_name
    assert hacs.get("name") == expected_name
    assert strings["config"]["step"]["user"]["title"] == expected_name


def test_minimum_homeassistant_version_is_declared_in_hacs_only():
    root = pathlib.Path(__file__).resolve().parents[3]

    manifest = json.loads(
        (root / "custom_components" / "enphase_ev" / "manifest.json").read_text()
    )
    hacs = json.loads((root / "hacs.json").read_text())

    assert "homeassistant" not in manifest
    assert hacs.get("homeassistant") == MIN_HOME_ASSISTANT_VERSION


def test_development_requirements_cover_minimum_homeassistant_version():
    root = pathlib.Path(__file__).resolve().parents[3]

    hacs = json.loads((root / "hacs.json").read_text())
    requirements_dev = (
        root / "devtools" / "docker" / "requirements-dev.txt"
    ).read_text()

    assert hacs.get("homeassistant") == MIN_HOME_ASSISTANT_VERSION
    current_pin = next(
        line.split("==", 1)[1]
        for line in requirements_dev.splitlines()
        if line.startswith("homeassistant==")
    )
    compose = yaml.safe_load((root / "devtools/docker/docker-compose.yml").read_text())
    assert compose["services"]["ha-runtime"]["image"] == (
        f"ghcr.io/home-assistant/home-assistant:{current_pin}"
    )
    # The pinned runtime must exercise the exact advertised minimum.
    assert current_pin == MIN_HOME_ASSISTANT_VERSION
    assert (
        f"pytest-homeassistant[bluetooth]=={current_pin}"
        in requirements_dev.splitlines()
    )
    assert "-c constraints-dev.txt" in requirements_dev
    workflow = yaml.safe_load((root / ".github/workflows/tests.yml").read_text())
    for job_name in ("pytest", "python314-diagnostics"):
        install_step = next(
            step
            for step in workflow["jobs"][job_name]["steps"]
            if step.get("name") == "Install deps"
        )
        assert "-r devtools/docker/requirements-dev.txt" in install_step["run"]
        assert "python scripts/check_ha_version.py" in install_step["run"]


def test_development_constraints_leave_minimum_runtime_dependency_pins_to_upstream():
    owners = ("homeassistant", "pytest-homeassistant")
    if any(version(owner) != MIN_HOME_ASSISTANT_VERSION for owner in owners):
        pytest.skip("Checks dependency ownership for the pinned development runtime")

    root = pathlib.Path(__file__).resolve().parents[3]
    constraints = (root / "devtools/docker/constraints-dev.txt").read_text()
    local_constraints = {
        canonicalize_name(Requirement(line).name)
        for line in constraints.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    upstream_pins = {
        canonicalize_name(Requirement(declaration).name)
        for owner in owners
        for declaration in requires(owner) or []
        if any(
            spec.operator in ("==", "===")
            for spec in Requirement(declaration).specifier
        )
    }
    assert local_constraints.isdisjoint(upstream_pins)


def test_hacs_validator_uses_supported_homeassistant_version():
    """HACS must validate using the advertised minimum, not a retired runtime."""
    root = pathlib.Path(__file__).resolve().parents[3]
    hacs = json.loads((root / "hacs.json").read_text())
    expected_version = hacs["homeassistant"]
    dockerfile = (root / "devtools/docker/Dockerfile.hacs").read_text()
    workflow = yaml.safe_load((root / ".github/workflows/validate.yaml").read_text())
    version_step = next(
        step
        for step in workflow["jobs"]["validate-hacs"]["steps"]
        if step.get("name") == "Verify HACS Home Assistant version"
    )

    assert f"== '{expected_version}'" in dockerfile
    assert "/github/workspace/scripts/check_ha_version.py" in version_step["run"]


def test_service_actions_have_icons():
    root = pathlib.Path(__file__).resolve().parents[3]
    integration_dir = root / "custom_components" / "enphase_ev"

    services = yaml.safe_load((integration_dir / "services.yaml").read_text())
    icons = json.loads((integration_dir / "icons.json").read_text())

    service_icons = icons.get("services", {})
    assert set(service_icons) == set(services)
    for service, icon_data in service_icons.items():
        assert icon_data["service"].startswith("mdi:"), service
