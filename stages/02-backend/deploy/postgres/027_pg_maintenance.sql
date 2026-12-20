-- Pg multixact monitoring thresholds and scheduled freeze reservations.
CREATE TABLE IF NOT EXISTS pg_maintenance_settings (
 id INTEGER PRIMARY KEY CHECK (id=1),
 multixact_warn_bytes BIGINT NOT NULL DEFAULT 1073741824 CHECK (multixact_warn_bytes > 0),
 multixact_critical_bytes BIGINT NOT NULL DEFAULT 3221225472 CHECK (multixact_critical_bytes > multixact_warn_bytes),
 lag_warn BIGINT NOT NULL DEFAULT 50000000 CHECK (lag_warn > 0),
 lag_critical BIGINT NOT NULL DEFAULT 150000000 CHECK (lag_critical > lag_warn),
 disk_warn_percent INTEGER NOT NULL DEFAULT 80 CHECK (disk_warn_percent BETWEEN 50 AND 99),
 disk_critical_percent INTEGER NOT NULL DEFAULT 90 CHECK (disk_critical_percent > disk_warn_percent AND disk_critical_percent <= 100),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_by_name TEXT NOT NULL DEFAULT '',
 updated_by_role TEXT NOT NULL DEFAULT ''
);
INSERT INTO pg_maintenance_settings(id) VALUES(1) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS pg_freeze_schedule (
 id BIGSERIAL PRIMARY KEY,
 scheduled_at TIMESTAMPTZ NOT NULL,
 status TEXT NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled','running','succeeded','failed','missed','cancelled')),
 created_by_id BIGINT NOT NULL,
 created_by_name TEXT NOT NULL DEFAULT '',
 created_by_role TEXT NOT NULL DEFAULT '',
 reason TEXT NOT NULL DEFAULT '',
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 started_at TIMESTAMPTZ,
 finished_at TIMESTAMPTZ,
 cancelled_by_name TEXT NOT NULL DEFAULT '',
 cancelled_by_role TEXT NOT NULL DEFAULT '',
 result JSONB,
 error TEXT
);
CREATE INDEX IF NOT EXISTS idx_pg_freeze_schedule_due ON pg_freeze_schedule (status, scheduled_at, id);
