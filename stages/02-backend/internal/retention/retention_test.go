package retention

import (
	"context"
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	osexec "os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"powersystem/backend/internal/energy"
	"powersystem/backend/internal/service"
)

var testNow = time.Date(2026, 12, 6, 0, 0, 0, 0, time.UTC)

const testDay = "2026-08-01"

var testPolicy = Policy{30, 90}

func TestPlanIntegrityAndExactGaps(t *testing.T) {
	p := Plan{SchemaVersion: 1, DeviceID: 1, Day: testDay, Policy: testPolicy, CreatedAt: testNow, ExpiresAt: testNow.Add(time.Minute)}
	p.ID = DigestPlan(p)
	if err := ValidatePlan(p, testNow); err != nil {
		t.Fatal(err)
	}
	p.SourceRows++
	if ValidatePlan(p, testNow) == nil {
		t.Fatal("changed plan accepted")
	}
	got, e := exactRanges(nil, []detail{{Seq: 1, RunID: "r"}, {Seq: 3, RunID: "r"}, {Seq: 4, RunID: "r"}})
	if e != nil || len(got) != 2 || got[0].End != 1 || got[1].Start != 3 {
		t.Fatalf("gap merged: %+v %v", got, e)
	}
	rows := make([]detail, 257)
	for i := range rows {
		rows[i] = detail{Seq: int64(2 * i), RunID: "r"}
	}
	if fragmentPreflight(rows) == nil {
		t.Fatal("fragmented day accepted")
	}
	if SafeError(fmt.Errorf("secret-dsn payload")) != "database_operation_failed" {
		t.Fatal("unsafe error")
	}
}

