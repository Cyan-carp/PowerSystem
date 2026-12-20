package api

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	_ "modernc.org/sqlite"
)

func TestReadPgMaintenanceSnapshotValidatesFreshnessAndFields(t *testing.T) {
	now := time.Now().UTC()
	path := filepath.Join(t.TempDir(), "pg-maintenance.json")
	write := func(body string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	valid := func(at time.Time, size, oldest, next int64, lag int64) string {
		raw, _ := json.Marshal(map[string]any{
			"schema_version": 1, "observed_at": at.Format(time.RFC3339),
			"pg_multixact_bytes": size, "oldest_multi_xid": oldest, "next_multixact_id": next,
			"lag": lag, "oldest_database": "template0", "oldest_datminmxid": oldest,
			"telemetry_inbox_relminmxid": oldest, "errors": []string{},
		})
		return string(raw)
	}
	write(valid(now.Add(-30*time.Second), 2<<30, 100, 120, 20))
	got := readPgMaintenanceSnapshot(now, path)
	if !got.Known || got.Status != "ok" || got.PgMultixactBytes == nil || *got.PgMultixactBytes != 2<<30 || got.Lag == nil || *got.Lag != 20 {
		t.Fatalf("valid snapshot rejected: %+v", got)
	}
	write(valid(now.Add(-4*time.Minute), 2<<30, 100, 120, 20))
	if got := readPgMaintenanceSnapshot(now, path); got.Known || got.Status != "unknown" {
		t.Fatalf("stale snapshot must be unknown: %+v", got)
	}
	write(valid(now, 2<<30, 100, 120, 19))
	if got := readPgMaintenanceSnapshot(now, path); got.Known {
		t.Fatalf("inconsistent lag must be unknown: %+v", got)
	}
	write(valid(now, 2<<30, 120, 100, 20))
	if got := readPgMaintenanceSnapshot(now, path); got.Known {
		t.Fatalf("next below oldest must be unknown: %+v", got)
	}
	if got := readPgMaintenanceSnapshot(now, filepath.Join(t.TempDir(), "missing.json")); got.Known || len(got.Errors) == 0 {
		t.Fatalf("missing snapshot must be unknown: %+v", got)
	}
}

func TestPgMaintenanceStatusUsesThresholds(t *testing.T) {
	thresholds := defaultPgMaintenanceThresholds()
	mk := func(size, lag int64) pgMaintenanceMonitoring {
		return pgMaintenanceMonitoring{Known: true, PgMultixactBytes: &size, Lag: &lag}
	}
	if got := pgMaintenanceStatus(mk(thresholds.MultixactWarnBytes-1, thresholds.LagWarn-1), thresholds); got != "ok" {
		t.Fatalf("expected ok, got %s", got)
	}
	if got := pgMaintenanceStatus(mk(thresholds.MultixactWarnBytes, 0), thresholds); got != "warn" {
		t.Fatalf("expected warn by size, got %s", got)
	}
	if got := pgMaintenanceStatus(mk(0, thresholds.LagCritical), thresholds); got != "critical" {
		t.Fatalf("expected critical by lag, got %s", got)
	}
	if got := pgMaintenanceStatus(pgMaintenanceUnknown("stale"), thresholds); got != "unknown" {
		t.Fatalf("expected unknown, got %s", got)
	}
}

func TestValidatePgMaintenanceThresholds(t *testing.T) {
	valid := defaultPgMaintenanceThresholds()
	if err := validatePgMaintenanceThresholds(valid); err != nil {
		t.Fatalf("default thresholds rejected: %v", err)
	}
	cases := []pgMaintenanceThresholds{
		func() pgMaintenanceThresholds { v := valid; v.MultixactWarnBytes = 1 << 20; return v }(),
		func() pgMaintenanceThresholds { v := valid; v.MultixactCriticalBytes = v.MultixactWarnBytes; return v }(),
		func() pgMaintenanceThresholds { v := valid; v.LagWarn = 0; return v }(),
		func() pgMaintenanceThresholds { v := valid; v.LagCritical = v.LagWarn; return v }(),
		func() pgMaintenanceThresholds { v := valid; v.DiskWarnPercent = 40; return v }(),
		func() pgMaintenanceThresholds { v := valid; v.DiskCriticalPercent = v.DiskWarnPercent; return v }(),
	}
	for _, item := range cases {
		if err := validatePgMaintenanceThresholds(item); err == nil {
			t.Fatalf("invalid thresholds accepted: %+v", item)
		}
	}
}

func setupPgMaintenanceTestDB(t *testing.T) *gorm.DB {
	t.Helper()
	conn, err := sql.Open("sqlite", ":memory:")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	conn.SetMaxOpenConns(1)
	for _, statement := range []string{
		`CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT, session_version BIGINT NOT NULL DEFAULT 0, role TEXT, real_name TEXT, created_at DATETIME, updated_at DATETIME, disabled_at DATETIME)`,
		`INSERT INTO users (id, username, role, real_name) VALUES (1, 'ops-one', 'operator', '运维一号')`,
		`CREATE TABLE pg_maintenance_settings (id INTEGER PRIMARY KEY, multixact_warn_bytes BIGINT, multixact_critical_bytes BIGINT, lag_warn BIGINT, lag_critical BIGINT, disk_warn_percent INTEGER, disk_critical_percent INTEGER, updated_at DATETIME, updated_by_name TEXT, updated_by_role TEXT)`,
		`INSERT INTO pg_maintenance_settings (id, multixact_warn_bytes, multixact_critical_bytes, lag_warn, lag_critical, disk_warn_percent, disk_critical_percent, updated_at) VALUES (1, 1073741824, 3221225472, 50000000, 150000000, 80, 90, '2026-12-20 08:00:00+00:00')`,
		`CREATE TABLE pg_freeze_schedule (id INTEGER PRIMARY KEY AUTOINCREMENT, scheduled_at DATETIME, status TEXT, created_by_id BIGINT, created_by_name TEXT, created_by_role TEXT, reason TEXT, created_at DATETIME, started_at DATETIME, finished_at DATETIME, cancelled_by_name TEXT NOT NULL DEFAULT '', cancelled_by_role TEXT NOT NULL DEFAULT '', result TEXT, error TEXT)`,
	} {
		if _, err := conn.Exec(statement); err != nil {
			t.Fatalf("fixture: %v", err)
		}
	}
	db, err := gorm.Open(postgres.New(postgres.Config{Conn: conn}), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	return db
}

func callPgMaintenanceHandler(t *testing.T, s *Server, method, path string, body any, params gin.Params, handler func(*gin.Context)) (int, map[string]any) {
	t.Helper()
	gin.SetMode(gin.TestMode)
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	var reader *bytes.Reader
	if body != nil {
		raw, _ := json.Marshal(body)
		reader = bytes.NewReader(raw)
	} else {
		reader = bytes.NewReader(nil)
	}
	c.Request = httptest.NewRequest(method, path, reader)
	c.Request.Header.Set("Content-Type", "application/json")
	c.Params = params
	c.Set("user_id", int64(1))
	c.Set("user_role", "operator")
	handler(c)
	var response map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &response)
	return w.Code, response
}

func TestPgMaintenanceScheduleCancelAndThresholds(t *testing.T) {
	db := setupPgMaintenanceTestDB(t)
	s := &Server{db: db}
	now := time.Now().UTC()
	at := now.Add(10 * time.Minute).Truncate(time.Second)
	code, response := callPgMaintenanceHandler(t, s, http.MethodPost, "/api/v1/demo-console/pg-maintenance/schedule",
		map[string]any{"scheduled_at": at.Format(time.RFC3339), "reason": "例行维护"}, nil, s.demoConsolePgMaintenanceSchedule)
	if code != http.StatusOK {
		t.Fatalf("schedule failed: %d %v", code, response)
	}
	data, _ := response["data"].(map[string]any)
	schedule, _ := data["schedule"].(map[string]any)
	if schedule["status"] != "scheduled" || schedule["created_by_name"] != "运维一号" || schedule["created_by_role"] != "operator" {
		t.Fatalf("unexpected schedule: %v", schedule)
	}
	code, response = callPgMaintenanceHandler(t, s, http.MethodPost, "/api/v1/demo-console/pg-maintenance/schedule",
		map[string]any{"scheduled_at": at.Format(time.RFC3339), "reason": "重复"}, nil, s.demoConsolePgMaintenanceSchedule)
	if code != http.StatusConflict {
		t.Fatalf("second active schedule must conflict: %d %v", code, response)
	}
	code, response = callPgMaintenanceHandler(t, s, http.MethodPost, "/api/v1/demo-console/pg-maintenance/schedule",
		map[string]any{"scheduled_at": now.Add(30 * time.Second).Format(time.RFC3339)}, nil, s.demoConsolePgMaintenanceSchedule)
	if code != http.StatusBadRequest {
		t.Fatalf("too soon schedule must be rejected: %d %v", code, response)
	}
	id := int64(schedule["id"].(float64))
	code, response = callPgMaintenanceHandler(t, s, http.MethodPost, "/api/v1/demo-console/pg-maintenance/schedule/1/cancel",
		nil, gin.Params{{Key: "id", Value: jsonNumber(id)}}, s.demoConsolePgMaintenanceCancel)
	if code != http.StatusOK {
		t.Fatalf("cancel failed: %d %v", code, response)
	}
	cancelled, _ := response["data"].(map[string]any)["schedule"].(map[string]any)
	if cancelled["status"] != "cancelled" || cancelled["error"] != "cancelled_by_user" || cancelled["cancelled_by_name"] != "运维一号" {
		t.Fatalf("unexpected cancelled job: %v", cancelled)
	}
	// A running job cannot be cancelled.
	at2 := now.Add(20 * time.Minute).Truncate(time.Second)
	code, response = callPgMaintenanceHandler(t, s, http.MethodPost, "/api/v1/demo-console/pg-maintenance/schedule",
		map[string]any{"scheduled_at": at2.Format(time.RFC3339)}, nil, s.demoConsolePgMaintenanceSchedule)
	if code != http.StatusOK {
		t.Fatalf("reschedule failed: %d %v", code, response)
	}
	secondID := int64(response["data"].(map[string]any)["schedule"].(map[string]any)["id"].(float64))
	if err := db.Exec(`UPDATE pg_freeze_schedule SET status='running', started_at=? WHERE id=?`, now, secondID).Error; err != nil {
		t.Fatal(err)
	}
	code, _ = callPgMaintenanceHandler(t, s, http.MethodPost, "/api/v1/demo-console/pg-maintenance/schedule/2/cancel",
		nil, gin.Params{{Key: "id", Value: jsonNumber(secondID)}}, s.demoConsolePgMaintenanceCancel)
	if code != http.StatusConflict {
		t.Fatalf("running job cancel must conflict: %d", code)
	}

	next := defaultPgMaintenanceThresholds()
	next.MultixactWarnBytes = 512 << 20
	next.MultixactCriticalBytes = 2 << 30
	next.LagWarn = 10_000_000
	next.LagCritical = 20_000_000
	next.DiskWarnPercent = 75
	next.DiskCriticalPercent = 92
	code, response = callPgMaintenanceHandler(t, s, http.MethodPut, "/api/v1/demo-console/pg-maintenance/thresholds",
		next, nil, s.demoConsolePgMaintenanceThresholds)
	if code != http.StatusOK {
		t.Fatalf("threshold update failed: %d %v", code, response)
	}
	loaded := s.pgMaintenanceThresholds(db)
	if loaded.MultixactWarnBytes != 512<<20 || loaded.DiskCriticalPercent != 92 || loaded.UpdatedByName != "运维一号" {
		t.Fatalf("thresholds not persisted: %+v", loaded)
	}
	invalid := next
	invalid.MultixactCriticalBytes = invalid.MultixactWarnBytes
	code, _ = callPgMaintenanceHandler(t, s, http.MethodPut, "/api/v1/demo-console/pg-maintenance/thresholds",
		invalid, nil, s.demoConsolePgMaintenanceThresholds)
	if code != http.StatusBadRequest {
		t.Fatalf("invalid thresholds must be rejected: %d", code)
	}
}

func jsonNumber(id int64) string {
	raw, _ := json.Marshal(id)
	return string(raw)
}

func TestDemoConsolePgMaintenanceReturnsMonitoringAndSchedule(t *testing.T) {
	db := setupPgMaintenanceTestDB(t)
	s := &Server{db: db}
	now := time.Now().UTC()
	path := filepath.Join(t.TempDir(), "pg-maintenance.json")
	raw, _ := json.Marshal(map[string]any{
		"schema_version": 1, "observed_at": now.Add(-10 * time.Second).Format(time.RFC3339),
		"pg_multixact_bytes": 2 << 30, "oldest_multi_xid": 1000000, "next_multixact_id": 106000000,
		"lag": 105000000, "oldest_database": "template0", "oldest_datminmxid": 1000000,
		"telemetry_inbox_relminmxid": 1000000, "errors": []string{},
	})
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PG_MAINTENANCE_PATH", path)
	code, response := callPgMaintenanceHandler(t, s, http.MethodGet, "/api/v1/demo-console/pg-maintenance", nil, nil, s.demoConsolePgMaintenance)
	if code != http.StatusOK {
		t.Fatalf("get failed: %d %v", code, response)
	}
	data, _ := response["data"].(map[string]any)
	monitoring, _ := data["monitoring"].(map[string]any)
	if monitoring["known"] != true || monitoring["status"] != "warn" {
		t.Fatalf("unexpected monitoring status: %v", monitoring)
	}
	thresholds, _ := data["thresholds"].(map[string]any)
	if thresholds["multixact_warn_bytes"] != float64(1<<30) || thresholds["disk_critical_percent"] != float64(90) {
		t.Fatalf("unexpected thresholds: %v", thresholds)
	}
	if data["schedule"] != nil {
		t.Fatalf("expected no active schedule: %v", data["schedule"])
	}
	recent, _ := data["recent"].([]any)
	if len(recent) != 0 {
		t.Fatalf("expected empty recent list: %v", recent)
	}
}
