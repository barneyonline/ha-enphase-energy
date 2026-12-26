"""Regression tests for the optimized GitHub Actions test workflow."""

from __future__ import annotations

from pathlib import Path
import json
import os
import runpy
import shlex
import subprocess
import sys

import pytest

import yaml

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = "custom_components/enphase_ev/manifest.json"
CLASSIFIER = ROOT / "scripts/ci_manifest_metadata.py"
metadata_only = runpy.run_path(str(CLASSIFIER))["metadata_only"]


def _jobs() -> dict[str, object]:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    )
    return workflow["jobs"]


@pytest.mark.parametrize("matches", [True, False])
def test_minimum_version_check_uses_hacs(monkeypatch, matches):
    from types import ModuleType

    expected = json.loads((ROOT / "hacs.json").read_text())["homeassistant"]
    core = ModuleType("homeassistant.const")
    core.__version__ = expected if matches else "0.0.0"
    monkeypatch.setitem(sys.modules, "homeassistant.const", core)
    check = ROOT / "scripts/check_ha_version.py"
    if matches:
        runpy.run_path(str(check))
    else:
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(check))
        assert str(exc.value) == f"Expected Home Assistant {expected}, got 0.0.0"


def test_slow_jobs_use_path_classification_instead_of_precommit_gate() -> None:
    jobs = _jobs()

    assert "changes" in jobs
    assert "translation-regressions" not in jobs
    for name in (
        "pytest",
        "pytest-compatibility",
        "python314-diagnostics",
        "quality-scale",
        "script-tests",
    ):
        job = jobs[name]
        assert job["needs"] == "changes"
        assert job["if"].startswith("${{ needs.changes.outputs.")
    assert jobs["pytest-compatibility"]["if"] == jobs["pytest"]["if"]


@pytest.mark.parametrize(
    ("requested", "latest", "installed", "expected_status", "expected_error"),
    [
        pytest.param("", "2026.11.3", ("2026.11.3", "2026.11.3"), 0, "", id="stable"),
        pytest.param(
            "2026.12.0b2",
            "2026.11.3",
            ("2026.12.0b2", "2026.12.0b2"),
            0,
            "",
            id="requested-beta",
        ),
        pytest.param("", "2026.11.3", None, 42, "", id="missing-plugin"),
        pytest.param(
            "",
            "2026.11.3",
            ("2026.11.3", "2026.11.2"),
            1,
            "Home Assistant 2026.11.3 and test plugin 2026.11.2 differ",
            id="mismatched-pair",
        ),
        pytest.param(
            "2026.12.0b2",
            "2026.11.3",
            ("2026.11.3", "2026.11.3"),
            1,
            "Expected Home Assistant 2026.12.0b2, got 2026.11.3",
            id="wrong-release",
        ),
        pytest.param(
            "",
            "2026.12.0b2",
            ("2026.12.0b2", "2026.12.0b2"),
            1,
            "Expected a stable Home Assistant release, got 2026.12.0b2",
            id="unexpected-beta",
        ),
    ],
)
def test_compatibility_job_validates_the_exact_core_and_test_plugin(
    tmp_path, requested, latest, installed, expected_status, expected_error
):
    step = next(
        step
        for step in _jobs()["pytest-compatibility"]["steps"]
        if step.get("name") == "Install Home Assistant and matching test plugin"
    )
    assert step["env"]["COMPATIBILITY_CORE_VERSION"] == (
        "${{ inputs.compatibility_core_version }}"
    )
    command_log = tmp_path / "uv-commands"
    if installed:
        core_version, plugin_version = installed
        core = tmp_path / "homeassistant"
        core.mkdir()
        (core / "__init__.py").touch()
        (core / "const.py").write_text(f"__version__ = {core_version!r}\n")
        plugin = tmp_path / f"pytest_homeassistant-{plugin_version}.dist-info"
        plugin.mkdir()
        (plugin / "METADATA").write_text(
            f"Name: pytest-homeassistant\nVersion: {plugin_version}\n"
        )

    uv = tmp_path / "uv"
    uv.write_text("""#!/usr/bin/env bash
set -eu
printf '%s\\n' "$*" >> "$UV_COMMAND_LOG"
case "$2" in
  compile)
    read -r package
    test "$package" = homeassistant
    printf 'homeassistant==%s\\n' "$UV_TEST_LATEST"
    ;;
  install) exit "$UV_TEST_INSTALL_STATUS" ;;
  *) exit 1 ;;
esac
""")
    uv.chmod(0o755)
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"])),
            "UV_COMMAND_LOG": str(command_log),
            "UV_TEST_LATEST": latest,
            "UV_TEST_INSTALL_STATUS": "0" if installed else "42",
            "COMPATIBILITY_CORE_VERSION": requested,
        },
        capture_output=True,
        text=True,
    )

    commands = command_log.read_text().splitlines()
    selection = (
        []
        if requested
        else ["pip compile --no-deps --no-header --no-annotate --prerelease disallow -"]
    )
    expected = requested or latest
    assert commands == selection + [
        f"pip install --system --upgrade --prerelease explicit "
        f"homeassistant=={expected} pytest-homeassistant[bluetooth]=={expected}"
    ]
    assert result.returncode == expected_status, result.stderr
    if expected_error:
        assert expected_error in result.stderr
    if expected_status == 0:
        assert f"Home Assistant and test plugin {expected}" in result.stdout


