#!/usr/bin/env bash
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=restore-project-guard.sh
. "$HERE/restore-project-guard.sh"

tmp=$(mktemp -d)
cleanup() {
  rm -f -- "$tmp/args"
  rmdir -- "$tmp" 2>/dev/null || true
}
trap cleanup EXIT

docker() {
  local joined="$*"
  case "$1 $2" in
    "ps -aq")
      if [ "${FAKE_ERROR:-}" = ps ]; then return 3; fi
      if [ "${FAKE_MODE:-none}" = container ]; then printf 'container-id\n'; fi
      return 0
      ;;
    "network ls")
      if [ "${FAKE_ERROR:-}" = network ]; then return 3; fi
      printf '%s\n' "$joined" > "$CAPTURE"
      if [ "${FAKE_MODE:-none}" = network ]; then printf 'network-id\n'; fi
      return 0
      ;;
    "volume ls")
      if [ "${FAKE_ERROR:-}" = volume ]; then return 3; fi
      if [ "${FAKE_MODE:-none}" = volume ]; then printf '%s_data\n' "$FAKE_PROJECT"; fi
      return 0
      ;;
  esac
  return 0
}

check() {
  local mode="$1" expected="$2"
  FAKE_MODE="$mode"
  FAKE_ERROR=""
  FAKE_PROJECT="powersystem-restore-123"
  CAPTURE="$tmp/args"
  if project_is_fresh "powersystem-restore-123"; then
    actual=0
  else
    actual=$?
  fi
  if [ "$actual" != "$expected" ]; then
    echo "mode=$mode expected=$expected actual=$actual" >&2
    exit 1
  fi
}

check none 0
check container 1
check network 1
grep -Fq 'name=^powersystem-restore-123_default$' "$tmp/args"
check volume 1

check_error() {
  local which="$1" expected="$2"
  FAKE_MODE=none
  FAKE_ERROR="$which"
  FAKE_PROJECT="powersystem-restore-123"
  CAPTURE="$tmp/args"
  if project_is_fresh "powersystem-restore-123"; then
    actual=0
  else
    actual=$?
  fi
  if [ "$actual" != "$expected" ]; then
    echo "error=$which expected=$expected actual=$actual" >&2
    exit 1
  fi
}
check_error ps 2
check_error network 2
check_error volume 2
printf 'GUARD_OK\n'