func fixture(t *testing.T) *gorm.DB {
	t.Helper()
	dsn := os.Getenv("CAPACITY_TEST_DATABASE_URL")
	root := os.Getenv("CAPACITY_TEST_ROOT")
	if dsn == "" {
		t.Skip("own disposable PostgreSQL not configured")
	}
	if !strings.HasPrefix(root, "/tmp/ps-cap-pg-") || filepath.Dir(root) != "/tmp" {
		t.Fatal("test root guard")
	}
	u, e := url.Parse(dsn)
	if e != nil || u.Hostname() != "127.0.0.1" || u.User.Username() != "cap_test" || strings.TrimPrefix(u.Path, "/") != "cap_retention_"+strings.ReplaceAll(strings.TrimPrefix(filepath.Base(root), "ps-cap-pg-"), "_", "") {
		t.Fatal("test identity guard")
	}
	open := func(dsn string) *gorm.DB {
		db, e := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
		if e != nil {
			t.Fatal(e)
		}
		return db
	}
	admin := open(dsn)
	adminSQL, _ := admin.DB()
	t.Cleanup(func() { _ = adminSQL.Close() })
	var identity struct {
		DB, Usr, Address, DataDirectory string
		Port                            int
	}
	if e = admin.Raw(`SELECT current_database() AS db,current_user AS usr,host(inet_server_addr()) AS address,inet_server_port() AS port,current_setting('data_directory') AS data_directory`).Scan(&identity).Error; e != nil {
		t.Fatal(e)
	}
	if identity.DB != strings.TrimPrefix(u.Path, "/") || identity.Usr != "cap_test" || identity.Address != "127.0.0.1" || fmt.Sprint(identity.Port) != u.Port() || identity.DataDirectory != root+"/data" {
		t.Fatal("server identity guard")
	}
	schema := fmt.Sprintf("cap_test_%x", time.Now().UnixNano())
	if e = admin.Exec(`CREATE SCHEMA ` + schema).Error; e != nil {
		t.Fatal(e)
	}
	q := u.Query()
	q.Set("search_path", schema)
	u.RawQuery = q.Encode()
	db := open(u.String())
	pool, _ := db.DB()
	pool.SetMaxOpenConns(6)
	t.Cleanup(func() {
		_ = pool.Close()
		if e := admin.Exec(`DROP SCHEMA ` + schema + ` CASCADE`).Error; e != nil {
			t.Error(e)
		}
	})
	for _, name := range []string{"001_init.sql", "003_energy.sql", "011_alarm_maintenance.sql", "014_telemetry_reliability.sql", "015_telemetry_scheduler.sql", "016_telemetry_realtime.sql", "017_availability_rollups.sql", "manual/025_capacity_retention.sql"} {
		b, e := os.ReadFile(filepath.Join("..", "..", "deploy", "postgres", name))
		if e != nil {
			t.Fatal(e)
		}
		if e = db.Transaction(func(tx *gorm.DB) error { return tx.Exec(string(b)).Error }); e != nil {
			t.Fatalf("%s: %v", name, e)
		}
	}
	b, e := os.ReadFile(filepath.Join("..", "..", "deploy", "postgres", "manual", "026_capacity_retention_indexes.sql"))
	if e != nil {
		t.Fatal(e)
	}
	for _, stmt := range strings.Split(string(b), ";") {
		if strings.TrimSpace(stmt) != "" {
			if e = db.Exec(stmt).Error; e != nil {
				t.Fatal(e)
			}
		}
	}
	exec(t, db, `INSERT INTO devices(id,device_code,name,dev_type,station_code) VALUES(1,'cap-test','test','inverter','test')`)
	exec(t, db, `UPDATE capacity_retention_control SET enabled=true,realtime_healthy_at=clock_timestamp(),observed_free_bytes=100*1024::bigint*1024*1024`)
	return db
}
func exec(t *testing.T, db *gorm.DB, sql string, args ...any) {
	t.Helper()
	if e := db.Exec(sql, args...).Error; e != nil {
		t.Fatal(e)
	}
}
func count(t *testing.T, db *gorm.DB, sql string, args ...any) int64 {
	t.Helper()
	var n int64
	if e := db.Raw(sql, args...).Scan(&n).Error; e != nil {
		t.Fatal(e)
	}
	return n
}
func seed(t *testing.T, db *gorm.DB, n int) {
	start := mustStart(testDay)
	exec(t, db, `INSERT INTO telemetry_inbox(run_id,device_id,seq,ts_ms,payload,received_at,processed_at,business_state,td_confirmed_at)
 SELECT 'test-run',1,g,?::bigint+g*1000,'{"power":1,"sensitive":"must-not-survive"}'::jsonb,?::timestamptz,?::timestamptz,'success',?::timestamptz FROM generate_series(1,?) g`, start+60000, time.UnixMilli(start), time.UnixMilli(start), time.UnixMilli(start), n)
	exec(t, db, `INSERT INTO energy_daily(device_id,day,kwh,segments_count,source_quality,covered_ms,gap_count,max_gap_ms) VALUES(1,?,42,10,'verified',86400000,0,0)`, testDay)
	exec(t, db, `INSERT INTO availability_hourly(device_id,hour_ms,computed_generation,covered_ms,running_ms,stopped_ms,fault_ms,unknown_ms,computed_at)
 SELECT 1,?::bigint+g*3600000,1,3600000,3600000,0,0,0,now() FROM generate_series(0,23) g`, start)
}
func manager(db *gorm.DB) Manager { return Manager{DB: db, Now: func() time.Time { return testNow }} }
func plan(t *testing.T, db *gorm.DB) Plan {
	t.Helper()
	p, e := manager(db).Plan(context.Background(), testPolicy)
	if e != nil {
		t.Fatal(e)
	}
	return p
}