def test_path_classification_exposes_both_sides_of_renames() -> None:
    changes_job = _jobs()["changes"]
    classify_step = next(
        step
        for step in changes_job["steps"]
        if step.get("name") == "Classify changed paths"
    )

    assert "git diff --name-only --no-renames" in classify_step["run"]


def test_path_classification_when_base_advances_after_checkout(tmp_path):
    """Keep the merge base when main advances after the PR checkout was made."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Workflow Test",
        "GIT_AUTHOR_EMAIL": "workflow@example.test",
        "GIT_COMMITTER_NAME": "Workflow Test",
        "GIT_COMMITTER_EMAIL": "workflow@example.test",
    }

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )

    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "--initial-branch=main")
    git(origin, "commit", "--allow-empty", "-m", "Initial main")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", origin.as_uri(), str(checkout))
    git(checkout, "switch", "-c", "feature")
    source = checkout / "custom_components/enphase_ev/example.py"
    source.parent.mkdir(parents=True)
    source.write_text("# Integration change\n")
    git(checkout, "add", ".")
    git(checkout, "commit", "-m", "Change integration")
    git(checkout, "switch", "main")
    git(checkout, "merge", "--no-ff", "feature", "-m", "PR merge")
    git(origin, "commit", "--allow-empty", "-m", "Advance main")

    step = next(
        step
        for step in _jobs()["changes"]["steps"]
        if step.get("name") == "Classify changed paths"
    )
    script = step["run"].replace("${{ github.event_name }}", "pull_request")
    script = script.replace("${{ github.base_ref }}", "main")
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=checkout,
        env={**env, "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert set(output.read_text().splitlines()) == {
        "integration=true",
        "diagnostics=true",
        "quality=true",
        "scripts=true",
    }
    assert (
        git(checkout, "rev-parse", "--is-shallow-repository").stdout.strip() == "false"
    )


@pytest.mark.parametrize("job_name", ["pytest", "pytest-compatibility"])
def test_integration_pytest_stops_after_ten_failures(job_name: str) -> None:
    command = next(
        step["run"]
        for step in _jobs()[job_name]["steps"]
        if "tests/components/enphase_ev" in step.get("run", "").split()
    )
    assert "--maxfail=10" in command.split()


def test_pytest_reuses_one_coverage_run_and_loads_only_required_plugins() -> None:
    pytest_job = _jobs()["pytest"]
    steps = pytest_job["steps"]
    test_step = next(step for step in steps if step.get("id") == "pytest")
    coverage_step = next(
        step for step in steps if step.get("id") == "targeted_coverage"
    )

    assert test_step["env"]["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    assert "pytest_cov.plugin" in test_step["env"]["PYTEST_PLUGINS"]
    assert "tests/scripts" not in test_step["run"]
    assert "coverage run" not in coverage_step["run"]
    assert "check_statement_coverage.py" in coverage_step["run"]
    assert "--cov-branch" in test_step["run"]
    assert "--cov-report=json" in test_step["run"]


def test_coverage_producer_tests_the_reported_head_and_keeps_other_merge_checks():
    jobs = _jobs()
    checkout = jobs["pytest"]["steps"][0]["with"]
    assert checkout["ref"] == (
        "${{ github.event_name == 'pull_request' && "
        "github.event.pull_request.head.sha || github.sha }}"
    )
    for name in ("changes", "pre-commit", "quality-scale", "python314-diagnostics"):
        assert "ref" not in jobs[name]["steps"][0]["with"]


def test_uv_caches_depend_only_on_dependency_inputs() -> None:
    for job in _jobs().values():
        for step in job.get("steps", []):
            if not isinstance(step, dict) or "astral-sh/setup-uv@" not in str(
                step.get("uses", "")
            ):
                continue
            dependency_glob = step.get("with", {}).get("cache-dependency-glob", "")
            assert ".github/workflows" not in dependency_glob


def test_duplicate_static_gates_have_single_ci_owners() -> None:
    jobs = _jobs()
    precommit_step = next(
        step
        for step in jobs["pre-commit"]["steps"]
        if step.get("name") == "Run pre-commit"
    )
    quality_commands = [step.get("run", "") for step in jobs["quality-scale"]["steps"]]

    assert precommit_step["env"]["SKIP"] == "codespell,mypy-enphase-ev"
    assert (
        sum("validate_quality_scale.py" in command for command in quality_commands) == 1
    )
    assert (
        sum(command.lstrip().startswith("mypy ") for command in quality_commands) == 1
    )


@pytest.mark.parametrize(
    ("job_name", "output_name"),
    [("pytest", "integration"), ("python314-diagnostics", "diagnostics")],
)
def test_runtime_dependency_inputs_trigger_their_jobs(job_name, output_name, tmp_path):
    """Run each runtime job when any of its dependency inputs changes."""
    jobs = _jobs()
    setup_uv = next(
        step
        for step in jobs[job_name]["steps"]
        if "astral-sh/setup-uv@" in step.get("uses", "")
    )
    step = next(
        step
        for step in jobs["changes"]["steps"]
        if step.get("name") == "Classify changed paths"
    )
    script = step["run"]
    script = script[script.index("set_output()") :]
    output = tmp_path / "outputs"
    for path in shlex.split(setup_uv["with"]["cache-dependency-glob"]):
        output.unlink(missing_ok=True)
        env = {**os.environ, "GITHUB_OUTPUT": str(output), "changed_files": path}
        subprocess.run(
            ["bash", "-c", script], env=env, check=True, capture_output=True, text=True
        )
        assert f"{output_name}=true" in output.read_text().splitlines(), path


@pytest.fixture
def manifest_repo(tmp_path, monkeypatch):
    """Build a real PR checkout so classification exercises Git and JSON values."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Workflow Test",
        "GIT_AUTHOR_EMAIL": "workflow@example.test",
        "GIT_COMMITTER_NAME": "Workflow Test",
        "GIT_COMMITTER_EMAIL": "workflow@example.test",
    }

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "--initial-branch=main")
    manifest = origin / MANIFEST
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes((ROOT / MANIFEST).read_bytes())
    source = manifest.with_name("example.py")
    source.write_text("# Integration source\n")
    helper = origin / "scripts/ci_manifest_metadata.py"
    helper.parent.mkdir()
    helper.write_bytes(CLASSIFIER.read_bytes())
    git(origin, "add", ".")
    git(origin, "commit", "-m", "Initial main")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", origin.as_uri(), str(checkout))
    git(checkout, "switch", "-c", "feature")
    monkeypatch.chdir(checkout)

    def commit():
        git(checkout, "add", "-A")
        git(checkout, "commit", "-m", "PR change", "--allow-empty")

    def classify(event="pull_request"):
        step = next(
            step
            for step in _jobs()["changes"]["steps"]
            if step.get("name") == "Classify changed paths"
        )
        script = step["run"].replace("${{ github.event_name }}", event)
        script = script.replace("${{ github.base_ref }}", "main")
        output = tmp_path / "outputs"
        output.unlink(missing_ok=True)
        subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", script],
            cwd=checkout,
            env={**env, "GITHUB_OUTPUT": str(output)},
            check=True,
            capture_output=True,
            text=True,
        )
        return dict(line.split("=", 1) for line in output.read_text().splitlines())

    return checkout, origin, git, commit, classify


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("categories", ["energy"]),
        ("codeowners", ["@example"]),
        ("documentation", "https://example.test/docs"),
        ("issue_tracker", "https://example.test/issues"),
        ("version", "99.0.0"),
        ("version", "99.0.0b1"),
    ],
)
def test_metadata_manifest_changes_skip_runtime_tests(manifest_repo, key, value):
    checkout, _, _, commit, classify = manifest_repo
    path = checkout / MANIFEST
    manifest = json.loads(path.read_text())
    manifest[key] = value
    path.write_text(json.dumps(manifest))
    (checkout / "CHANGELOG.md").write_text("Describe metadata change.\n")
    commit()

    assert metadata_only("origin/main") is True
    assert classify() == {
        "integration": "false",
        "diagnostics": "false",
        "quality": "true",
        "scripts": "false",
    }


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("requirements", ["package==1.0"]),
        ("config_flow", False),
        ("config_flow", 1),
        ("dependencies", ["mqtt"]),
        ("after_dependencies", []),
        ("zeroconf", ["_example._tcp.local."]),
        ("unknown_future_key", True),
    ],
)
def test_runtime_manifest_fields_keep_full_suite(manifest_repo, key, value):
    checkout, _, _, commit, classify = manifest_repo
    path = checkout / MANIFEST
    manifest = json.loads(path.read_text())
    manifest.update({"categories": ["energy"], "version": "99.0.0", key: value})
    path.write_text(json.dumps(manifest))
    commit()

    assert metadata_only("origin/main") is False
    assert classify()["integration"] == "true"


