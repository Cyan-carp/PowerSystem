#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  echo "usage: restore-verify.sh /var/backups/powersystem/powersystem-...tar.gz.gpg [rN]" >&2
  exit 2
fi

project_dir=${POWERSYSTEM_DIR:-/opt/powersystem}
restore_guard="$project_dir/stages/04-frontend/deploy/restore-project-guard.sh"
restore_stop_helper="$project_dir/stages/04-frontend/deploy/restore-stop.sh"
collection_helper="$project_dir/stages/04-frontend/deploy/restore-collection.py"
finalize_helper="$project_dir/stages/04-frontend/deploy/restore-finalize.sh"
test -r "$restore_guard"
test -r "$restore_stop_helper"
test -r "$collection_helper"
test -r "$finalize_helper"
# shellcheck source=restore-project-guard.sh
. "$restore_guard"
# shellcheck source=restore-stop.sh
. "$restore_stop_helper"
# shellcheck source=restore-finalize.sh
. "$finalize_helper"
RESTORE_COLLECTION_HELPER="$collection_helper"
RESTORE_DSN=""
env_file=${POWERSYSTEM_RESTORE_ENV_FILE:?owned restore credentials required}
compose_file=${POWERSYSTEM_RESTORE_COMPOSE_FILE:?owned restore compose required}
backup_dir=${POWERSYSTEM_BACKUP_DIR:-/var/backups/powersystem}
passphrase_file=${POWERSYSTEM_BACKUP_PASSPHRASE_FILE:-/etc/powersystem/backup-passphrase}

require_image() {
  local name="$1" value="$2"
  if [ -z "$value" ]; then
    echo "$name is required: use a pinned sha256 image digest" >&2
    return 2
  fi
  if [[ ! "$value" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "$name must be a pinned sha256 image digest" >&2
    return 2
  fi
}
archive=$(realpath -- "$1")
case "$archive" in
  "$backup_dir"/powersystem-*.tar.gz.gpg) ;;
  *) echo "archive must be a PowerSystem backup in $backup_dir" >&2; exit 2 ;;
esac
test -r "$archive"
run_id=$(basename "$archive" .tar.gz.gpg)
attempt=${2:-r1}
[[ "$attempt" =~ ^r[1-9][0-9]*$ ]] || { echo "restore attempt must be r1, r2, ..." >&2; exit 2; }
restore_root="$backup_dir/restore-$run_id"
if [ "$attempt" != r1 ]; then restore_root="$restore_root-$attempt"; fi
restore_name=$(basename "$restore_root")
mkdir -m 700 "$restore_root"
PHASE_LOG="$restore_root/collection-phases.ndjson"
RESTORE_STOP_LOG="$restore_root/collection-stop.log"
collection_state="$restore_root/collection-state.json"
receipt_path="$archive.restore-verified.json"
collection_eligible=0
: > "$PHASE_LOG"
chmod 600 "$PHASE_LOG"
if [ -e "$archive.manifest.json" ] || [ -L "$archive.manifest.json" ]; then
  python3 "$collection_helper" check-manifest --archive "$archive" \
    --manifest "$archive.manifest.json" --run-id "$run_id" --state-out "$collection_state"
  collection_eligible=1
  restore_phase archive_binding passed "manifest_and_archive_verified_before_start"
else
  restore_phase archive_binding not_applicable "legacy_archive_no_collection_manifest"
fi
gpg --batch --yes --pinentry-mode loopback --passphrase-file "$passphrase_file" --decrypt --output "$restore_root/archive.tar.gz" "$archive"
tar -C "$restore_root" -xzf "$restore_root/archive.tar.gz"
if [ "$collection_eligible" = 1 ]; then
  python3 "$collection_helper" verify-inner --state "$collection_state" \
    --root "$restore_root/$run_id"
  restore_phase inner_sha256sums passed "bytes_sha_entries_matched"
else
  restore_phase inner_sha256sums not_applicable "legacy_archive_no_collection_manifest"
fi
(cd "$restore_root/$run_id" && sha256sum -c SHA256SUMS)
restore_phase sha256sums_content passed "sha256sum_c_full_check_ok"