func TestPostgresRetentionEndToEnd(t *testing.T) {
	db := fixture(t)
	seed(t, db, 1203)
	exec(t, db, `INSERT INTO telemetry_snapshots VALUES(1,2,?,now())`, mustStart(testDay)+62000)
	exec(t, db, `INSERT INTO telemetry_alarm_progress VALUES(1,3,?)`, mustStart(testDay)+63000)
	exec(t, db, `INSERT INTO telemetry_compensations(request_id,inbox_id,actor,reason,prior_state,outcome) VALUES('req',4,'tester','review','{"payload":"must-not-survive","business_state":"quarantined"}','isolated_requeued')`)
	p := plan(t, db)
	out, e := manager(db).Apply(context.Background(), p)
	if e != nil {
		t.Fatal(e)
	}
	if out.Counts["deleted_rows"] != 1200 || out.Counts["protected_rows"] != 3 || out.Reclaim["os_bytes_released"] != 0 {
		t.Fatalf("result %+v", out)
	}
	if count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 3 || count(t, db, `SELECT deleted_rows FROM capacity_day_seals`) != 1200 {
		t.Fatal("wrong deletion")
	}
	if count(t, db, `SELECT kwh::bigint FROM energy_daily`) != 42 {
		t.Fatal("aggregate changed")
	}
	if count(t, db, `SELECT count(*) FROM capacity_compensation_history WHERE prior_summary::text LIKE '%must-not-survive%'`) != 0 {
		t.Fatal("payload in sparse audit")
	}
	outcome, e := service.CompensateTelemetry(db, 4, "req", "tester", "review", true)
	if e != nil || outcome != "isolated_requeued" {
		t.Fatalf("archive replay %s %v", outcome, e)
	}
	if _, e = service.CompensateTelemetry(db, 4, "req", "other", "review", true); e == nil || !strings.Contains(e.Error(), "conflict") {
		t.Fatal("conflicting request accepted")
	}
	if _, e = service.CompensateTelemetry(db, 2, "new", "tester", "review", true); e == nil || e.Error() != "history_pruned" {
		t.Fatalf("sealed replay %v", e)
	}
	// Exact sequence identity survives even when replay changes its timestamp.
	exec(t, db, `INSERT INTO telemetry_inbox(run_id,device_id,seq,ts_ms,payload) VALUES('test-run',1,4,?,'{}')`, testNow.UnixMilli())
	exec(t, db, `INSERT INTO telemetry_inbox(run_id,device_id,seq,ts_ms,payload) VALUES('late-run',1,1,?,'{}')`, mustStart(testDay)+120000)
	if count(t, db, `SELECT sum(rejected_count) FROM capacity_rejections`) != 2 || count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 3 {
		t.Fatal("late insert reopened history")
	}
	// In-flight rebuild took its input before sealing; its stale output cannot commit.
	exec(t, db, `UPDATE energy_daily SET kwh=0 WHERE device_id=1; UPDATE availability_hourly SET running_ms=0,stopped_ms=3600000`)
	exec(t, db, `INSERT INTO energy_dirty_days VALUES(1,?,now()) ON CONFLICT DO NOTHING`, testDay)
	if count(t, db, `SELECT kwh::bigint FROM energy_daily`) != 42 || count(t, db, `SELECT count(*) FROM energy_dirty_days`) != 0 || count(t, db, `SELECT sum(stopped_ms) FROM availability_hourly`) != 0 {
		t.Fatal("sealed derived data mutated")
	}
	again, e := manager(db).Apply(context.Background(), p)
	if e != nil || again.Counts["deleted_rows"] != 0 {
		t.Fatalf("not idempotent %+v %v", again, e)
	}
	var summary []byte
	if e = db.Raw(`SELECT deleted_summary FROM capacity_day_seals`).Row().Scan(&summary); e != nil {
		t.Fatal(e)
	}
	var audit auditSummary
	if json.Unmarshal(summary, &audit) != nil || audit.Rows != 1200 || len(audit.Failures) != 1 {
		t.Fatal("audit counters")
	}
}

