-- Explicit maintenance migration, NOT part of application startup migrations.
-- Run as one transaction after review. No large-table index build or data scan.
CREATE TABLE IF NOT EXISTS capacity_retention_control (
 id integer PRIMARY KEY CHECK(id=1),
 schema_version integer NOT NULL DEFAULT 1 CHECK(schema_version=1),
 database_name text NOT NULL DEFAULT current_database(),
 server_address text NOT NULL DEFAULT host(inet_server_addr()),
 server_port integer NOT NULL DEFAULT inet_server_port(),
 schema_name text NOT NULL DEFAULT current_schema(),
 enabled boolean NOT NULL DEFAULT false,
 realtime_healthy_at timestamptz,
 observed_free_bytes bigint,
 min_free_bytes bigint NOT NULL DEFAULT 26843545600 CHECK(min_free_bytes>=26843545600)
);
INSERT INTO capacity_retention_control(id) VALUES(1) ON CONFLICT(id) DO NOTHING;
ALTER TABLE telemetry_inbox ADD COLUMN IF NOT EXISTS retention_hold boolean NOT NULL DEFAULT false;
ALTER TABLE telemetry_inbox ADD COLUMN IF NOT EXISTS retention_terminal boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS capacity_day_seals (
 device_id bigint NOT NULL REFERENCES devices(id), day date NOT NULL,
 state text NOT NULL CHECK(state IN ('sealed','complete')),
 energy_rule text NOT NULL, availability_rule text NOT NULL,
 energy_snapshot jsonb NOT NULL, availability_snapshot jsonb NOT NULL,
 source_first_ms bigint NOT NULL, source_rows bigint NOT NULL,
 sealed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 cursor_id bigint NOT NULL DEFAULT 0, batch_no bigint NOT NULL DEFAULT 0,
 deleted_rows bigint NOT NULL DEFAULT 0, digest text NOT NULL DEFAULT '',
 policy jsonb NOT NULL, source_summary jsonb NOT NULL, deleted_summary jsonb NOT NULL DEFAULT '{}',
 PRIMARY KEY(device_id,day)
);
CREATE TABLE IF NOT EXISTS capacity_deleted_ranges (
 device_id bigint NOT NULL, day date NOT NULL, run_id text NOT NULL,
 seq_start bigint NOT NULL, seq_end bigint NOT NULL CHECK(seq_end>=seq_start),
 PRIMARY KEY(device_id,day,run_id,seq_start),
 FOREIGN KEY(device_id,day) REFERENCES capacity_day_seals(device_id,day)
);
CREATE INDEX IF NOT EXISTS idx_capacity_deleted_identity ON capacity_deleted_ranges(run_id,device_id,seq_start);
CREATE TABLE IF NOT EXISTS capacity_rejections (
 device_id bigint NOT NULL REFERENCES devices(id),
 recorded_day date NOT NULL, reason text NOT NULL CHECK(reason IN ('history_pruned','outside_retention')),
 rejected_count bigint NOT NULL DEFAULT 1, first_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 last_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(device_id,recorded_day,reason)
);
CREATE TABLE IF NOT EXISTS capacity_compensation_history (
 request_id text PRIMARY KEY, inbox_id bigint NOT NULL,
 device_id bigint NOT NULL, run_id text NOT NULL, seq bigint NOT NULL, ts_ms bigint NOT NULL,
 actor text NOT NULL, reason text NOT NULL, outcome text NOT NULL,
 prior_summary jsonb NOT NULL, created_at timestamptz NOT NULL,
 archived_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION capacity_bjt_day(ts bigint) RETURNS date
LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT (to_timestamp(ts/1000.0) AT TIME ZONE 'Asia/Shanghai')::date
$$;

-- Central fence covers every writer, including business completion/retry,
-- the SQL admission CTE, old in-flight recomputations and future rule seeding.
-- Volatile trigger queries obtain a fresh READ COMMITTED snapshot after lock.
CREATE OR REPLACE FUNCTION capacity_fence_inbox() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE why text;
BEGIN
 IF current_setting('transaction_isolation')<>'read committed' THEN RAISE EXCEPTION 'capacity_requires_read_committed'; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('telemetry-device:'||NEW.device_id::text,0));
 IF TG_OP='UPDATE' THEN
  IF NEW.device_id<>OLD.device_id OR NEW.run_id<>OLD.run_id OR NEW.seq<>OLD.seq OR NEW.ts_ms<>OLD.ts_ms THEN
   RAISE EXCEPTION 'capacity_identity_immutable';
  END IF;
  RETURN NEW;
 END IF;
 IF EXISTS(SELECT 1 FROM capacity_deleted_ranges r WHERE r.device_id=NEW.device_id AND r.run_id=NEW.run_id AND NEW.seq BETWEEN r.seq_start AND r.seq_end) THEN
  why := 'history_pruned';
 ELSIF EXISTS(SELECT 1 FROM capacity_day_seals s WHERE s.device_id=NEW.device_id AND s.day IN (capacity_bjt_day(NEW.ts_ms-15000),capacity_bjt_day(NEW.ts_ms),capacity_bjt_day(NEW.ts_ms+15000))) THEN
  why := 'outside_retention';
 END IF;
 IF why IS NOT NULL THEN
  INSERT INTO capacity_rejections(device_id,recorded_day,reason)
   VALUES(NEW.device_id,(clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date,why)
   ON CONFLICT(device_id,recorded_day,reason) DO UPDATE
   SET rejected_count=capacity_rejections.rejected_count+1,last_at=clock_timestamp();
  -- Durable rejection and ordinary ordered ACK; never reopen an old identity.
  RETURN NULL;
 END IF;
 RETURN NEW;
END;
$$;
CREATE OR REPLACE FUNCTION capacity_fence_derived() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE row_day date; dev bigint;
BEGIN
 IF current_setting('transaction_isolation')<>'read committed' THEN RAISE EXCEPTION 'capacity_requires_read_committed'; END IF;
 IF TG_OP='DELETE' THEN
  dev:=OLD.device_id;
  IF TG_TABLE_NAME='availability_hourly' THEN row_day:=capacity_bjt_day(OLD.hour_ms); ELSE row_day:=OLD.day; END IF;
 ELSE
  IF TG_OP='UPDATE' THEN
   IF NEW.device_id<>OLD.device_id THEN RAISE EXCEPTION 'capacity_derived_identity_immutable'; END IF;
   IF TG_TABLE_NAME='availability_hourly' THEN
    IF NEW.hour_ms<>OLD.hour_ms OR NEW.rule_version<>OLD.rule_version THEN RAISE EXCEPTION 'capacity_derived_identity_immutable'; END IF;
   ELSIF NEW.day<>OLD.day THEN RAISE EXCEPTION 'capacity_derived_identity_immutable'; END IF;
  END IF;
  dev:=NEW.device_id;
  IF TG_TABLE_NAME='availability_hourly' THEN row_day:=capacity_bjt_day(NEW.hour_ms); ELSE row_day:=NEW.day; END IF;
 END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('telemetry-device:'||dev::text,0));
 IF EXISTS(SELECT 1 FROM capacity_day_seals WHERE device_id=dev AND day=row_day) THEN RETURN NULL; END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS capacity_inbox_fence ON telemetry_inbox;
CREATE TRIGGER capacity_inbox_fence BEFORE INSERT OR UPDATE ON telemetry_inbox FOR EACH ROW EXECUTE FUNCTION capacity_fence_inbox();
DROP TRIGGER IF EXISTS capacity_energy_fence ON energy_daily;
CREATE TRIGGER capacity_energy_fence BEFORE INSERT OR UPDATE OR DELETE ON energy_daily FOR EACH ROW EXECUTE FUNCTION capacity_fence_derived();
DROP TRIGGER IF EXISTS capacity_dirty_fence ON energy_dirty_days;
CREATE TRIGGER capacity_dirty_fence BEFORE INSERT OR UPDATE ON energy_dirty_days FOR EACH ROW EXECUTE FUNCTION capacity_fence_derived();
DROP TRIGGER IF EXISTS capacity_availability_fence ON availability_hourly;
CREATE TRIGGER capacity_availability_fence BEFORE INSERT OR UPDATE OR DELETE ON availability_hourly FOR EACH ROW EXECUTE FUNCTION capacity_fence_derived();
