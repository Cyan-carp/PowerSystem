#!/usr/bin/env bash
# Finalize one collection-bound restore: stop what this run started, require the
# temporary credential file to be gone, prepare the receipt, then commit it with
# an atomic exclusive link. The prepare and commit workers run in the background
# so an INT/TERM to this shell cancels and reaps them before any late publish.

restore_phase() {
  local name="$1" status="$2" detail=""
  if [ "$#" -ge 3 ]; then detail="$3"; fi
  python3 "$RESTORE_COLLECTION_HELPER" phase --log "$PHASE_LOG" \
    --name "$name" --status "$status" --detail "$detail"
}

restore_finalize_cancel() {
  local child="${RESTORE_FINALIZE_CHILD:-}" tries=0
  if [ -n "$child" ] && kill -0 "$child" 2>/dev/null; then
    kill -TERM "$child" 2>/dev/null || true
    kill -CONT "$child" 2>/dev/null || true
    while kill -0 "$child" 2>/dev/null && [ "$tries" -lt 100 ]; do
      sleep 0.05
      tries=$((tries + 1))
    done
    if kill -0 "$child" 2>/dev/null; then
      kill -KILL "$child" 2>/dev/null || true
    fi
    wait "$child" 2>/dev/null || true
  fi
  RESTORE_FINALIZE_CHILD=""
  if [ -n "${RESTORE_RECEIPT_TEMP:-}" ] && [ -e "$RESTORE_RECEIPT_TEMP" ]; then
    rm -f -- "$RESTORE_RECEIPT_TEMP" || true
  fi
}

# True only when this run's receipt exists and matches the prepared digest.
# A signal that lands after the atomic link must be reported as a completed
# commit, never as a failure without a receipt.
restore_commit_completed() {
  local expected actual
  [ -n "${RESTORE_RECEIPT_PATH:-}" ] || return 1
  [ -n "${RESTORE_RECEIPT_DIGEST:-}" ] || return 1
  [ -f "$RESTORE_RECEIPT_PATH" ] && [ -f "$RESTORE_RECEIPT_DIGEST" ] || return 1
  expected=$(head -n 1 -- "$RESTORE_RECEIPT_DIGEST" 2>/dev/null | tr -d '[:space:]')
  case "$expected" in
    *[!0-9a-f]*|'') return 1 ;;
  esac
  [ "${#expected}" -eq 64 ] || return 1
  actual=$(sha256sum -- "$RESTORE_RECEIPT_PATH" 2>/dev/null | cut -d' ' -f1)
  [ "$actual" = "$expected" ]
}

finalize_restore() {
  local archive="$1" run_id="$2" project="$3" dsn="$4" state="$5" phases="$6" receipt="$7" helper="$8"
  local stop_log="$RESTORE_STOP_LOG" stopped rc temp digest
  if [ -z "$stop_log" ]; then echo "restore_finalize=stop_log_path_missing"; return 1; fi
  if ! stop_owned_containers "$project" "$dsn" 2>&1 | tee "$stop_log"; then
    echo "restore_finalize=stop_failed"
    return 1
  fi
  RESTORE_OWNED_STOPPED=1
  if [ -n "$dsn" ] && [ -e "$dsn" ]; then
    echo "restore_finalize=dsn_present_after_cleanup"
    return 1
  fi
  RESTORE_DSN_CLEANED=1
  stopped=$(grep -c "^restore_stopped_container=" "$stop_log" || true)
  restore_phase stop_and_cleanup passed "stopped=$stopped"
  temp="$(dirname -- "$receipt")/.$(basename -- "$receipt").tmp"
  digest="$(dirname -- "$state")/receipt-digest.txt"
  RESTORE_RECEIPT_PATH="$receipt"
  RESTORE_RECEIPT_TEMP="$temp"
  RESTORE_RECEIPT_DIGEST="$digest"
  python3 "$helper" prepare --state "$state" --archive "$archive" \
    --manifest "$archive.manifest.json" --phases "$phases" --stop-log "$stop_log" \
    --receipt "$receipt" --receipt-temp "$temp" --digest-file "$digest" \
    --run-id "$run_id" --project "$project" --dsn "$dsn" &
  RESTORE_FINALIZE_CHILD=$!
  wait "$RESTORE_FINALIZE_CHILD" && rc=0 || rc=$?
  if [ "$rc" -ne 0 ]; then
    RESTORE_FINALIZE_CHILD=""
    rm -f -- "$temp" || true
    echo "restore_finalize=prepare_failed"
    return 1
  fi
  RESTORE_FINALIZE_CHILD=""
  python3 "$helper" commit --archive "$archive" \
    --manifest "$archive.manifest.json" --receipt "$receipt" \
    --receipt-temp "$temp" --digest-file "$digest" \
    --run-id "$run_id" --project "$project" &
  RESTORE_FINALIZE_CHILD=$!
  wait "$RESTORE_FINALIZE_CHILD" && rc=0 || rc=$?
  if [ "$rc" -ne 0 ]; then
    RESTORE_FINALIZE_CHILD=""
    rm -f -- "$temp" || true
    echo "restore_finalize=receipt_publish_failed"
    return 1
  fi
  RESTORE_FINALIZE_CHILD=""
  RESTORE_COMMIT=1
  RESTORE_FINALIZED=1
  return 0
}