if [ -f "$restore_root/$run_id/release-assets/manifest.json" ]; then
  python3 "$project_dir/stages/04-frontend/deploy/verify-release-backup-assets.py" \
    --source "$restore_root/$run_id/release-assets"
  python3 "$project_dir/stages/04-frontend/deploy/verify-restored-oci.py" \
    --root "$restore_root/$run_id/release-assets"
  restore_phase release_assets passed "manifest_and_oci_graph_verified"
else
  restore_phase release_assets not_applicable "release_assets_manifest_absent"
fi
test -s "$restore_root/$run_id/config/.env"
test -s "$restore_root/$run_id/config/feishu-webhook-url"
test -s "$restore_root/$run_id/config/feishu-sign-secret"
test -s "$restore_root/$run_id/config/business-notify-token"
test -s "$restore_root/$run_id/model.json"
test -s "$restore_root/$run_id/metadata.json"
restore_phase config_required passed "required_config_and_metadata_present"
if [ -f "$restore_root/$run_id/knowledge-index.json" ]; then
  python3 -c 'import json,hashlib,sys; d=json.load(open(sys.argv[1])); assert d["version"] == hashlib.sha256(json.dumps(d["chunks"],ensure_ascii=False,sort_keys=True).encode()).hexdigest(); print("knowledge_index_hash=matched")' "$restore_root/$run_id/knowledge-index.json"
  if [ -d "$restore_root/$run_id/agent-knowledge-misses" ]; then
    python3 -c 'import json,pathlib,sys; n=0; root=pathlib.Path(sys.argv[1]); files=list(root.glob("misses-*.jsonl")); [(json.loads(line)) for p in files for line in p.read_text().splitlines()]; print("knowledge_miss_files="+str(len(files)))' "$restore_root/$run_id/agent-knowledge-misses"
  fi
  restore_phase knowledge_index passed "index_hash_and_miss_files_verified"
else
  restore_phase knowledge_index not_applicable "knowledge_index_absent"
fi
if [ -d "$restore_root/$run_id/manuals" ]; then
  test -s "$restore_root/$run_id/manuals-manifest.json"
  python3 - "$restore_root/$run_id" <<'PY'
import hashlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
for item in json.loads((root / 'manuals-manifest.json').read_text(encoding='utf-8'))['manuals']:
    original = root / 'manuals' / pathlib.Path(item['private_storage']).name
    assert original.is_file(), f"missing manual: {original.name}"
    assert original.stat().st_size == item['file_size_bytes'], f"manual size mismatch: {original.name}"
    assert hashlib.sha256(original.read_bytes()).hexdigest() == item['sha256'], f"manual hash mismatch: {original.name}"
print('manual_originals=verified')
PY
  restore_phase manuals passed "manual_originals_verified"
else
  restore_phase manuals not_applicable "manuals_directory_absent"
fi
project_name=${POWERSYSTEM_RESTORE_PROJECT:?owned restore project required}
[[ "$project_name" =~ ^powersystem-restore-[0-9]+$ ]] || { echo 'restore project must be powersystem-restore-<digits>' >&2; exit 2; }
if project_is_fresh "$project_name"; then
  :
else
  rc=$?
  if [ "$rc" -eq 2 ]; then
    echo 'docker project enumeration failed; refusing restore before start' >&2
  else
    echo 'restore project containers, network or volumes already exist; choose a fresh project' >&2
  fi
  exit 2
fi
restore_phase fresh_project passed "no_project_container_network_volume"
require_image POWERSYSTEM_RESTORE_EMQX_IMAGE "${POWERSYSTEM_RESTORE_EMQX_IMAGE:-}"
require_image POWERSYSTEM_RESTORE_API_IMAGE "${POWERSYSTEM_RESTORE_API_IMAGE:-}"
require_image POWERSYSTEM_RESTORE_REDIS_IMAGE "${POWERSYSTEM_RESTORE_REDIS_IMAGE:-}"
require_image POWERSYSTEM_RESTORE_POSTGRES_IMAGE "${POWERSYSTEM_RESTORE_POSTGRES_IMAGE:-}"
require_image POWERSYSTEM_RESTORE_TDENGINE_IMAGE "${POWERSYSTEM_RESTORE_TDENGINE_IMAGE:-}"

