#!/usr/bin/env bash
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=restore-stop.sh
. "$HERE/restore-stop.sh"
# shellcheck source=restore-finalize.sh
. "$HERE/restore-finalize.sh"
RESTORE_COLLECTION_HELPER="$HERE/restore-collection.py"
BACKUP_COLLECTION_HELPER="$HERE/backup-collection-manifest.py"

RUN_ID=powersystem-20261207T020304Z
PROJECT=powersystem-restore-1796609999
TMP=$(mktemp -d)
ARCHIVE="$TMP/${RUN_ID}.tar.gz.gpg"
MANIFEST="$ARCHIVE.manifest.json"
RECEIPT="$ARCHIVE.restore-verified.json"
TEMP_RECEIPT="$TMP/.$(basename "$RECEIPT").tmp"
DIGEST="$TMP/receipt-digest.txt"
PHASE_LOG="$TMP/phases.ndjson"
STATE="$TMP/state.json"
STOP_LOG="$TMP/stop.log"
RESTORE_STOP_LOG="$STOP_LOG"
DSN="$TMP/dsn"
OUT="$TMP/out"
HOLD="$TMP/hold"
AUX="$TMP/aux"
mkdir -p "$AUX"
cp "$HERE/test_signal_sitecustomize.py" "$AUX/sitecustomize.py"
to_py_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi
}
AUX_PY=$(to_py_path "$AUX")
PARENT=""
LAUNCHER=""
FAKE_STOP_FAIL=0
R6_PID_PREFIX=""
R6_HOLD_PHASE="none"
R6_FAIL_PHASE=""

cleanup() {
  rm -rf -- "$TMP"
}
trap cleanup EXIT

docker() {
  case "$1 $2" in
    "ps -aq")
      if [ "$FAKE_STOP_FAIL" = 1 ]; then return 3; fi
      if [[ "$*" == *"com.docker.compose.project=$PROJECT"* ]]; then printf 'abcdef123456\n'; fi
      if [[ "$*" == *"powersystem.cap.restore=$PROJECT"* ]]; then printf 'abcdef654321\n'; fi
      return 0
      ;;
    "stop --time")
      if [ "$FAKE_STOP_FAIL" = 1 ]; then return 1; fi
      return 0
      ;;
  esac
  return 0
}

die() {
  echo "SIGNAL_FAIL: $*" >&2
  exit 1
}

build_fixture() {
docker_shim="$TMP/bin/docker"
mkdir -p "$TMP/bin"
cat > "$docker_shim" <<'EOS'
#!/usr/bin/env bash
case "$1 $2" in
  "ps -aq")
    if [ "${FAKE_STOP_FAIL:-0}" = 1 ]; then exit 3; fi
    if printf '%s' "$*" | grep -q "com.docker.compose.project=${PROJECT}"; then printf 'abcdef123456\n'; fi
    if printf '%s' "$*" | grep -q "powersystem.cap.restore=${PROJECT}"; then printf 'abcdef654321\n'; fi
    exit 0
    ;;
  "stop --time")
    if [ "${FAKE_STOP_FAIL:-0}" = 1 ]; then exit 1; fi
    exit 0
    ;;
esac
exit 0
EOS
chmod +x "$docker_shim"
  mkdir -p "$TMP/staging"
  printf 'payload' > "$TMP/staging/data.bin"
  (cd "$TMP/staging" && sha256sum ./data.bin > SHA256SUMS)
  printf 'archive-bytes' > "$ARCHIVE"
  python3 "$BACKUP_COLLECTION_HELPER" --archive "$ARCHIVE" \
    --sha256sums "$TMP/staging/SHA256SUMS" --run-id "$RUN_ID" --output "$MANIFEST" >/dev/null
  python3 "$RESTORE_COLLECTION_HELPER" check-manifest --archive "$ARCHIVE" \
    --manifest "$MANIFEST" --run-id "$RUN_ID" --state-out "$STATE" >/dev/null
}

seed_phases() {
  : > "$PHASE_LOG"
  chmod 600 "$PHASE_LOG"
  local name
  for name in archive_binding inner_sha256sums sha256sums_content config_required \
              fresh_project pinned_images internal_network no_host_ports \
              postgres_restore tdengine_restore queue_integrity; do
    python3 "$RESTORE_COLLECTION_HELPER" phase --log "$PHASE_LOG" \
      --name "$name" --status passed --detail fixture >/dev/null
  done
}

