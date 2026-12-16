#!/usr/bin/env bash
# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

# Run the live database tests (tests/live) against local containers.
#
#   scripts/live-tests.sh                  postgres, mysql, clickhouse, dremio
#   scripts/live-tests.sh postgres dremio  just these
#   KEEP=1 scripts/live-tests.sh           leave the containers running after
#
# Snowflake and Databricks have no container: name them in OBA_LIVE yourself,
# with their OBA_LIVE_* settings (docs/development.md, Live database tests).
# Extra pytest arguments go after "--": scripts/live-tests.sh mysql -- -k keys
set -euo pipefail

cd "$(dirname "$0")/.."
compose=(docker compose -f tests/live/compose.yml)

databases=()
while [[ $# -gt 0 && "$1" != "--" ]]; do
    databases+=("$1")
    shift
done
[[ "${1:-}" == "--" ]] && shift
if [[ ${#databases[@]} -eq 0 ]]; then
    databases=(postgres mysql clickhouse dremio)
fi

# Before starting them: a container that never turns healthy is stopped too.
if [[ -z "${KEEP:-}" ]]; then
    trap '"${compose[@]}" down' EXIT
fi
"${compose[@]}" up -d --wait "${databases[@]}"

OBA_LIVE="$(IFS=,; echo "${databases[*]}")" \
    uv run pytest tests/live -p no:cacheprovider -o addopts="-ra -q" "$@"
