-- Explicit separate preparation only. Run statements individually, outside a
-- transaction, with sufficient space and the maintenance gate approved.
-- NOT registered in application startup or invoked by report/plan/apply.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_capacity_terminal_time
 ON telemetry_inbox(processed_at,id) WHERE business_state IN ('success','quarantined');
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_capacity_device_day
 ON telemetry_inbox(device_id,ts_ms,id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_capacity_device_cursor
 ON telemetry_inbox(device_id,id);
