#!/usr/bin/env bash
# Stop only containers owned by one restore project. Never remove volumes or files.

stop_owned_containers() {
  local project="$1" dsn="${2:-}" failed=0 ids="" extra="" id
  if ! ids=$(docker ps -aq --filter "label=com.docker.compose.project=$project" 2>/dev/null); then
    echo 'restore_stop_query_failed=project'
    failed=1
    ids=""
  fi
  if ! extra=$(docker ps -aq --filter "label=powersystem.cap.restore=$project" 2>/dev/null); then
    echo 'restore_stop_query_failed=owned_label'
    failed=1
    extra=""
  fi
  for id in $ids $extra; do
    if ! docker stop --time 30 "$id" >/dev/null 2>&1; then
      echo "restore_stop_failed=$id"
      failed=1
    else
      echo "restore_stopped_container=$id"
    fi
  done
  if [ -n "$dsn" ]; then
    if ! rm -f -- "$dsn"; then
      echo 'restore_dsn_cleanup_failed=true'
      failed=1
    fi
  fi
  if [ "$failed" -eq 0 ]; then
    echo 'restore_containers_stopped=true'
  else
    echo 'restore_containers_stopped=false'
  fi
  return "$failed"
}

RESTORE_PROJECT=""
RESTORE_DSN=""
RESTORE_OWNED_STOPPED=0

restore_on_exit() {
  local rc="$1" project="$2" dsn="${3:-}"
  trap - EXIT INT TERM
  if declare -F restore_finalize_cancel >/dev/null 2>&1; then
    restore_finalize_cancel
  fi
  if [ "$rc" -ne 0 ] && declare -F restore_commit_completed >/dev/null 2>&1; then
    if restore_commit_completed; then
      echo 'restore_commit_completed_before_signal=true'
      rc=0
    fi
  fi
  if [ -n "$project" ] && [ "$RESTORE_OWNED_STOPPED" != 1 ] \
     && declare -F stop_owned_containers >/dev/null 2>&1; then
    stop_owned_containers "$project" "$dsn" || rc=1
  fi
  exit "$rc"
}

install_restore_stop_traps() {
  RESTORE_PROJECT="$1"
  trap 'restore_on_exit "$?" "$RESTORE_PROJECT" "$RESTORE_DSN"' EXIT
  trap 'restore_on_exit 130 "$RESTORE_PROJECT" "$RESTORE_DSN"' INT
  trap 'restore_on_exit 143 "$RESTORE_PROJECT" "$RESTORE_DSN"' TERM
}
