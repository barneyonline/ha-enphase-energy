#!/usr/bin/env bash
# Run inside ha-dev. Optional arguments are changed integration module paths.
set -euo pipefail
reports=$(mktemp -d)
trap 'rm -rf "$reports"' EXIT
export COVERAGE_FILE="$reports/.coverage"

python -m coverage run -m pytest -q tests/components/enphase_ev
python -m coverage report -m --fail-under=100
if (( $# )); then
    python -m coverage json -o "$reports/coverage.json"
    IFS=,
    python scripts/check_statement_coverage.py --report "$reports/coverage.json" --include="$*"
fi

PYTEST_PLUGINS=pytest_asyncio.plugin pytest -q tests/scripts