func TestPostgresEligibilityAndPreflight(t *testing.T) {
	for _, tc := range []struct{ name, sql, reason string }{
		{"pending", `UPDATE telemetry_inbox SET business_state='pending',processed_at=NULL WHERE id=1`, "unfinished_hold_or_recent_neighbor"},
		{"hold", `UPDATE telemetry_inbox SET retention_hold=true WHERE id=1`, "unfinished_hold_or_recent_neighbor"},
		{"unconfirmed", `UPDATE telemetry_inbox SET td_confirmed_at=NULL WHERE id=1`, "unfinished_hold_or_recent_neighbor"},
		{"abandoned", `UPDATE telemetry_inbox SET failure_code='owner_abandoned' WHERE id=1`, "unfinished_hold_or_recent_neighbor"},
		{"quarantine-unapproved", `UPDATE telemetry_inbox SET business_state='quarantined' WHERE id=1`, "unfinished_hold_or_recent_neighbor"},
		{"dirty", `INSERT INTO energy_dirty_days VALUES(1,'2026-08-01',now())`, "energy_recalculation_pending"},
		{"energy", `UPDATE energy_daily SET covered_ms=0`, "energy_quality_unverified"},
		{"availability", `UPDATE availability_hourly SET generation=2`, "availability_quality_unverified"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			db := fixture(t)
			seed(t, db, 10)
			exec(t, db, tc.sql)
			_, e := manager(db).Plan(context.Background(), testPolicy)
			if e == nil || SafeError(e) != tc.reason {
				t.Fatalf("reason %v", e)
			}
			if count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 10 {
				t.Fatal("planning mutated rows")
			}
		})
	}
	t.Run("fragmented-before-first-delete", func(t *testing.T) {
		db := fixture(t)
		seed(t, db, 600)
		// Populate a separate sparse run initially; identity updates are prohibited.
		exec(t, db, `INSERT INTO telemetry_inbox(run_id,device_id,seq,ts_ms,payload,received_at,processed_at,business_state,td_confirmed_at) SELECT 'sparse',1,g*2,?::bigint+g*1000,'{}',?::timestamptz,?::timestamptz,'success',now() FROM generate_series(1,300) g`, mustStart(testDay)+1000000, time.UnixMilli(mustStart(testDay)), time.UnixMilli(mustStart(testDay)))
		_, e := manager(db).Plan(context.Background(), testPolicy)
		if e == nil || SafeError(e) != "deleted_identity_fragment_budget" {
			t.Fatalf("fragment reason %v", e)
		}
		if count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 900 || count(t, db, `SELECT count(*) FROM capacity_day_seals`) != 0 {
			t.Fatal("fragmented day partially deleted")
		}
	})
}

func TestPostgresProtectedDayDoesNotBlockAnotherDevice(t *testing.T) {
	db := fixture(t)
	seed(t, db, 10)
	exec(t, db, `INSERT INTO energy_dirty_days VALUES(1,'2026-08-01',now())`)
	exec(t, db, `INSERT INTO devices(id,device_code,name,dev_type,station_code) VALUES(2,'cap-test-2','test','inverter','test')`)
	exec(t, db, `INSERT INTO telemetry_inbox(run_id,device_id,seq,ts_ms,payload,received_at,processed_at,business_state,td_confirmed_at) SELECT run_id,2,seq,ts_ms,payload,received_at,processed_at,business_state,td_confirmed_at FROM telemetry_inbox WHERE device_id=1`)
	exec(t, db, `INSERT INTO energy_daily(device_id,day,kwh,segments_count,source_quality,covered_ms,gap_count,max_gap_ms) SELECT 2,day,kwh,segments_count,source_quality,covered_ms,gap_count,max_gap_ms FROM energy_daily WHERE device_id=1`)
	exec(t, db, `INSERT INTO availability_hourly(device_id,hour_ms,computed_generation,covered_ms,running_ms,stopped_ms,fault_ms,unknown_ms,computed_at) SELECT 2,hour_ms,computed_generation,covered_ms,running_ms,stopped_ms,fault_ms,unknown_ms,computed_at FROM availability_hourly WHERE device_id=1`)
	p := plan(t, db)
	if p.DeviceID != 2 {
		t.Fatalf("selected protected device %d", p.DeviceID)
	}
	out, e := manager(db).Apply(context.Background(), p)
	if e != nil || out.Counts["deleted_rows"] != 9 || count(t, db, `SELECT count(*) FROM telemetry_inbox WHERE device_id=1`) != 10 {
		t.Fatalf("protected day blocked progress: %+v %v", out, e)
	}
}