@pytest.mark.parametrize("side", ["base", "head"])
@pytest.mark.parametrize("version", [None, 42, False, "", " "])
def test_missing_or_malformed_version_values_keep_runtime_tests(
    manifest_repo, side, version
):
    checkout, origin, git, commit, classify = manifest_repo
    if side == "base":
        path = origin / MANIFEST
        manifest = json.loads(path.read_text())
        manifest["version"] = version
        path.write_text(json.dumps(manifest))
        git(origin, "add", MANIFEST)
        git(origin, "commit", "-m", "Set malformed base version")
        git(checkout, "fetch", "origin", "main")
        git(checkout, "reset", "--hard", "origin/main")

    path = checkout / MANIFEST
    manifest = json.loads(path.read_text())
    manifest["version"] = "99.0.0" if side == "base" else version
    path.write_text(json.dumps(manifest))
    commit()

    assert metadata_only("origin/main") is False
    assert classify()["integration"] == "true"


@pytest.mark.parametrize("content", ["{", "[]", "null", "42", b"\xff"])
def test_invalid_manifests_keep_runtime_tests(manifest_repo, content):
    checkout, _, _, commit, classify = manifest_repo
    (checkout / MANIFEST).write_bytes(
        content if isinstance(content, bytes) else content.encode()
    )
    commit()

    assert metadata_only("origin/main") is False
    assert classify()["integration"] == "true"


