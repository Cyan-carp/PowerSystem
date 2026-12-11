#!/usr/bin/env bash
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=restore-stop.sh
. "$HERE/restore-stop.sh"

tmp=$(mktemp -d)
cleanup() {
  rm -f -- "$tmp/args" "$tmp/out" "$tmp/dsn"
  rmdir -- "$tmp" 2>/dev/null || true
}
trap cleanup EXIT

docker() {
  local joined="$*"
  case "$1 $2" in
    "ps -aq")
      printf '%s\n' "$joined" >> "$CAPTURE"
      if [ "${FAKE_ERROR:-}" = ps ]; then return 3; fi
      if [ "${FAKE_MODE:-}" = containers ] && [[ "$joined" == *com.docker.compose.project* ]]; then
        printf 'id-project\n'
      fi
      if [ "${FAKE_MODE:-}" = extra ] && [[ "$joined" == *powersystem.cap.restore* ]]; then
        printf 'id-extra\n'
      fi
      return 0
      ;;
    "stop --time")
      if [ "${FAKE_STOP_FAIL:-0}" = 1 ]; then return 1; fi
      return 0
      ;;
  esac
  return 0
}

run_case() {
  local mode="$1" expected="$2" error="${3:-}" stop_fail="${4:-0}"
  FAKE_MODE="$mode"
  FAKE_ERROR="$error"
  FAKE_STOP_FAIL="$stop_fail"
  CAPTURE="$tmp/args"
  printf 'secret' > "$tmp/dsn"
  if stop_owned_containers "powersystem-restore-123" "$tmp/dsn" > "$tmp/out" 2>&1; then
    rc=0
  else
    rc=$?
  fi
  if [ "$rc" != "$expected" ]; then
    echo "mode=$mode expected=$expected actual=$rc" >&2
    cat "$tmp/out" >&2
    exit 1
  fi
  if [ "$expected" = 0 ]; then
    grep -Fq 'restore_containers_stopped=true' "$tmp/out"
    [ ! -e "$tmp/dsn" ]
  else
    grep -Fq 'restore_containers_stopped=false' "$tmp/out"
  fi
}

rm -f "$tmp/args"
run_case none 0
grep -Fq 'label=com.docker.compose.project=powersystem-restore-123' "$tmp/args"
grep -Fq 'label=powersystem.cap.restore=powersystem-restore-123' "$tmp/args"
run_case containers 0
run_case extra 0
run_case containers 1 none 1
grep -Fq 'restore_stop_failed=id-project' "$tmp/out"
run_case containers 1 ps 0
grep -Fq 'restore_stop_query_failed=project' "$tmp/out"

FAKE_MODE=none
FAKE_ERROR=""
FAKE_STOP_FAIL=0
printf 'secret' > "$tmp/dsn"
if ( restore_on_exit 0 powersystem-restore-123 "$tmp/dsn" ) > "$tmp/out" 2>&1; then
  rc=0
else
  rc=$?
fi
[ "$rc" = 0 ]
grep -Fq 'restore_containers_stopped=true' "$tmp/out"
[ ! -e "$tmp/dsn" ]

FAKE_MODE=containers
FAKE_STOP_FAIL=1
printf 'secret' > "$tmp/dsn"
if ( restore_on_exit 7 powersystem-restore-123 "$tmp/dsn" ) > "$tmp/out" 2>&1; then
  rc=0
else
  rc=$?
fi
[ "$rc" = 1 ]
grep -Fq 'restore_stop_failed=id-project' "$tmp/out"
grep -Fq 'restore_containers_stopped=false' "$tmp/out"

FAKE_MODE=none
FAKE_ERROR=""
FAKE_STOP_FAIL=0
printf 'secret' > "$tmp/dsn"
if ( restore_on_exit 130 powersystem-restore-123 "$tmp/dsn" ) > "$tmp/out" 2>&1; then
  rc=0
else
  rc=$?
fi
[ "$rc" = 130 ]
grep -Fq 'restore_containers_stopped=true' "$tmp/out"
[ ! -e "$tmp/dsn" ]
printf 'STOP_OK\n'