restore_phase pinned_images passed "five_base_images_sha256_pinned"
install_restore_stop_traps "$project_name"
export POWERSYSTEM_BACKUP_DIR="$backup_dir"
dc=(docker compose --project-name "$project_name" --env-file "$env_file" -f "$compose_file")
"${dc[@]}" up -d --pull never --wait
pg_container=$("${dc[@]}" ps -q postgres)
test "$(docker network inspect "${project_name}_default" --format '{{.Internal}}')" = true
restore_phase internal_network passed "default_network_internal_true"
python3 - "$project_name" <<'PY'
import json, subprocess, sys
project = sys.argv[1]
ids = subprocess.check_output(['docker', 'ps', '-aq', '--filter',
                                'label=com.docker.compose.project=' + project], text=True).split()
assert ids, 'isolated_project_containers_missing'
for ident in ids:
    obj = json.loads(subprocess.check_output(['docker', 'inspect', ident]))[0]
    for name, binds in (obj['NetworkSettings']['Ports'] or {}).items():
        assert not binds, 'host_port_published:' + name
print('isolated_no_host_ports=true')
PY
restore_phase no_host_ports passed "isolated_no_host_ports"

# Ops restores into its own database and requires a genuinely fresh isolated
# project. Run it before the large business dump so that its 15-minute safety
# boundary does not depend on business index restoration time.
if [ -f "$restore_root/$run_id/ma/ma_ops.dump" ]; then
  python3 "$project_dir/stages/09-ops-agent/deploy/restore-ma.py" --source "$restore_root/$run_id/ma" --postgres-container "$pg_container"
  restore_phase ops_restore passed "ma_dump_restored"
else
  restore_phase ops_restore not_applicable "ma_dump_absent"
fi
docker cp "$restore_root/$run_id/postgres.dump" "$pg_container:/tmp/postgres.dump"
"${dc[@]}" exec -T postgres pg_restore -U powersystem -d powersystem      --no-owner --no-privileges /tmp/postgres.dump
restore_phase postgres_restore passed "business_dump_restored"
"${dc[@]}" exec -T tdengine sh -c 'taosdump -p"$TAOS_ROOT_PASSWORD" -i "$1"' sh "/backup/$restore_name/$run_id/tdengine"
restore_phase tdengine_restore passed "taosdump_restored"
printf 'isolated_project=%s\n' "$project_name"
printf 'postgres_inbox_rows='
"${dc[@]}" exec -T postgres psql -U powersystem -d powersystem -Atqc 'SELECT COUNT(*) FROM telemetry_inbox'
business_outbox_present=$("${dc[@]}" exec -T postgres psql -U powersystem -d powersystem -Atqc "SELECT to_regclass('public.business_notification_outbox') IS NOT NULL")
test "$business_outbox_present" = t
printf 'business_outbox_present=%s\n' "$business_outbox_present"
# V4 check runs before any worker/restore-api start: restore the independent RAG
# database, export the same full-row metadata shape, and compare it offline with
# the captured manifest and the actual restored artifact files. No V4 worker,
# scheduler or writer is started here.
if [ -f "$restore_root/$run_id/v4-manifest/manifest.json" ]; then
  test -f "$restore_root/$run_id/v4-artifacts.rows.json"
  test -d "$restore_root/$run_id/v4-artifacts"
  test -s "$restore_root/$run_id/rag-postgres.dump"
  rag_db_present=$("${dc[@]}" exec -T postgres psql -U powersystem -d postgres -Atqc "SELECT 1 FROM pg_database WHERE datname='powersystem_agent_rag'")
  test -z "$rag_db_present"
  "${dc[@]}" exec -T postgres psql -U powersystem -d postgres -v ON_ERROR_STOP=1 -qc 'CREATE DATABASE powersystem_agent_rag'
  docker cp "$restore_root/$run_id/rag-postgres.dump" "$pg_container:/tmp/rag-postgres.dump"
  "${dc[@]}" exec -T postgres pg_restore -U powersystem -d powersystem_agent_rag --no-owner --no-privileges /tmp/rag-postgres.dump
  "${dc[@]}" exec -T postgres psql -U powersystem -d powersystem_agent_rag -Atqc \
    "SELECT json_build_object('database', current_database(), 'rows', COALESCE(json_agg(to_jsonb(t)), '[]'::json)) FROM public.assistant_artifacts AS t" \
    > "$restore_root/$run_id/v4-artifacts.restored.rows.json"
  chmod 600 "$restore_root/$run_id/v4-artifacts.restored.rows.json"
  python3 "$project_dir/stages/04-frontend/deploy/v4-backup.py" verify --offline \
    --rows-file "$restore_root/$run_id/v4-artifacts.restored.rows.json" \
    --artifact-dir "$restore_root/$run_id/v4-artifacts" \
    --expected "$restore_root/$run_id/v4-manifest/manifest.json" \
    --output "$restore_root/$run_id/v4-verify.json"
  printf 'v4_offline_verify=ok\n'
  restore_phase v4_offline_verify passed "v4_rows_and_artifacts_verified_offline"