@pytest.mark.parametrize("key,expected", [("documentation", False), ("version", True)])
def test_manifest_field_removal(manifest_repo, key, expected):
    checkout, _, _, commit, classify = manifest_repo
    path = checkout / MANIFEST
    manifest = json.loads(path.read_text())
    del manifest[key]
    path.write_text(json.dumps(manifest))
    commit()

    assert metadata_only("origin/main") is not expected
    assert classify()["integration"] == str(expected).lower()


@pytest.mark.parametrize("operation", ["add", "delete", "rename"])
def test_manifest_additions_deletions_and_renames_keep_tests(manifest_repo, operation):
    checkout, origin, git, commit, classify = manifest_repo
    path = checkout / MANIFEST
    if operation == "add":
        git(origin, "rm", MANIFEST)
        git(origin, "commit", "-m", "Remove base manifest")
        git(checkout, "fetch", "origin", "main")
        git(checkout, "reset", "--hard", "origin/main")
        path.write_bytes((ROOT / MANIFEST).read_bytes())
    elif operation == "delete":
        path.unlink()
    else:
        path.rename(path.with_name("old_manifest.json"))
    commit()

    assert metadata_only("origin/main") is False
    assert classify()["integration"] == "true"


@pytest.mark.parametrize(
    ("key", "value"), [("categories", ["energy"]), ("version", "99.0.0")]
)
@pytest.mark.parametrize(
    "path",
    [
        "custom_components/enphase_ev/example.py",
        "tests/components/enphase_ev/test_example.py",
        "custom_components/enphase_ev/strings.json",
        "custom_components/enphase_ev/translations/fr.json",
        "devtools/docker/requirements-dev.txt",
        ".coveragerc",
    ],
)
def test_metadata_with_other_runtime_changes_keeps_tests(
    manifest_repo, path, key, value
):
    checkout, _, _, commit, classify = manifest_repo
    manifest_path = checkout / MANIFEST
    manifest = json.loads(manifest_path.read_text())
    manifest[key] = value
    manifest_path.write_text(json.dumps(manifest))
    changed = checkout / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    with changed.open("a") as stream:
        stream.write("\n")
    commit()

    assert classify()["integration"] == "true"