func TestPostgresAtomicRollbackAndResume(t *testing.T) {
	db := fixture(t)
	seed(t, db, 601)
	p := plan(t, db)
	exec(t, db, `CREATE FUNCTION cap_test_fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected'; END; $$; CREATE TRIGGER cap_test_fail BEFORE DELETE ON telemetry_inbox FOR EACH ROW EXECUTE FUNCTION cap_test_fail()`)
	if out, e := manager(db).Apply(context.Background(), p); e == nil {
		t.Fatal("fault accepted")
	} else if out.AuditID != "" || out.Counts["deleted_rows"] != 0 || out.Counts["scanned_rows"] != 0 {
		t.Fatal("rolled back work reported as committed")
	}
	if count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 601 || count(t, db, `SELECT count(*) FROM capacity_day_seals`) != 0 || count(t, db, `SELECT count(*) FROM capacity_deleted_ranges`) != 0 {
		t.Fatal("transaction partially committed")
	}
	exec(t, db, `DROP TRIGGER cap_test_fail ON telemetry_inbox`)
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		defer cancel()
		for i := 0; i < 200; i++ {
			if count(t, db, `SELECT count(*) FROM capacity_day_seals`) > 0 {
				return
			}
			time.Sleep(5 * time.Millisecond)
		}
	}()
	_, _ = manager(db).Apply(ctx, p)
	if count(t, db, `SELECT count(*) FROM capacity_day_seals`) != 1 {
		t.Fatal("no committed checkpoint")
	}
	resume := plan(t, db)
	if !resume.Resume {
		t.Fatal("did not resume")
	}
	out, e := manager(db).Apply(context.Background(), resume)
	if e != nil {
		t.Fatal(e)
	}
	if count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 1 || count(t, db, `SELECT deleted_rows FROM capacity_day_seals`) != 600 {
		t.Fatalf("resume failed %+v", out)
	}
}

func TestPostgresIdentityReferencesAndLockBudget(t *testing.T) {
	db := fixture(t)
	seed(t, db, 10)
	p := plan(t, db)
	exec(t, db, `CREATE TABLE cap_unknown_ref(id bigint REFERENCES telemetry_inbox(id))`)
	if _, e := manager(db).Apply(context.Background(), p); e == nil || SafeError(e) != "unknown_inbox_foreign_key" {
		t.Fatalf("unknown FK %v", e)
	}
	exec(t, db, `DROP TABLE cap_unknown_ref`)
	tx := db.Begin()
	if e := deviceLock(tx, 1); e != nil {
		t.Fatal(e)
	}
	start := time.Now()
	_, e := manager(db).Apply(context.Background(), p)
	_ = tx.Rollback()
	if e == nil || time.Since(start) > time.Second {
		t.Fatalf("lock budget %v", e)
	}
	p.Identity.Port++
	p.ID = DigestPlan(p)
	if _, e = manager(db).Apply(context.Background(), p); e == nil || SafeError(e) != "plan_identity_changed" {
		t.Fatalf("identity changed %v", e)
	}
	if count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 10 {
		t.Fatal("guard deleted")
	}
}

func TestPostgresEnergySummaryWithoutRawDetail(t *testing.T) {
	db := fixture(t)
	s, e := energy.ReadSummary(context.Background(), db, testNow)
	if e != nil || s.RetainedKWh != nil || s.StartMS != nil {
		t.Fatalf("empty summary %+v %v", s, e)
	}
	seed(t, db, 3)
	exec(t, db, `DELETE FROM telemetry_inbox`)
	s, e = energy.ReadSummary(context.Background(), db, testNow)
	if e != nil || s.RetainedKWh == nil || *s.RetainedKWh != 42 || s.StartMS == nil || *s.StartMS != mustStart(testDay) {
		t.Fatalf("retained summary %+v %v", s, e)
	}
}

