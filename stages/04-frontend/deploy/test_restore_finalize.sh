#!/usr/bin/env bash
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=restore-stop.sh
. "$HERE/restore-stop.sh"
# shellcheck source=restore-finalize.sh
. "$HERE/restore-finalize.sh"
RESTORE_COLLECTION_HELPER="$HERE/restore-collection.py"

tmp=$(mktemp -d)
RUN_ID=powersystem-20261207T000000Z
PROJECT=powersystem-restore-123
ARCHIVE="$tmp/$RUN_ID.tar.gz.gpg"
MANIFEST="$ARCHIVE.manifest.json"
RECEIPT="$ARCHIVE.restore-verified.json"
PHASE_LOG="$tmp/phases.ndjson"
STATE="$tmp/state.json"
STOP_LOG="$tmp/stop.log"
DSN="$tmp/dsn"

cleanup() {
  rm -rf -- "$tmp"
}
trap cleanup EXIT

FAKE_ERROR=""
FAKE_STOP_FAIL=0
docker() {
  local joined="$*"
  case "$1 $2" in
    "ps -aq")
      if [ "$FAKE_ERROR" = ps ]; then return 3; fi
      if [[ "$joined" == *"com.docker.compose.project=$PROJECT"* ]]; then printf 'abcdef123456\n'; fi
      if [[ "$joined" == *"powersystem.cap.restore=$PROJECT"* ]]; then printf 'abcdef654321\n'; fi
      return 0
      ;;
    "stop --time")
      if [ "$FAKE_STOP_FAIL" = 1 ]; then return 1; fi
      return 0
      ;;
  esac
  return 0
}

prepare() {
  mkdir -p "$tmp/staging"
  printf 'payload' > "$tmp/staging/data.bin"
  (cd "$tmp/staging" && sha256sum ./data.bin > SHA256SUMS)
  printf 'archive-bytes' > "$ARCHIVE"
  python3 "$HERE/backup-collection-manifest.py" --archive "$ARCHIVE" \
    --sha256sums "$tmp/staging/SHA256SUMS" --run-id "$RUN_ID" --output "$MANIFEST" >/dev/null
  python3 "$HERE/restore-collection.py" check-manifest --archive "$ARCHIVE" \
    --manifest "$MANIFEST" --run-id "$RUN_ID" --state-out "$STATE" >/dev/null
  : > "$PHASE_LOG"
  chmod 600 "$PHASE_LOG"
  local name
  for name in archive_binding inner_sha256sums sha256sums_content config_required \
              fresh_project pinned_images internal_network no_host_ports \
              postgres_restore tdengine_restore queue_integrity; do
    python3 "$RESTORE_COLLECTION_HELPER" phase --log "$PHASE_LOG" \
      --name "$name" --status passed --detail fixture >/dev/null
  done
  printf 'secret-dsn' > "$DSN"
}

reset_case() {
  rm -f -- "$RECEIPT" "$STATE" "$STOP_LOG" "$PHASE_LOG" "$DSN"
  : > "$PHASE_LOG"
  chmod 600 "$PHASE_LOG"
  local name
  for name in archive_binding inner_sha256sums sha256sums_content config_required \
              fresh_project pinned_images internal_network no_host_ports \
              postgres_restore tdengine_restore queue_integrity; do
    python3 "$RESTORE_COLLECTION_HELPER" phase --log "$PHASE_LOG" \
      --name "$name" --status passed --detail fixture >/dev/null
  done
  python3 "$HERE/restore-collection.py" check-manifest --archive "$ARCHIVE" \
    --manifest "$MANIFEST" --run-id "$RUN_ID" --state-out "$STATE" >/dev/null
}

prepare

# success path: stop, dsn removal, one receipt
RESTORE_STOP_LOG="$STOP_LOG"
if finalize_restore "$ARCHIVE" "$RUN_ID" "$PROJECT" "$DSN" "$STATE" "$PHASE_LOG" "$RECEIPT" "$RESTORE_COLLECTION_HELPER" > "$tmp/out" 2>&1; then
  rc=0