@pytest.mark.parametrize("version_bump", [False, True])
@pytest.mark.parametrize(
    "paths",
    [
        (".github/workflows/tests.yml",),
        (".github/workflows/coverage-reporting.yml",),
        ("scripts/ci_manifest_metadata.py",),
        ("tests/scripts/test_ci_workflow.py",),
        ("tests/scripts/test_coverage_attribution.cjs",),
        ("tests/scripts/test_live_power_card.cjs",),
        (
            ".github/workflows/tests.yml",
            "scripts/ci_manifest_metadata.py",
            "tests/scripts/test_ci_workflow.py",
        ),
    ],
)
def test_classifier_and_test_workflow_changes_use_script_tests(
    manifest_repo, paths, version_bump
):
    checkout, _, _, commit, classify = manifest_repo
    if version_bump:
        path = checkout / MANIFEST
        manifest = json.loads(path.read_text())
        manifest["version"] = "99.0.0"
        path.write_text(json.dumps(manifest))
        (checkout / "CHANGELOG.md").write_text("Release version bump.\n")
    for name in paths:
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write("\n")
    commit()

    assert classify() == {
        "integration": "false",
        "diagnostics": "false",
        "quality": "true",
        "scripts": "true",
    }


def test_path_classification_keeps_early_matches_in_large_diffs(manifest_repo):
    checkout, _, _, commit, classify = manifest_repo
    workflow = checkout / ".github/workflows/tests.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("# Test workflow change\n")
    manifest = checkout / MANIFEST
    metadata = json.loads(manifest.read_text())
    metadata["version"] = "99.0.0"
    manifest.write_text(json.dumps(metadata))
    docs = checkout / "docs"
    docs.mkdir()
    # Keep writing changed paths after grep finds the workflow near the start.
    for index in range(1024):
        (docs / f"{index:04d}-{'x' * 180}.md").touch()
    commit()

    assert classify() == {
        "integration": "false",
        "diagnostics": "false",
        "quality": "true",
        "scripts": "true",
    }


def test_cross_group_source_rename_keeps_runtime_tests(manifest_repo):
    checkout, _, _, commit, classify = manifest_repo
    (checkout / "custom_components/enphase_ev/example.py").rename(
        checkout / "example.md"
    )
    commit()

    assert classify()["integration"] == "true"
    assert classify()["diagnostics"] == "true"


def test_manifest_comparison_uses_merge_base_when_main_advances(manifest_repo):
    checkout, origin, git, commit, classify = manifest_repo
    path = checkout / MANIFEST
    manifest = json.loads(path.read_text())
    manifest["requirements"] = ["package==1.0"]
    path.write_text(json.dumps(manifest))
    commit()
    # Main independently acquires the same runtime change after PR checkout.
    # Comparing branch tips would hide that change from the classifier.
    (origin / MANIFEST).write_text(json.dumps(manifest))
    git(origin, "add", ".")
    git(origin, "commit", "-m", "Advance main with same dependency")
    git(checkout, "fetch", "origin", "main")

    assert metadata_only("origin/main") is False
    assert classify()["integration"] == "true"


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_non_pr_events_keep_all_jobs(manifest_repo, event):
    *_, classify = manifest_repo
    assert set(classify(event).values()) == {"true"}


@pytest.mark.parametrize("base_ref,expected", [("origin/main", 0), ("missing", 1)])
def test_manifest_classifier_command_line(
    manifest_repo, monkeypatch, base_ref, expected
):
    monkeypatch.setattr(sys, "argv", [str(CLASSIFIER), "--base-ref", base_ref])
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(CLASSIFIER), run_name="__main__")
    assert raised.value.code == expected


def test_pytest_context_is_stable_when_the_single_lane_is_skipped():
    job = _jobs()["pytest"]
    assert job["name"] == "pytest"
    assert "strategy" not in job
    python_versions = [
        step["with"]["python-version"]
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert python_versions == ["3.14"]


@pytest.mark.parametrize(
    "path",
    [
        "custom_components/enphase_ev/example.py",
        "tests/components/enphase_ev/test_example.py",
    ],
)
def test_integration_changes_also_run_required_script_checks(
    manifest_repo, path: str
) -> None:
    checkout, _, _, commit, classify = manifest_repo
    target = checkout / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# Runtime or component-test change\n")
    commit()
    assert classify()["scripts"] == "true"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("custom_components/enphase_ev/brand/renamed.png", "true"),
        ("docs/images/renamed.jpg", "true"),
        ("docs/architecture.md", "false"),
    ],
)
def test_artwork_changes_run_script_tests(manifest_repo, path, expected):
    checkout, _, _, commit, classify = manifest_repo
    target = checkout / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()
    commit()
    assert classify()["scripts"] == expected
