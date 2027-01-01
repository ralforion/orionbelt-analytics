#!/usr/bin/env bash

# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

#
# Audit the dependency tree that actually ships for known advisories.
#
# Dependabot alerts scan the whole of uv.lock, dev group included, so its list
# is always wider than what a user installing the wheel is exposed to. This
# script is the narrower, blocking check: the production tree only.
#
# Why the flags are what they are:
#   --no-dev            the dev group never reaches a user
#   --no-emit-project   the project itself is not a third-party advisory target
#   --no-hashes         pip-audit cannot parse uv's --hash lines
#   --no-deps           the export is already fully resolved; re-resolving it
#                       would need network installs and defeat --disable-pip
#   --disable-pip       audit the locked versions, never whatever pip resolves
#
set -euo pipefail

# Advisories accepted as not reachable from this codebase, or as a deliberate
# risk while no fix exists. Each entry must mirror a Dependabot dismissal (when
# Dependabot raised one) and say why, so the list stays auditable rather than
# becoming a place vulnerabilities go to be forgotten.
#
# chromadb 1.5.9 -- four unpatched CVEs in the server HTTP API. Not reachable:
# src/graphrag/vector_store_chromadb.py uses the embedded PersistentClient and
# never starts or calls the server. Dismissed as not_used on 2026-08-31
# (alerts #17, #34, #35, #36). Drop these the moment chromadb ships a fix.
#
# orjson 3.12.0 -- four advisories with no fixed release (affected through
# 3.13.0, the latest). orjson is required by chromadb, so it cannot be removed.
# Accepted risk, not unreachable, since 2026-12-14:
#   - dumps() heap overflows (4404, 4406): src/chart_utils.py forces plotly's
#     JSON engine to the standard library, so chart data never reaches orjson.
#   - loads() key collision / use-after-free (4403, 4405): still reachable via
#     clickhouse-driver, which decodes ClickHouse JSON columns with orjson.
#     4405 needs a released memoryview, which that path does not pass.
# Dependabot raised them on 2026-12-22 once GitHub reviewed the GHSA entries;
# dismissed as tolerable_risk (alerts #119-#122). Remove these as soon as
# orjson ships a fix and the lock moves to it.
#
# pillow 13.0.0 -- CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9), no fixed release
# (affected through 13.0.0, the latest): ImageMath's integer divide and
# modulo crash on INT32_MIN / -1 from a crafted mode-I image. Not reachable:
# nothing in src/ imports PIL, let alone ImageMath. Dismissed as not_used on
# 2026-12-22 (alert #123). Drop it the moment Pillow ships a fix.
IGNORED=(
  PYSEC-2026-311   # CVE-2026-45829
  CVE-2026-45830
  CVE-2026-45831
  CVE-2026-45833
  PYSEC-2026-4403  # orjson, CVE-2026-111182
  PYSEC-2026-4404  # orjson, CVE-2026-111186
  PYSEC-2026-4405  # orjson, CVE-2026-111189
  PYSEC-2026-4406  # orjson, CVE-2026-120506
  CVE-2026-137940  # pillow, GHSA-rr9w-vmjp-9cg9
)

REQUIREMENTS="$(mktemp -t prod-requirements.XXXXXX)"
trap 'rm -f "$REQUIREMENTS"' EXIT

uv export --no-dev --no-emit-project --no-hashes \
  --format requirements-txt -o "$REQUIREMENTS" --quiet

ignore_args=()
for vuln in "${IGNORED[@]}"; do
  ignore_args+=(--ignore-vuln "$vuln")
done

echo "Auditing $(grep -c '==' "$REQUIREMENTS") production packages" \
     "(${#IGNORED[@]} advisories ignored, see script header)."

exec uv tool run pip-audit \
  --disable-pip --no-deps -r "$REQUIREMENTS" "${ignore_args[@]}"