else
  rc=$?
fi
if [ "$rc" != 0 ]; then cat "$tmp/out" >&2; echo "finalize rc=$rc" >&2; exit 1; fi
[ -f "$RECEIPT" ]
[ ! -e "$DSN" ]
grep -Fq '"format": "powersystem-restore-verification/v1"' "$RECEIPT"
grep -Fq '"collection_manifest_sha256":' "$RECEIPT"
grep -Fxq 'restore_stopped_container=abcdef123456' "$STOP_LOG"
grep -Fxq 'restore_stopped_container=abcdef654321' "$STOP_LOG"
grep -Fq 'stop_and_cleanup' "$RECEIPT"
! grep -Fq 'secret-dsn' "$RECEIPT"
! grep -Fq 'secret-dsn' "$STOP_LOG"

# a second finalize must not overwrite the published receipt
first_sha=$(sha256sum "$RECEIPT" | cut -d' ' -f1)
if finalize_restore "$ARCHIVE" "$RUN_ID" "$PROJECT" "$DSN" "$STATE" "$PHASE_LOG" "$RECEIPT" "$RESTORE_COLLECTION_HELPER" > "$tmp/out2" 2>&1; then
  echo 'second finalize unexpectedly succeeded' >&2; exit 1
fi
[ "$(sha256sum "$RECEIPT" | cut -d' ' -f1)" = "$first_sha" ]
grep -Fq 'restore_finalize=receipt_publish_failed' "$tmp/out2"

# stop failure: no receipt
reset_case
printf 'secret-dsn' > "$DSN"
FAKE_STOP_FAIL=1
if finalize_restore "$ARCHIVE" "$RUN_ID" "$PROJECT" "$DSN" "$STATE" "$PHASE_LOG" "$RECEIPT" "$RESTORE_COLLECTION_HELPER" > "$tmp/out3" 2>&1; then
  echo 'stop failure unexpectedly finalized' >&2; exit 1
fi
[ ! -e "$RECEIPT" ]
grep -Fq 'restore_finalize=stop_failed' "$tmp/out3"
grep -Fq 'restore_containers_stopped=false' "$tmp/out3"
FAKE_STOP_FAIL=0

# dsn cleanup failure: no receipt
reset_case
printf 'secret-dsn' > "$DSN"
rm() {
  if [[ "$*" == *"$DSN"* ]]; then return 1; fi
  command rm "$@"
}
if finalize_restore "$ARCHIVE" "$RUN_ID" "$PROJECT" "$DSN" "$STATE" "$PHASE_LOG" "$RECEIPT" "$RESTORE_COLLECTION_HELPER" > "$tmp/out4" 2>&1; then
  echo 'dsn cleanup failure unexpectedly finalized' >&2; exit 1
fi
unset -f rm
[ ! -e "$RECEIPT" ]
grep -Fq 'restore_dsn_cleanup_failed=true' "$tmp/out4"

# INT on the trap path: exit 130, never a receipt
reset_case
cat > "$tmp/signal_case.sh" <<'EOS'
set -euo pipefail
. "$1/restore-stop.sh"
. "$1/restore-finalize.sh"
RESTORE_COLLECTION_HELPER="$1/restore-collection.py"
PHASE_LOG="$2/phases.ndjson"
docker() {
  case "$1 $2" in
    "ps -aq") if [[ "$*" == *"com.docker.compose.project="* ]]; then printf 'abcdef123456\n'; fi; return 0 ;;
    "stop --time") return 0 ;;
  esac
  return 0
}
install_restore_stop_traps powersystem-restore-123
kill -INT $$
EOS
set +e
bash "$tmp/signal_case.sh" "$HERE" "$tmp" > "$tmp/out5" 2>&1
rc=$?
set -e
[ "$rc" = 130 ]
[ ! -e "$RECEIPT" ]

printf 'FINALIZE_OK\n'