else
  restore_phase v4_offline_verify not_applicable "v4_manifest_absent"
fi
if [ -f "$restore_root/$run_id/redis.rdb" ]; then
  for agent_file in agent-service-token agent-monitor-token agent-model-key; do
    test -f "$restore_root/$run_id/config/agent/$agent_file"
  done
  agent_tables_present=$("${dc[@]}" exec -T postgres psql -U powersystem -d powersystem -Atqc "SELECT to_regclass('public.agent_interpretations') IS NOT NULL AND to_regclass('public.agent_monitor_events') IS NOT NULL")
  test "$agent_tables_present" = t
  restore_phase redis_agent passed "agent_files_and_tables_present"
  redis_container=$("${dc[@]}" ps -q redis)
  "${dc[@]}" stop redis
  docker cp "$restore_root/$run_id/redis.rdb" "$redis_container:/data/dump.rdb"
  "${dc[@]}" start redis
  for attempt in $(seq 1 30); do
    if "${dc[@]}" exec -T redis redis-cli ping | grep -q PONG; then break; fi
    sleep 1
  done
  "${dc[@]}" exec -T redis redis-cli ping | grep -q PONG
  printf 'agent_monitor_pending='
  "${dc[@]}" exec -T redis redis-cli XLEN stage7:monitor:events
  printf 'agent_interpretations='
  "${dc[@]}" exec -T postgres psql -U powersystem -d powersystem -Atqc 'SELECT COUNT(*) FROM agent_interpretations'
  # The PG dump records the backup maintenance fence. Only this freshly
  # restored project's database is resumed after the offline integrity checks.
  test "$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project" }}' "$pg_container")" = "$project_name"
  printf 'restored_maintenance_before='
  "${dc[@]}" exec -T postgres psql -U powersystem -d powersystem -v ON_ERROR_STOP=1 -Atqc 'SELECT enabled FROM alarm_maintenance_state WHERE id=1'
  "${dc[@]}" exec -T postgres psql -U powersystem -d powersystem -v ON_ERROR_STOP=1 -Atqc 'UPDATE alarm_maintenance_state SET enabled=false WHERE id=1 RETURNING enabled' | grep -qx f
  printf 'isolated_maintenance_resumed=true\n'
  restore_phase maintenance_resumed passed "isolated_maintenance_state_resumed"
  export V2M2_RESTORE_SERVICE_TOKEN="$restore_root/$run_id/config/agent/agent-service-token"
  "${dc[@]}" --profile agent-restore up -d --no-deps --pull never --wait emqx-restore
  "${dc[@]}" --profile agent-restore up -d --no-deps --pull never --wait restore-api
  python3 - "$project_name" <<'PY'
import json, subprocess, sys, time, urllib.request, urllib.error
project = sys.argv[1]
obj = json.loads(subprocess.check_output(['docker', 'inspect', project + '-restore-api-1']))[0]
assert obj['Config']['Labels']['com.docker.compose.project'] == project
ip = obj['NetworkSettings']['Networks'][project + '_default']['IPAddress']
for _ in range(90):
    try:
        try:
            response = urllib.request.urlopen('http://' + ip + ':8080/ready', timeout=2)
        except urllib.error.HTTPError as error:
            response = error
        state = json.load(response)
        if state.get('restore_complete') and state.get('phase') == 'running':
            print('restored_startup_complete=true')
            print('restored_fresh_telemetry_ready=' + str(state.get('ready')).lower())
            break
    except (OSError, ValueError):
        pass
    time.sleep(1)