reset_case() {
  rm -f -- "$RECEIPT" "$STATE" "$STOP_LOG" "$PHASE_LOG" "$DSN" "$TEMP_RECEIPT" "$DIGEST" "$OUT"
  rm -f -- "$TMP"/*.pid
  RESTORE_OWNED_STOPPED=0
  RESTORE_COMMIT=0
  RESTORE_RECEIPT_PATH=""
  RESTORE_RECEIPT_TEMP=""
  RESTORE_RECEIPT_DIGEST=""
  FAKE_STOP_FAIL=0
  R6_FAIL_PHASE=""
  printf 'secret-dsn' > "$DSN"
  seed_phases
  python3 "$RESTORE_COLLECTION_HELPER" check-manifest --archive "$ARCHIVE" \
    --manifest "$MANIFEST" --run-id "$RUN_ID" --state-out "$STATE" >/dev/null
}

start_case() {
  local hold="$1" prefix="$2"
  rm -f -- "$TMP/$prefix.pid" "$TMP/$prefix.case.pid" "$TMP/$prefix.case.status" "$OUT"
  (
    export PYTHONPATH="$AUX_PY" R6_HOLD_COMMAND="$hold" \
           R6_HOLD_PID_FILE="$(to_py_path "$TMP/$prefix.pid")" \
           R6_HOLD_RELEASE="$(to_py_path "$TMP/$prefix.release")" \
           R6_CASE_DIR="$HERE" R6_LAUNCH_PID_FILE="$(to_py_path "$TMP/$prefix.case.pid")" \
           R6_LAUNCH_STATUS="$(to_py_path "$TMP/$prefix.case.status")" \
           R6_ARCHIVE="$ARCHIVE" R6_RUN_ID="$RUN_ID" R6_PROJECT="$PROJECT" \
           R6_DSN="$DSN" R6_STATE="$STATE" R6_PHASE_LOG="$PHASE_LOG" \
           R6_RECEIPT="$RECEIPT" RESTORE_STOP_LOG="$RESTORE_STOP_LOG" \
           RESTORE_COLLECTION_HELPER="$RESTORE_COLLECTION_HELPER" PHASE_LOG="$PHASE_LOG" \
           PATH="$TMP/bin:$PATH" PROJECT="$PROJECT" FAKE_STOP_FAIL=0 R6_TRACE=1
    python3 "$HERE/test_signal_launch.py"
  ) > "$OUT" 2>&1 &
  LAUNCHER=$!
  wait_file "$TMP/$prefix.case.pid" || die "case launcher did not start"
  PARENT=$(cat "$TMP/$prefix.case.pid")
}

wait_file() {
  local path="$1" n=0
  while [ ! -e "$path" ]; do
    sleep 0.02
    n=$((n + 1))
    [ "$n" -gt 500 ] && return 1
  done
  return 0
}

wait_exit() {
  local pid="$1" n=0 rc
  while kill -0 "$pid" 2>/dev/null; do
    sleep 0.02
    n=$((n + 1))
    if [ "$n" -gt 500 ]; then
      kill -KILL "$pid" 2>/dev/null || true
      wait "$pid" 2>/dev/null
      return 99
    fi
  done
  wait "$pid" 2>/dev/null
  rc=$?
  return "$rc"
}

wait_status() {
  local path="$1" n=0
  while [ ! -s "$path" ]; do
    sleep 0.02
    n=$((n + 1))
    [ "$n" -gt 500 ] && return 1
  done
  cat "$path"
}

child_pid() {
  cat "$1"
}

assert_child_gone() {
  local pid="$1"
  if kill -0 "$pid" 2>/dev/null; then die "worker still alive: $pid"; fi
}

assert_no_receipt() {
  [ ! -e "$RECEIPT" ] || die "unexpected receipt"
}

build_fixture

# 1/2: INT and TERM while the prepare worker is running
for sig in INT TERM; do
  reset_case
  start_case prepare "prep_$sig"
  if ! wait_file "$TMP/prep_$sig.pid"; then
    echo "--- prepare $sig output ---" >&2
    cat "$OUT" >&2
    ls -la "$TMP" >&2
    die "prepare worker not started ($sig)"
  fi
  child=$(child_pid "$TMP/prep_$sig.pid")
  kill -0 "$child" 2>/dev/null || die "prepare worker not alive ($sig)"
  assert_no_receipt
  kill -"$sig" "$PARENT"
  rc=$(wait_status "$TMP/prep_$sig.case.status")
  wait_exit "$LAUNCHER" || true
  expected=130
  [ "$sig" = TERM ] && expected=143
  [ "$rc" = "$expected" ] || die "prepare $sig rc=$rc expected=$expected"
  assert_no_receipt
  [ ! -e "$TEMP_RECEIPT" ] || die "temporary receipt left after $sig"
  assert_child_gone "$child"
  echo "case=prepare_$sig rc=$rc receipt=absent temp=absent worker=reaped"
done

# 3/4: INT and TERM while the commit worker is running (before the atomic link)
for sig in INT TERM; do
  reset_case
  start_case commit "commit_$sig"
  wait_file "$TMP/commit_$sig.pid" || die "commit worker not started ($sig)"
  child=$(child_pid "$TMP/commit_$sig.pid")
  kill -0 "$child" 2>/dev/null || die "commit worker not alive ($sig)"
  assert_no_receipt
  kill -"$sig" "$PARENT"
  wait_exit "$PARENT"
  rc=$?
  expected=130
  [ "$sig" = TERM ] && expected=143
  if [ "$rc" != "$expected" ]; then
    echo "--- commit $sig case output ---" >&2
    cat "$OUT" >&2
    die "commit $sig rc=$rc expected=$expected"
  fi
  assert_no_receipt
  [ ! -e "$TEMP_RECEIPT" ] || die "temporary receipt left after commit $sig"
  assert_child_gone "$child"
  echo "case=commit_$sig rc=$rc receipt=absent temp=absent worker=reaped"
done

# 5: stop-stage failure, no receipt
reset_case
FAKE_STOP_FAIL=1
if finalize_restore "$ARCHIVE" "$RUN_ID" "$PROJECT" "$DSN" "$STATE" \
  "$PHASE_LOG" "$RECEIPT" "$RESTORE_COLLECTION_HELPER" > "$OUT" 2>&1; then
  die "stop failure finalized"
fi
assert_no_receipt
grep -Fq 'restore_finalize=stop_failed' "$OUT" || die "stop failure reason missing"
echo "case=stop_failure rc=1 receipt=absent"

# 6: prepare worker exits abnormally
reset_case
R6_FAIL_PHASE=prepare
start_case none "fail_prep"
rc=$(wait_status "$TMP/fail_prep.case.status")
wait_exit "$LAUNCHER" || true
[ "$rc" = 1 ] || die "prepare child error rc=$rc"
assert_no_receipt
[ ! -e "$TEMP_RECEIPT" ] || die "temp left after prepare child error"
grep -Fq 'restore_finalize=prepare_failed' "$OUT" || die "prepare failure reason missing"
echo "case=prepare_child_error rc=1 receipt=absent temp=absent"

# 7: commit worker exits abnormally, no receipt
reset_case
R6_FAIL_PHASE=commit
start_case none "fail_commit"
rc=$(wait_status "$TMP/fail_commit.case.status")
wait_exit "$LAUNCHER" || true
[ "$rc" = 1 ] || die "commit child error rc=$rc"
assert_no_receipt
[ ! -e "$TEMP_RECEIPT" ] || die "temp left after commit child error"
grep -Fq 'restore_finalize=receipt_publish_failed' "$OUT" || die "commit failure reason missing"
echo "case=commit_child_error rc=1 receipt=absent temp=absent"

# 8: success commits once; a second attempt is refused and does not overwrite
reset_case
start_case none "ok1"
rc=$(wait_status "$TMP/ok1.case.status")
wait_exit "$LAUNCHER" || true
[ "$rc" = 0 ] || die "success rc=$rc"
[ -f "$RECEIPT" ] || die "receipt missing"
[ ! -e "$TEMP_RECEIPT" ] || die "temp left after success"
expected=$(head -n 1 "$DIGEST" | tr -d '[:space:]')
actual=$(sha256sum "$RECEIPT" | cut -d' ' -f1)
[ "$expected" = "$actual" ] || die "receipt digest mismatch"
before=$(sha256sum "$RECEIPT" | cut -d' ' -f1)
start_case none "ok2"
rc=$(wait_status "$TMP/ok2.case.status")
wait_exit "$LAUNCHER" || true
[ "$rc" = 1 ] || die "second finalize rc=$rc"
[ "$(sha256sum "$RECEIPT" | cut -d' ' -f1)" = "$before" ] || die "receipt overwritten"
echo "case=success_once rc=0 second_rc=1 receipt=once"

# 9: post-commit signal is reported as completed, never as failure without receipt
(
  RESTORE_OWNED_STOPPED=1
  RESTORE_RECEIPT_PATH="$RECEIPT"
  RESTORE_RECEIPT_DIGEST="$DIGEST"
  restore_on_exit 130 "$PROJECT" ""
) > "$OUT" 2>&1
rc=$?
[ "$rc" = 0 ] || die "post-commit signal rc=$rc"
grep -Fq 'restore_commit_completed_before_signal=true' "$OUT" || die "commit-completed message missing"
[ -f "$RECEIPT" ] || die "post-commit receipt missing"
echo "case=post_commit_signal rc=0 receipt=present"

# 10: no credential content leaks into receipt or stop evidence
grep -Fq 'secret-dsn' "$RECEIPT" && die "dsn leaked into receipt"
grep -Fq 'secret-dsn' "$STOP_LOG" && die "dsn leaked into stop log"
echo "case=credential_leak none"

printf 'SIGNAL_OK\n'