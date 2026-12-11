#!/usr/bin/env bash
set -uo pipefail
if [ -n "${R6_TRACE:-}" ]; then set -x; fi
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
. "$HERE/restore-stop.sh"
. "$HERE/restore-finalize.sh"
install_restore_stop_traps "$R6_PROJECT"
finalize_restore "$R6_ARCHIVE" "$R6_RUN_ID" "$R6_PROJECT" "$R6_DSN" "$R6_STATE" \
  "$R6_PHASE_LOG" "$R6_RECEIPT" "$HERE/restore-collection.py"