else:
    raise SystemExit('isolated_startup_recovery_incomplete')
PY
  restore_phase startup_ready passed "restored_api_ready_running"
  for attempt in $(seq 1 30); do
    pending=$("${dc[@]}" exec -T redis redis-cli XLEN stage7:monitor:events)
    if [ "$pending" = 0 ]; then break; fi
    sleep 1
  done
  test "$pending" = 0
  printf 'restored_monitor_stream_drained=%s\n' "$pending"
  restore_phase monitor_drained passed "monitor_stream_drained"
  printf 'restored_monitor_events='
  "${dc[@]}" exec -T postgres psql -U powersystem -d powersystem -Atqc 'SELECT COUNT(*) FROM agent_monitor_events'
else
  restore_phase redis_agent not_applicable "redis_rdb_absent"
  restore_phase maintenance_resumed not_applicable "redis_rdb_absent"
  restore_phase startup_ready not_applicable "redis_rdb_absent"
  restore_phase monitor_drained not_applicable "redis_rdb_absent"
fi
# RAG restore is a separate vector/model check. It uses only this project's
# internal network, a pinned Qdrant/verifier image, and the restored RAG dump.
if [ -f "$restore_root/$run_id/rag-vectors.tar" ] && [ -d "$restore_root/$run_id/rag-model" ]; then
  test -s "$restore_root/$run_id/rag-postgres.dump"
  require_image POWERSYSTEM_RESTORE_QDRANT_IMAGE "${POWERSYSTEM_RESTORE_QDRANT_IMAGE:-}"
  require_image POWERSYSTEM_RESTORE_RAG_IMAGE ${POWERSYSTEM_RESTORE_RAG_IMAGE:-}
  restore_phase rag_images passed "qdrant_and_rag_images_sha256_pinned"
  rag_db_present=$("${dc[@]}" exec -T postgres psql -U powersystem -d postgres -Atqc "SELECT 1 FROM pg_database WHERE datname='powersystem_agent_rag'")
  if [ -z "$rag_db_present" ]; then
    "${dc[@]}" exec -T postgres psql -U powersystem -d postgres -v ON_ERROR_STOP=1 -qc 'CREATE DATABASE powersystem_agent_rag'
    docker cp "$restore_root/$run_id/rag-postgres.dump" "$pg_container:/tmp/rag-postgres.dump"
    "${dc[@]}" exec -T postgres pg_restore -U powersystem -d powersystem_agent_rag --no-owner --no-privileges /tmp/rag-postgres.dump
  fi
  if [ -f "$restore_root/$run_id/release-assets/manifest.json" ]; then
    python3 - "$restore_root/$run_id/release-assets/manifest.json" "$pg_container" <<'PY'
import json, re, subprocess, sys
manifest = json.load(open(sys.argv[1], encoding='utf-8'))
container = sys.argv[2]
def query(sql):
    return subprocess.check_output(['docker', 'exec', container, 'psql', '-U', 'powersystem',
                                    '-d', 'powersystem_agent_rag', '-Atqc', sql],
                                   text=True).strip()
tables = query("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename").splitlines()
assert all(re.fullmatch(r'[a-z_][a-z0-9_]*', table) for table in tables), 'rag_table_name_invalid'
counts = {table: int(query('SELECT COUNT(*) FROM public.' + table)) for table in tables}
assert counts == manifest['rag_table_counts'], 'rag_table_counts_changed'
print('rag_table_counts_match=true')
PY
  fi
  "${dc[@]}" --profile rag-restore up -d --pull never qdrant-restore
  qdrant_container=$("${dc[@]}" --profile rag-restore ps -q qdrant-restore)
  test -n "$qdrant_container"
  for attempt in $(seq 1 60); do
    if docker exec "$qdrant_container" bash -c 'exec 3<>/dev/tcp/127.0.0.1/6333' >/dev/null 2>&1; then break; fi
    sleep 1
  done
  docker exec "$qdrant_container" bash -c 'exec 3<>/dev/tcp/127.0.0.1/6333' >/dev/null 2>&1
  RESTORE_DSN="$restore_root/$run_id/rag-dsn"
  python3 - "$env_file" "$RESTORE_DSN" <<'PY'
