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

# Afterwards, only what this run started is undone: a container it created
# is removed, one it started from stopped is stopped again, and one already
# running -- kept by an earlier KEEP=1 run, say -- is left alone. The trap is
# set before starting them, so a container that never turns healthy is
# undone too.
existing=" $("${compose[@]}" ps --all --services | tr '\n' ' ') "
running=" $("${compose[@]}" ps --services --status running | tr '\n' ' ') "
undo() {
    local service
    for service in "${databases[@]}"; do
        if [[ "$existing" != *" $service "* ]]; then
            "${compose[@]}" rm --force --stop --volumes "$service" >/dev/null 2>&1
        elif [[ "$running" != *" $service "* ]]; then
            "${compose[@]}" stop "$service" >/dev/null 2>&1
        fi
    done
    # The network goes when no container of the project is left.
    if [[ -z "$("${compose[@]}" ps --all --quiet)" ]]; then
        "${compose[@]}" down >/dev/null 2>&1
    fi
}
if [[ -z "${KEEP:-}" ]]; then
    trap undo EXIT
fi
"${compose[@]}" up -d --wait "${databases[@]}"

OBA_LIVE="$(IFS=,; echo "${databases[*]}")" \
    uv run pytest tests/live -p no:cacheprovider -o addopts="-ra -q" "$@"
