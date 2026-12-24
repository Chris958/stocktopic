#!/usr/bin/env bash
# Keep the existing enable/disable/tcp entry point available after the upgrade.
set -euo pipefail
exec bash "$(dirname "$0")/upgrade_v019.sh" "$@"
