// capacity-retention is a separate bounded command, never an API startup job.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"
	"powersystem/backend/internal/retention"
)

var envName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

func atomicJSON(dir, name string, v any) error {
	b, e := json.Marshal(v)
	if e != nil {
		return e
	}
	f, e := os.CreateTemp(dir, ".capacity-*")
	if e != nil {
		return e
	}
	temp := f.Name()
	defer os.Remove(temp)
	if e = f.Chmod(0600); e == nil {
		_, e = f.Write(append(b, '\n'))
	}
	if e == nil {
		e = f.Sync()
	}
	closeErr := f.Close()
	if e == nil {
		e = closeErr
	}
	if e != nil {
		return e
	}
	target := filepath.Join(dir, name)
	if s, e := os.Lstat(target); e == nil && (!s.Mode().IsRegular() || s.Mode()&os.ModeSymlink != 0) {
		return errors.New("unsafe_state_path")
	}
	return os.Rename(temp, target)
}
func run(args []string, w io.Writer) int {
	out := retention.NewResult()
	emit := func(code int) int { _ = json.NewEncoder(w).Encode(out); return code }
	blocked := func(reason string) int {
		out.Status = "blocked"
		out.BlockedReasons = append(out.BlockedReasons, reason)
		return emit(2)
	}
	f := flag.NewFlagSet("capacity-retention", flag.ContinueOnError)
	f.SetOutput(io.Discard)
	mode := f.String("mode", "report", "")
	dsnEnv := f.String("dsn-env", "CAPACITY_DATABASE_URL", "")
	state := f.String("state-dir", "", "")
	confirm := f.String("confirm-plan", "", "")
	success := f.Int("success-days", 30, "")
	quarantine := f.Int("quarantined-days", 90, "")
	if f.Parse(args) != nil || f.NArg() != 0 || !envName.MatchString(*dsnEnv) || (*mode != "report" && *mode != "index-plan" && *mode != "plan" && *mode != "apply") {
		return blocked("invalid_arguments")
	}
	policy := retention.Policy{SuccessDays: *success, QuarantinedDays: *quarantine}
	if e := policy.Validate(); e != nil {
		return blocked(retention.SafeError(e))
	}
	dsn := os.Getenv(*dsnEnv)
	if dsn == "" {
		out.Status = "disabled"
		out.BlockedReasons = append(out.BlockedReasons, "database_not_configured")
		return emit(0)
	}
	var plan retention.Plan
	if *mode == "plan" || *mode == "apply" {
		if *state == "" {
			return blocked("state_directory_required")
		}
		if e := os.MkdirAll(*state, 0700); e != nil {
			return blocked("state_directory_unavailable")
		}
		info, e := os.Lstat(*state)
		if e != nil || !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
			return blocked("unsafe_state_path")
		}
		lease, e := os.OpenFile(filepath.Join(*state, "retention.lock"), os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if e != nil {
			return blocked("retention_already_running_or_lock_unavailable")
		}
		_ = lease.Close()
		defer os.Remove(filepath.Join(*state, "retention.lock"))
		if *mode == "apply" {
			if len(*confirm) != 64 {
				return blocked("confirmed_plan_required")
			}
			planPath := filepath.Join(*state, "plan.json")
			info, e := os.Lstat(planPath)
			if e != nil || !info.Mode().IsRegular() {
				return blocked("confirmed_plan_unavailable")
			}
			file, e := os.Open(planPath)
			if e != nil {
				return blocked("confirmed_plan_unavailable")
			}
			opened, e := file.Stat()
			if e != nil || !os.SameFile(info, opened) {
				_ = file.Close()
				return blocked("confirmed_plan_unavailable")
			}
			b, e := io.ReadAll(io.LimitReader(file, 16385))
			_ = file.Close()
			if e != nil || len(b) > 16384 || json.Unmarshal(b, &plan) != nil || plan.ID != *confirm {
				return blocked("confirmed_plan_mismatch")
			}
			if e = retention.ValidatePlan(plan, time.Now().UTC()); e != nil {
				return blocked(retention.SafeError(e))
			}
		}
	}
	config, e := pgx.ParseConfig(dsn)
	if e != nil {
		return blocked("database_configuration_invalid")
	}
	config.ConnectTimeout = 5 * time.Second
	sqlDB := stdlib.OpenDB(*config)
	defer sqlDB.Close()
	sqlDB.SetMaxOpenConns(1)
	sqlDB.SetMaxIdleConns(1)
	db, e := gorm.Open(postgres.New(postgres.Config{Conn: sqlDB}), &gorm.Config{DisableAutomaticPing: true, Logger: logger.Default.LogMode(logger.Silent)})
	if e != nil {
		return blocked("database_connection_failed")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	if e = sqlDB.PingContext(ctx); e != nil {
		return blocked("database_connection_failed")
	}
	m := retention.Manager{DB: db}
	switch *mode {
	case "index-plan":
		out, e = m.IndexPlan(ctx)
	case "report":
		out, e = m.Report(ctx)
	case "plan":
		plan, e = m.Plan(ctx, policy)
		if e == nil {
			if e = atomicJSON(*state, "plan.json", plan); e != nil {
				return blocked("plan_persistence_failed")
			}
			out.Status = "planned"
			out.PlanID = plan.ID
			out.Counts["source_rows"] = plan.SourceRows
			out.Counts["first_batch_max_rows"] = plan.CandidateRows
		}
	case "apply":
		out, e = m.Apply(ctx, plan)
	}
	if e != nil {
		out.Status = "blocked"
		out.BlockedReasons = append(out.BlockedReasons, retention.SafeError(e))
	}
	if *mode == "apply" {
		if saveErr := atomicJSON(*state, "last-result.json", out); saveErr != nil {
			return blocked("result_persistence_failed")
		}
	}
	if e != nil {
		return emit(2)
	}
	return emit(0)
}
func main() { os.Exit(run(os.Args[1:], os.Stdout)) }
