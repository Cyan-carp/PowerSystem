package retention

import (
	"context"
	"strings"
	"testing"

	"gorm.io/gorm"
)

func TestPostgresIndexPreparationReuse(t *testing.T) {
	db := fixture(t)
	exec(t, db, `DROP INDEX idx_capacity_device_day`)
	exec(t, db, `DROP INDEX idx_capacity_device_cursor`)
	// The existing migrations already supply the production DESC cursor index.
	out, err := manager(db).IndexPlan(context.Background())
	if err != nil || out.IndexPreparation == nil || !out.IndexPreparation.Ready {
		t.Fatalf("existing structural indexes rejected: %+v %v", out, err)
	}
	p := out.IndexPreparation
	if len(p.Reused) != 3 || p.Reused[1].IndexName != "idx_inbox_energy_sources" || p.Reused[2].IndexName != "idx_inbox_latest_receipt" {
		t.Fatalf("wrong reused indexes: %+v", p)
	}
	// Multiple equivalent indexes must not make a count-based gate fail.
	exec(t, db, `CREATE INDEX another_day ON telemetry_inbox(device_id,ts_ms,id)`)
	seed(t, db, 7)
	plan := plan(t, db)
	result, err := manager(db).Apply(context.Background(), plan)
	if err != nil || result.Counts["deleted_rows"] != 6 {
		t.Fatalf("reuse did not reach bounded cleanup: %+v %v", result, err)
	}
	exec(t, db, `INSERT INTO telemetry_inbox(run_id,device_id,seq,ts_ms,payload) VALUES('late',1,8,?,'{}')`, mustStart(testDay)+65000)
	if count(t, db, `SELECT count(*) FROM telemetry_inbox WHERE run_id='late'`) != 0 || count(t, db, `SELECT sum(rejected_count) FROM capacity_rejections`) != 1 {
		t.Fatal("sealed day accepted a late write")
	}
}

func TestPostgresIndexPreparationMissingBeforeMigration(t *testing.T) {
	db := fixture(t)
	exec(t, db, `DROP TABLE capacity_retention_control`)
	exec(t, db, `DROP INDEX idx_capacity_terminal_time`)
	before := count(t, db, `SELECT count(*) FROM pg_class WHERE relnamespace=current_schema()::regnamespace`)
	out, err := manager(db).IndexPlan(context.Background())
	if err != nil || out.IndexPreparation == nil || out.IndexPreparation.Ready || len(out.IndexPreparation.Missing) != 1 {
		t.Fatalf("pre-migration catalog plan: %+v %v", out, err)
	}
	missing := out.IndexPreparation.Missing[0]
	if missing.Role != "terminal_time" || missing.NameCollision || !strings.HasPrefix(missing.CreateSQL, "CREATE INDEX CONCURRENTLY idx_capacity_terminal_time ON ") {
		t.Fatalf("incorrect missing index plan: %+v", missing)
	}
	if count(t, db, `SELECT count(*) FROM pg_class WHERE relnamespace=current_schema()::regnamespace`) != before || count(t, db, `SELECT count(*) FROM telemetry_inbox`) != 0 {
		t.Fatal("read-only index plan changed schema/data")
	}
	// Generated SQL is a standalone concurrent statement, not a DO/transaction.
	exec(t, db, missing.CreateSQL)
	out, err = manager(db).IndexPlan(context.Background())
	if err != nil || !out.IndexPreparation.Ready {
		t.Fatalf("prepared index not recognized: %+v %v", out, err)
	}
}

func TestPostgresIndexPreparationRejectsIncompatible(t *testing.T) {
	cases := map[string]string{
		"wrong_order":    "(ts_ms,device_id,id)",
		"extra_key":      "(device_id,ts_ms,id,seq)",
		"include":        "(device_id,ts_ms,id) INCLUDE(seq)",
		"partial":        "(device_id,ts_ms,id) WHERE processed_at IS NOT NULL",
		"expression":     "(device_id,(ts_ms+0),id)",
		"descending_day": "(device_id,ts_ms DESC,id)",
		"brin":           "USING brin(device_id,ts_ms,id)",
	}
	for name, definition := range cases {
		t.Run(name, func(t *testing.T) {
			db := fixture(t)
			exec(t, db, `DROP INDEX idx_capacity_device_day`)
			exec(t, db, `DROP INDEX idx_inbox_energy_sources`)
			exec(t, db, `CREATE INDEX idx_capacity_device_day ON telemetry_inbox `+definition)
			out, err := manager(db).IndexPlan(context.Background())
			if SafeError(err) != "retention_index_name_conflict" || out.IndexPreparation == nil || out.IndexPreparation.Ready || len(out.IndexPreparation.Missing) != 1 || !out.IndexPreparation.Missing[0].NameCollision || out.IndexPreparation.Missing[0].CreateSQL != "" {
				t.Fatalf("incompatible index accepted/auto-replaced: %+v %v", out, err)
			}
			if err = bounded(db, func(tx *gorm.DB) error { _, e := prerequisites(tx, false); return e }); SafeError(err) != "retention_indexes_not_prepared" {
				t.Fatalf("cleanup gate bypassed: %v", err)
			}
		})
	}
}

func TestPostgresIndexPreparationPartialCursorRejected(t *testing.T) {
	db := fixture(t)
	exec(t, db, `DROP INDEX idx_capacity_device_cursor`)
	exec(t, db, `DROP INDEX idx_inbox_latest_receipt`)
	// idx_inbox_restore has the right keys, but excludes non-terminal rows.
	out, err := manager(db).IndexPlan(context.Background())
	if err != nil || out.IndexPreparation == nil || out.IndexPreparation.Ready || len(out.IndexPreparation.Missing) != 1 || out.IndexPreparation.Missing[0].Role != "device_cursor" {
		t.Fatalf("partial cursor accepted: %+v %v", out, err)
	}
}