import pathlib, sys, urllib.parse
value = None
for line in pathlib.Path(sys.argv[1]).read_text(encoding='utf-8').splitlines():
    if line.startswith('POSTGRES_PASSWORD='):
        value = line.split('=', 1)[1].strip().strip('"\'')
if not value:
    raise SystemExit('restore_postgres_password_missing')
target = pathlib.Path(sys.argv[2])
target.write_text('postgresql://powersystem:' + urllib.parse.quote(value, safe='') + '@postgres:5432/powersystem_agent_rag\n')
target.chmod(0o600)
PY
  rag_report_dir="$restore_root/$run_id/rag-report"
  mkdir -m 700 "$rag_report_dir"
  rag_history_args=()
  if [ -f "$restore_root/$run_id/rag-history.json" ]; then
    rag_history_args=(--history-file "$restore_root/$run_id/rag-history.json")
  fi
  docker run --rm --pull never --name "${project_name}-rag-verify" \
    --label "powersystem.cap.restore=${project_name}" \
    --network "${project_name}_default" --memory 3g --cpus 2 --user 0:0 \
    --env PYTHONPATH=/app --env HF_HUB_OFFLINE=1 --env TRANSFORMERS_OFFLINE=1 \
    --entrypoint python \
    --mount "type=bind,source=$restore_root/$run_id,destination=/backup,readonly" \
    --mount "type=bind,source=$RESTORE_DSN,destination=/run/restore-dsn,readonly" \
    --mount "type=bind,source=$project_dir/stages/04-frontend/deploy/restore-rag.py,destination=/run/restore-rag.py,readonly" \
    --mount "type=bind,source=$rag_report_dir,destination=/report" \
    "$POWERSYSTEM_RESTORE_RAG_IMAGE" /run/restore-rag.py --backup /backup \
    --database-url-file /run/restore-dsn --qdrant-url http://qdrant-restore:6333 \
    --report /report/rag-restore.json "${rag_history_args[@]}"
  python3 - "$rag_report_dir/rag-restore.json" <<'PY'
import json, sys
report = json.load(open(sys.argv[1], encoding='utf-8'))
assert report.get('passed') is True, report
print('rag_restore_passed=true')
PY
  restore_phase rag_restore passed "rag_vectors_history_and_offline_semantics_verified"
else
  restore_phase rag_restore not_applicable "rag_vectors_or_model_absent"
fi
printf 'tdengine_rows='
"${dc[@]}" exec -T tdengine sh -c 'taos -p"$TAOS_ROOT_PASSWORD" -s "SELECT COUNT(*) FROM powersystem_stage2.telemetry"' | tail -n 3
snapshot_queues=$(find "$restore_root/$run_id/queues" -maxdepth 1 -name '*.sqlite' -type f | wc -l)
test "$snapshot_queues" -ge 2
python3 - "$restore_root/$run_id/queues" <<'PY'
import pathlib, sqlite3, sys
root = pathlib.Path(sys.argv[1])
files = sorted(root.glob('*.sqlite'))
if len(files) < 2:
    raise SystemExit('snapshot_queues_missing')
for path in files:
    uri = 'file:' + path.as_posix() + '?mode=ro&immutable=1'
    with sqlite3.connect(uri, uri=True) as db:
        row = db.execute('PRAGMA integrity_check').fetchone()
    if not row or row[0] != 'ok':
        raise SystemExit('queue_sqlite_integrity_failed:' + path.name)
print('queue_sqlite_integrity=ok')
print('queue_sqlite_files=' + str(len(files)))
PY
restore_phase queue_integrity passed "all_queue_sqlite_integrity_check_ok"
printf 'snapshot_queues=%s\n' "$snapshot_queues"
printf 'restore_files=%s\n' "$restore_root/$run_id"
if [ "$collection_eligible" = 1 ]; then
  finalize_restore "$archive" "$run_id" "$project_name" "$RESTORE_DSN" \
    "$collection_state" "$PHASE_LOG" "$receipt_path" "$collection_helper"
else
  printf 'collection_receipt=not_eligible_legacy_archive\n'
fi