func TestPostgresFenceAfterWaitingOnConcurrentSeal(t *testing.T) {
	for _, statement := range []string{
		`UPDATE energy_daily SET kwh=0 WHERE device_id=1`,
		`UPDATE availability_hourly SET running_ms=0,stopped_ms=3600000 WHERE device_id=1`,
		`INSERT INTO energy_dirty_days(device_id,day) VALUES(1,'2026-08-01')`,
		fmt.Sprintf(`INSERT INTO telemetry_inbox(run_id,device_id,seq,ts_ms,payload) VALUES('late',1,999,%d,'{}')`, mustStart(testDay)+30000),
	} {
		t.Run(strings.Fields(statement)[0]+"-"+strings.Fields(statement)[2], func(t *testing.T) {
			db := fixture(t)
			seed(t, db, 10)
			writer := db.Begin()
			defer writer.Rollback()
			var pid int
			if e := writer.Raw(`SELECT pg_backend_pid()`).Scan(&pid).Error; e != nil {
				t.Fatal(e)
			}
			// The worker has read old raw input, but has not yet written its result.
			if count(t, writer, `SELECT count(*) FROM telemetry_inbox`) != 10 {
				t.Fatal("missing source")
			}
			seal := db.Begin()
			defer seal.Rollback()
			if e := deviceLock(seal, 1); e != nil {
				t.Fatal(e)
			}
			exec(t, seal, `INSERT INTO capacity_day_seals(device_id,day,state,energy_rule,availability_rule,energy_snapshot,availability_snapshot,source_first_ms,source_rows,policy,source_summary) VALUES(1,?,'sealed',?,?,'{}','[]',?,10,'{"success_days":30,"quarantined_days":90}','{}')`, testDay, EnergyRule, AvailabilityRule, mustStart(testDay))
			done := make(chan *gorm.DB, 1)
			go func() { done <- writer.Exec(statement) }()
			waiting := false
			for i := 0; i < 100; i++ {
				if count(t, db, `SELECT count(*) FROM pg_locks WHERE pid=? AND locktype='advisory' AND NOT granted`, pid) > 0 {
					waiting = true
					break
				}
				time.Sleep(5 * time.Millisecond)
			}
			if !waiting {
				_ = seal.Rollback()
				r := <-done
				t.Fatalf("writer did not wait: %v", r.Error)
			}
			if e := seal.Commit().Error; e != nil {
				t.Fatal(e)
			}
			r := <-done
			if r.Error != nil || r.RowsAffected != 0 {
				t.Fatalf("stale write accepted %d %v", r.RowsAffected, r.Error)
			}
			if e := writer.Commit().Error; e != nil {
				t.Fatal(e)
			}
			if count(t, db, `SELECT kwh::bigint FROM energy_daily`) != 42 || count(t, db, `SELECT count(*) FROM energy_dirty_days`) != 0 || count(t, db, `SELECT sum(stopped_ms) FROM availability_hourly`) != 0 || count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 10 {
				t.Fatal("fence failed")
			}
			rr := db.Begin()
			exec(t, rr, `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ`)
			if e := rr.Exec(`UPDATE energy_daily SET kwh=0`).Error; e == nil || !strings.Contains(e.Error(), "capacity_requires_read_committed") {
				t.Fatalf("unsafe isolation accepted %v", e)
			}
			_ = rr.Rollback()
		})
	}
}

func TestPostgresSeparateCLIProcesses(t *testing.T) {
	cli := os.Getenv("CAPACITY_TEST_CLI")
	if cli == "" {
		t.Skip("isolated CLI binary not configured")
	}
	db := fixture(t)
	seed(t, db, 1003)
	dsn := db.Dialector.(*postgres.Dialector).Config.DSN
	state := t.TempDir()
	run := func(args ...string) Result {
		t.Helper()
		cmd := osexec.Command(cli, args...)
		cmd.Env = append(os.Environ(), "CAPACITY_DATABASE_URL="+dsn)
		b, e := cmd.CombinedOutput()
		if e != nil {
			t.Fatalf("CLI failed %s %v", b, e)
		}
		var out Result
		if e = json.Unmarshal(b, &out); e != nil {
			t.Fatalf("CLI non-JSON %s", b)
		}
		return out
	}
	report := run()
	if report.Status != "report" || count(t, db, `SELECT count(*) FROM capacity_day_seals`) != 0 {
		t.Fatal("default was not read only")
	}
	p := run("--mode", "plan", "--state-dir", state)
	if p.Status != "planned" {
		t.Fatal(p)
	}
	out := run("--mode", "apply", "--state-dir", state, "--confirm-plan", p.PlanID)
	if out.Counts["deleted_rows"] != 1002 {
		t.Fatalf("CLI apply %+v", out)
	}
	repeat := run("--mode", "apply", "--state-dir", state, "--confirm-plan", p.PlanID)
	if repeat.Counts["deleted_rows"] != 0 {
		t.Fatal("CLI not idempotent")
	}
	if count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 1 {
		t.Fatal("CLI wrong rows")
	}
	files, e := os.ReadDir(state)
	if e != nil || len(files) != 2 {
		t.Fatalf("unbounded CLI state files %d %v", len(files), e)
	}
}
