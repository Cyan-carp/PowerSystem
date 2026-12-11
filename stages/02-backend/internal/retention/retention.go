// Package retention implements bounded, fail-closed inbox detail retention.
// It never installs migrations/indexes, enables a worker, or performs a table
// rewrite. Long-lived statistics and exact deleted identities survive cleanup.
package retention

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"

	"gorm.io/gorm"
)

const EnergyRule = "energy-daily-v1"
const AvailabilityRule = "availability-v1"
const MaxDayRows = 50000

var china = time.FixedZone("Asia/Shanghai", 8*3600)

type Policy struct {
	SuccessDays     int `json:"success_days"`
	QuarantinedDays int `json:"quarantined_days"`
}

func (p Policy) Validate() error {
	if p.SuccessDays < 30 || p.SuccessDays > 3650 || p.QuarantinedDays < 90 || p.QuarantinedDays > 3650 {
		return errors.New("invalid_retention_policy")
	}
	return nil
}

type Identity struct {
	Database    string `json:"database"`
	Address     string `json:"address"`
	Port        int    `json:"port"`
	Schema      string `json:"schema"`
	DatabaseOID int64  `json:"database_oid"`
}
type Plan struct {
	SchemaVersion int       `json:"schema_version"`
	ID            string    `json:"plan_id"`
	Identity      Identity  `json:"identity"`
	DeviceID      int64     `json:"device_id"`
	Day           string    `json:"day"`
	Policy        Policy    `json:"policy"`
	CreatedAt     time.Time `json:"created_at"`
	ExpiresAt     time.Time `json:"expires_at"`
	SourceRows    int64     `json:"source_rows"`
	CandidateRows int64     `json:"candidate_rows"`
	Resume        bool      `json:"resume"`
}
type Result struct {
	SchemaVersion    int               `json:"schema_version"`
	ResourceID       string            `json:"resource_id"`
	Status           string            `json:"status"`
	PlanID           string            `json:"plan_id,omitempty"`
	AuditID          string            `json:"audit_id,omitempty"`
	Counts           map[string]int64  `json:"counts"`
	Budget           map[string]int64  `json:"budget"`
	Reclaim          map[string]any    `json:"reclaim"`
	BlockedReasons   []string          `json:"blocked_reasons"`
	IndexPreparation *IndexPreparation `json:"index_preparation,omitempty"`
}

func NewResult() Result {
	return Result{SchemaVersion: 1, ResourceID: "pg_inbox", Status: "report", Counts: map[string]int64{}, Budget: map[string]int64{"batch_rows": 500, "candidate_days": 16, "round_ms": 30000, "lock_ms": 100, "statement_ms": 2000, "throttle_ms": 200}, Reclaim: map[string]any{"os_bytes_released": 0, "physical_rewrite": "not_performed", "internal_reuse": "eligible_after_mvcc_cleanup"}, BlockedReasons: []string{}}
}
func DigestPlan(p Plan) string {
	p.ID = ""
	b, _ := json.Marshal(p)
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}
func ValidatePlan(p Plan, now time.Time) error {
	if p.SchemaVersion != 1 || p.DeviceID <= 0 || len(p.ID) != 64 || p.ID != DigestPlan(p) || p.CreatedAt.After(now.Add(time.Second)) || !p.ExpiresAt.After(now) || p.ExpiresAt.Sub(p.CreatedAt) > 10*time.Minute {
		return errors.New("invalid_or_expired_plan")
	}
	if _, err := time.Parse("2006-01-02", p.Day); err != nil {
		return errors.New("invalid_plan_day")
	}
	return p.Policy.Validate()
}

type Manager struct {
	DB  *gorm.DB
	Now func() time.Time
}

func (m Manager) now() time.Time {
	if m.Now != nil {
		return m.Now().UTC()
	}
	return time.Now().UTC()
}
func identity(db *gorm.DB) (i Identity, err error) {
	err = db.Raw(`SELECT current_database() AS database,host(inet_server_addr()) AS address,inet_server_port() AS port,current_schema() AS schema,(SELECT oid::bigint FROM pg_database WHERE datname=current_database()) AS database_oid`).Scan(&i).Error
	return
}

// Every statement has a server timeout as well as the caller's whole-round
// context. The CLI configures the dedicated pool to one connection.
func bounded(db *gorm.DB, fn func(*gorm.DB) error) error {
	return db.Transaction(func(tx *gorm.DB) error {
		if err := tx.Exec(`SET LOCAL lock_timeout='100ms'`).Error; err != nil {
			return err
		}
		if err := tx.Exec(`SET LOCAL statement_timeout='2s'`).Error; err != nil {
			return err
		}
		return fn(tx)
	})
}
func prerequisites(tx *gorm.DB, requireEnabled bool) (Identity, error) {
	id, err := identity(tx)
	if err != nil {
		return id, errors.New("database_identity_unavailable")
	}
	var isolation string
	if err = tx.Raw(`SHOW transaction_isolation`).Scan(&isolation).Error; err != nil {
		return id, err
	}
	if isolation != "read committed" {
		return id, errors.New("retention_isolation_unsupported")
	}
	var installed bool
	if err = tx.Raw(`SELECT to_regclass('capacity_retention_control') IS NOT NULL`).Scan(&installed).Error; err != nil {
		return id, err
	}
	if !installed {
		return id, errors.New("retention_migration_not_prepared")
	}
	var c struct {
		SchemaVersion                           int
		DatabaseName, ServerAddress, SchemaName string
		ServerPort                              int
		Enabled                                 bool
		Healthy                                 bool
		Space                                   bool
	}
	r := tx.Raw(`SELECT schema_version,database_name,server_address,server_port,schema_name,enabled,
 realtime_healthy_at BETWEEN clock_timestamp()-interval '2 minutes' AND clock_timestamp()+interval '5 seconds' AS healthy,
 observed_free_bytes>=min_free_bytes AS space FROM capacity_retention_control WHERE id=1 FOR SHARE`).Scan(&c)
	if r.Error != nil {
		return id, r.Error
	}
	if r.RowsAffected != 1 || c.SchemaVersion != 1 || c.DatabaseName != id.Database || c.ServerAddress != id.Address || c.ServerPort != id.Port || c.SchemaName != id.Schema {
		return id, errors.New("database_identity_mismatch")
	}
	var maintenance bool
	r = tx.Raw(`SELECT enabled FROM alarm_maintenance_state WHERE id=1 FOR SHARE`).Scan(&maintenance)
	if r.Error != nil {
		return id, r.Error
	}
	if r.RowsAffected != 1 || maintenance {
		return id, errors.New("business_maintenance_closed")
	}
	if requireEnabled && (!c.Enabled || !c.Healthy || !c.Space) {
		return id, errors.New("retention_paused_health_or_space")
	}
	indexes, err := inspectIndexes(tx)
	if err != nil {
		return id, err
	}
	if !indexes.Ready {
		return id, errors.New("retention_indexes_not_prepared")
	}
	var n int64
	if err = tx.Raw(`SELECT count(*) FROM pg_trigger t WHERE NOT t.tgisinternal AND t.tgenabled IN ('O','A') AND t.tgtype IN (23,31) AND
 t.tgfoid=CASE WHEN t.tgrelid='telemetry_inbox'::regclass THEN 'capacity_fence_inbox()'::regprocedure ELSE 'capacity_fence_derived()'::regprocedure END AND
 (t.tgrelid='telemetry_inbox'::regclass AND t.tgname='capacity_inbox_fence' AND t.tgtype=23 OR t.tgrelid='energy_daily'::regclass AND t.tgname='capacity_energy_fence' AND t.tgtype=31 OR t.tgrelid='energy_dirty_days'::regclass AND t.tgname='capacity_dirty_fence' AND t.tgtype=23 OR t.tgrelid='availability_hourly'::regclass AND t.tgname='capacity_availability_fence' AND t.tgtype=31)`).Scan(&n).Error; err != nil {
		return id, err
	}
	if n != 4 {
		return id, errors.New("retention_write_fence_missing")
	}
	// Unknown references fail closed, even if they currently contain no rows.
	var unknown bool
	if err = tx.Raw(`SELECT EXISTS(SELECT 1 FROM pg_constraint c WHERE c.contype='f' AND c.confrelid='telemetry_inbox'::regclass AND NOT
 (c.conrelid IN ('telemetry_compensations'::regclass,'telemetry_snapshots'::regclass,'telemetry_alarm_progress'::regclass)
 AND c.conkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=c.conrelid AND attname='inbox_id')]::smallint[]
 AND c.confkey=ARRAY[(SELECT attnum FROM pg_attribute WHERE attrelid=c.confrelid AND attname='id')]::smallint[] AND c.confdeltype='a'))`).Scan(&unknown).Error; err != nil {
		return id, err
	}
	if unknown {
		return id, errors.New("unknown_inbox_foreign_key")
	}
	return id, nil
}
func dayBounds(day string) (int64, int64, error) {
	t, e := time.ParseInLocation("2006-01-02", day, china)
	return t.UnixMilli(), t.AddDate(0, 0, 1).UnixMilli(), e
}

// Eligibility is intentionally conservative. Unknown/partial quality remains
// protected; a verified zero day needs actual samples, never fabricated zeros.
func eligibleDay(tx *gorm.DB, device int64, day string, p Policy, now time.Time) (int64, int64, error) {
	start, end, err := dayBounds(day)
	if err != nil {
		return 0, 0, err
	}
	if end > now.AddDate(0, 0, -p.SuccessDays).UnixMilli() {
		return 0, 0, errors.New("day_inside_retention")
	}
	var rows []struct {
		ID       int64
		TS       int64
		Eligible bool
	}
	err = tx.Raw(`SELECT id,ts_ms AS ts,(
 NOT retention_hold AND failure_code IS DISTINCT FROM 'owner_abandoned' AND
 ((business_state='success' AND td_confirmed_at IS NOT NULL AND ts_ms<? AND received_at<? AND processed_at<?)
 OR(business_state='quarantined' AND retention_terminal AND ts_ms<? AND received_at<? AND processed_at<?))) AS eligible
 FROM telemetry_inbox WHERE device_id=? AND ts_ms>=? AND ts_ms<? ORDER BY ts_ms,id LIMIT ?`,
		now.AddDate(0, 0, -p.SuccessDays).UnixMilli(), now.AddDate(0, 0, -p.SuccessDays), now.AddDate(0, 0, -p.SuccessDays),
		now.AddDate(0, 0, -p.QuarantinedDays).UnixMilli(), now.AddDate(0, 0, -p.QuarantinedDays), now.AddDate(0, 0, -p.QuarantinedDays), device, start-15000, end+15000, MaxDayRows+1).Scan(&rows).Error
	if err != nil {
		return 0, 0, err
	}
	if len(rows) > MaxDayRows {
		return 0, 0, errors.New("device_day_scan_budget")
	}
	var total, first int64
	for _, r := range rows {
		if !r.Eligible {
			return 0, 0, errors.New("unfinished_hold_or_recent_neighbor")
		}
		if r.TS >= start && r.TS < end {
			total++
			if first == 0 || r.TS < first {
				first = r.TS
			}
		}
	}
	if total == 0 {
		return 0, 0, errors.New("no_day_samples")
	}
	var dirty bool
	if err = tx.Raw(`SELECT EXISTS(SELECT 1 FROM energy_dirty_days WHERE device_id=? AND day BETWEEN ?::date-1 AND ?::date+1)`, device, day, day).Scan(&dirty).Error; err != nil {
		return 0, 0, err
	}
	if dirty {
		return 0, 0, errors.New("energy_recalculation_pending")
	}
	var energyReady bool
	if err = tx.Raw(`SELECT EXISTS(SELECT 1 FROM energy_daily WHERE device_id=? AND day=? AND source_quality='verified' AND covered_ms=86400000 AND gap_count=0 AND segments_count>0 AND kwh>=0 AND kwh<'Infinity'::float8)`, device, day).Scan(&energyReady).Error; err != nil {
		return 0, 0, err
	}
	if !energyReady {
		return 0, 0, errors.New("energy_quality_unverified")
	}
	var hours int64
	if err = tx.Raw(`SELECT count(*) FROM availability_hourly WHERE device_id=? AND hour_ms>=? AND hour_ms<? AND rule_version=? AND generation=computed_generation AND computed_at IS NOT NULL AND covered_ms=3600000 AND unknown_ms=0 AND running_ms+stopped_ms+fault_ms=3600000`, device, start, end, AvailabilityRule).Scan(&hours).Error; err != nil {
		return 0, 0, err
	}
	if hours != 24 {
		return 0, 0, errors.New("availability_quality_unverified")
	}
	return total, first, nil
}
func deviceLock(tx *gorm.DB, id int64) error {
	return tx.Exec(`SELECT pg_advisory_xact_lock(hashtextextended(?,0))`, fmt.Sprintf("telemetry-device:%d", id)).Error
}

func (m Manager) Report(ctx context.Context) (Result, error) {
	out := NewResult()
	err := bounded(m.DB.WithContext(ctx), func(tx *gorm.DB) error {
		if _, e := prerequisites(tx, false); e != nil {
			return e
		}
		var s struct{ Live, Dead, Bytes int64 }
		if e := tx.Raw(`SELECT COALESCE(n_live_tup,0) AS live,COALESCE(n_dead_tup,0) AS dead,pg_total_relation_size('telemetry_inbox') AS bytes FROM pg_stat_user_tables WHERE relid='telemetry_inbox'::regclass`).Scan(&s).Error; e != nil {
			return e
		}
		out.Counts["estimated_live_rows"] = s.Live
		out.Counts["estimated_dead_rows"] = s.Dead
		out.Reclaim["relation_bytes"] = s.Bytes
		return nil
	})
	return out, err
}
func (m Manager) Plan(ctx context.Context, p Policy) (Plan, error) {
	out := Plan{SchemaVersion: 1, Policy: p, CreatedAt: m.now()}
	out.ExpiresAt = out.CreatedAt.Add(10 * time.Minute)
	if err := p.Validate(); err != nil {
		return out, err
	}
	err := bounded(m.DB.WithContext(ctx), func(tx *gorm.DB) error {
		id, e := prerequisites(tx, false)
		if e != nil {
			return e
		}
		out.Identity = id
		// Resume the already sealed interval before selecting another day.
		var checkpoint struct {
			DeviceID, SourceRows int64
			Day                  string
			Policy               []byte
		}
		r := tx.Raw(`SELECT device_id,day::text AS day,source_rows,policy FROM capacity_day_seals WHERE state='sealed' ORDER BY sealed_at LIMIT 1`).Scan(&checkpoint)
		if r.Error != nil {
			return r.Error
		}
		out.Resume = r.RowsAffected > 0
		if out.Resume {
			out.DeviceID = checkpoint.DeviceID
			out.Day = checkpoint.Day
			out.SourceRows = checkpoint.SourceRows
			var sealed Policy
			if json.Unmarshal(checkpoint.Policy, &sealed) != nil || sealed != p {
				return errors.New("sealed_policy_mismatch")
			}
		}
		if !out.Resume {
			type candidate struct {
				DeviceID int64  `json:"device_id"`
				Day      string `json:"day"`
			}
			// A protected oldest day must not prevent other eligible days from
			// progressing. Selection remains bounded and does not write skip state.
			skipped := []candidate{}
			var firstBlocked error
			found := false
			for attempt := 0; attempt < 16; attempt++ {
				var seed candidate
				excluded, _ := json.Marshal(skipped)
				r = tx.Raw(`SELECT i.device_id,capacity_bjt_day(i.ts_ms)::text AS day FROM telemetry_inbox i
 WHERE business_state IN ('success','quarantined') AND processed_at<?
 AND NOT EXISTS(SELECT 1 FROM capacity_day_seals s WHERE s.device_id=i.device_id AND s.day=capacity_bjt_day(i.ts_ms))
 AND NOT EXISTS(SELECT 1 FROM jsonb_to_recordset(?::jsonb) AS x(device_id bigint,day date) WHERE x.device_id=i.device_id AND x.day=capacity_bjt_day(i.ts_ms))
 ORDER BY processed_at,id LIMIT 1`, m.now().AddDate(0, 0, -p.SuccessDays), string(excluded)).Scan(&seed)
				if r.Error != nil {
					return r.Error
				}
				if r.RowsAffected == 0 {
					if firstBlocked != nil {
						return firstBlocked
					}
					return errors.New("no_candidate_day")
				}
				out.DeviceID = seed.DeviceID
				out.Day = seed.Day
				if e = deviceLock(tx, out.DeviceID); e != nil {
					return e
				}
				out.SourceRows, _, e = eligibleDay(tx, out.DeviceID, out.Day, p, m.now())
				if e == nil {
					var rows []detail
					rows, e = removableRows(tx, out.DeviceID, out.Day, p, m.now(), nil)
					if e == nil {
						e = fragmentPreflight(rows)
					}
				}
				if e != nil {
					switch e.Error() {
					case "day_inside_retention", "device_day_scan_budget", "unfinished_hold_or_recent_neighbor", "no_day_samples", "energy_recalculation_pending", "energy_quality_unverified", "availability_quality_unverified", "deleted_identity_fragment_budget":
						if firstBlocked == nil {
							firstBlocked = e
						}
						skipped = append(skipped, seed)
						continue
					default:
						return e
					}
				}
				found = true
				break
			}
			if !found {
				return errors.New("candidate_day_budget_exhausted")
			}
		}
		out.CandidateRows = min(out.SourceRows, 500)
		return nil
	})
	if err == nil {
		out.ID = DigestPlan(out)
	}
	return out, err
}

type detail struct {
	ID, Seq, TS           int64
	RunID, State, Failure string
}
type seqRange struct {
	Run   string `gorm:"column:run_id"`
	Start int64  `gorm:"column:seq_start"`
	End   int64  `gorm:"column:seq_end"`
}

// Bound every prefix before sealing, so a fragmented day cannot be partially
// deleted before the fragment limit is discovered. Missing identities stay gaps.
func fragmentPreflight(rows []detail) error {
	seen := map[string]map[int64]bool{}
	counts := map[string]int{}
	total := 0
	for _, r := range rows {
		s := seen[r.RunID]
		if s == nil {
			s = map[int64]bool{}
			seen[r.RunID] = s
		}
		if s[r.Seq] {
			continue
		}
		delta := 1
		if r.Seq > -1<<63 && s[r.Seq-1] {
			delta--
		}
		if r.Seq < 1<<63-1 && s[r.Seq+1] {
			delta--
		}
		s[r.Seq] = true
		counts[r.RunID] += delta
		total += delta
		if counts[r.RunID] > 256 || total > 1024 {
			return errors.New("deleted_identity_fragment_budget")
		}
	}
	return nil
}

// Selection is repeated inside every delete transaction; new holds or strong
// references protect a row even if an earlier plan had considered it eligible.
func removableRows(tx *gorm.DB, device int64, day string, p Policy, now time.Time, ids []int64) ([]detail, error) {
	start, end, _ := dayBounds(day)
	q := tx
	query := `SELECT i.id,i.run_id,i.seq,i.ts_ms AS ts,i.business_state AS state,COALESCE(i.failure_code,'') AS failure FROM telemetry_inbox i
 WHERE i.device_id=? AND i.ts_ms>=? AND i.ts_ms<? AND NOT i.retention_hold AND i.failure_code IS DISTINCT FROM 'owner_abandoned'
 AND ((i.business_state='success' AND i.td_confirmed_at IS NOT NULL AND i.ts_ms<? AND i.received_at<? AND i.processed_at<?)
 OR(i.business_state='quarantined' AND i.retention_terminal AND i.ts_ms<? AND i.received_at<? AND i.processed_at<?))
 AND NOT EXISTS(SELECT 1 FROM telemetry_snapshots WHERE inbox_id=i.id)
 AND NOT EXISTS(SELECT 1 FROM telemetry_alarm_progress WHERE inbox_id=i.id)
 AND i.id IS DISTINCT FROM (SELECT id FROM telemetry_inbox WHERE device_id=? AND ts_ms<? ORDER BY ts_ms DESC,id DESC LIMIT 1)`
	args := []any{device, start + 15000, end - 15000, now.AddDate(0, 0, -p.SuccessDays).UnixMilli(), now.AddDate(0, 0, -p.SuccessDays), now.AddDate(0, 0, -p.SuccessDays), now.AddDate(0, 0, -p.QuarantinedDays).UnixMilli(), now.AddDate(0, 0, -p.QuarantinedDays), now.AddDate(0, 0, -p.QuarantinedDays), device, end}
	if ids != nil {
		query += ` AND i.id IN ?`
		args = append(args, ids)
	}
	query += ` ORDER BY i.id LIMIT 50001`
	var rows []detail
	err := q.Raw(query, args...).Scan(&rows).Error
	return rows, err
}

// Small metadata only: failure text and payload never enter retention audits.
// Unknown failure codes are counted in one bucket to bound metadata growth.
type auditSummary struct {
	Rows     int64            `json:"rows"`
	MinID    int64            `json:"min_id"`
	MaxID    int64            `json:"max_id"`
	MinTS    int64            `json:"min_ts"`
	MaxTS    int64            `json:"max_ts"`
	States   map[string]int64 `json:"states"`
	Failures map[string]int64 `json:"failures"`
}

func summarize(s auditSummary, rows []detail) auditSummary {
	if s.States == nil {
		s.States = map[string]int64{}
	}
	if s.Failures == nil {
		s.Failures = map[string]int64{}
	}
	for _, r := range rows {
		if s.Rows == 0 || r.ID < s.MinID {
			s.MinID = r.ID
		}
		if s.Rows == 0 || r.ID > s.MaxID {
			s.MaxID = r.ID
		}
		if s.Rows == 0 || r.TS < s.MinTS {
			s.MinTS = r.TS
		}
		if s.Rows == 0 || r.TS > s.MaxTS {
			s.MaxTS = r.TS
		}
		s.Rows++
		s.States[r.State]++
		code := r.Failure
		switch code {
		case "", "td_unavailable", "invalid_payload", "missing_sequence", "owner_abandoned":
		default:
			code = "other"
		}
		s.Failures[code]++
	}
	return s
}

// exactRanges never merges a gap. Existing and newly deleted identities are
// compacted together; over-fragmented intervals block the entire transaction.
func exactRanges(existing []seqRange, rows []detail) ([]seqRange, error) {
	all := append([]seqRange{}, existing...)
	for _, r := range rows {
		all = append(all, seqRange{r.RunID, r.Seq, r.Seq})
	}
	sort.Slice(all, func(i, j int) bool {
		if all[i].Run != all[j].Run {
			return all[i].Run < all[j].Run
		}
		return all[i].Start < all[j].Start
	})
	out := []seqRange{}
	perRun := map[string]int{}
	for _, r := range all {
		n := len(out)
		if n > 0 && out[n-1].Run == r.Run && (r.Start <= out[n-1].End || out[n-1].End < 1<<63-1 && r.Start == out[n-1].End+1) {
			out[n-1].End = max(out[n-1].End, r.End)
			continue
		}
		out = append(out, r)
		perRun[r.Run]++
		if perRun[r.Run] > 256 || len(out) > 1024 {
			return nil, errors.New("deleted_identity_fragment_budget")
		}
	}
	return out, nil
}

func (m Manager) Apply(ctx context.Context, p Plan) (Result, error) {
	out := NewResult()
	out.Status = "applied"
	out.PlanID = p.ID
	if err := ValidatePlan(p, m.now()); err != nil {
		return out, err
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	for {
		done := false
		var deleted, scanned, protected int64
		var auditID string
		err := bounded(m.DB.WithContext(ctx), func(tx *gorm.DB) error {
			id, e := prerequisites(tx, true)
			if e != nil {
				return e
			}
			if id != p.Identity {
				return errors.New("plan_identity_changed")
			}
			if e = deviceLock(tx, p.DeviceID); e != nil {
				return e
			}
			var seal struct {
				State                  string
				CursorID, BatchNo      int64
				Digest                 string
				Policy, DeletedSummary []byte
			}
			r := tx.Raw(`SELECT state,cursor_id,batch_no,digest,policy,deleted_summary FROM capacity_day_seals WHERE device_id=? AND day=? FOR UPDATE`, p.DeviceID, p.Day).Scan(&seal)
			if r.Error != nil {
				return r.Error
			}
			if r.RowsAffected == 0 {
				n, first, e := eligibleDay(tx, p.DeviceID, p.Day, p.Policy, m.now())
				if e != nil {
					return e
				}
				if n != p.SourceRows {
					return errors.New("plan_source_changed")
				}
				candidates, e := removableRows(tx, p.DeviceID, p.Day, p.Policy, m.now(), nil)
				if e != nil {
					return e
				}
				if e = fragmentPreflight(candidates); e != nil {
					return e
				}
				sourceJSON, _ := json.Marshal(summarize(auditSummary{}, candidates))
				policyJSON, _ := json.Marshal(p.Policy)
				// All statistics are captured before the first deletion, under the same
				// device lock used by intake, compensation and every derived writer.
				r = tx.Exec(`INSERT INTO capacity_day_seals(device_id,day,state,energy_rule,availability_rule,energy_snapshot,availability_snapshot,source_first_ms,source_rows,policy,source_summary)
 SELECT ?,?,'sealed',?,?,to_jsonb(e),(SELECT jsonb_agg(to_jsonb(h) ORDER BY hour_ms) FROM availability_hourly h WHERE device_id=? AND hour_ms>=? AND hour_ms<? AND rule_version=?),?,?,?::jsonb,?::jsonb
 FROM energy_daily e WHERE e.device_id=? AND e.day=?`, p.DeviceID, p.Day, EnergyRule, AvailabilityRule, p.DeviceID, mustStart(p.Day), mustStart(p.Day)+86400000, AvailabilityRule, first, n, string(policyJSON), string(sourceJSON), p.DeviceID, p.Day)
				if r.Error != nil {
					return r.Error
				}
				if r.RowsAffected != 1 {
					return errors.New("plan_source_changed")
				}
			} else {
				var policy Policy
				if json.Unmarshal(seal.Policy, &policy) != nil || policy != p.Policy {
					return errors.New("sealed_policy_mismatch")
				}
				if seal.State == "complete" {
					done = true
					return nil
				}
			}
			// New holds/ref changes always protect the individual row even after seal.
			// The first/last 15s and the predecessor of the next day are retained.
			start := mustStart(p.Day)
			end := start + 86400000
			var page []detail
			if e = tx.Raw(`SELECT id,run_id,seq,ts_ms AS ts,business_state AS state,COALESCE(failure_code,'') AS failure FROM telemetry_inbox
 WHERE device_id=? AND id>? AND ts_ms>=? AND ts_ms<? ORDER BY id LIMIT 500 FOR UPDATE`, p.DeviceID, seal.CursorID, start, end).Scan(&page).Error; e != nil {
				return e
			}
			if len(page) == 0 {
				done = true
				return tx.Exec(`UPDATE capacity_day_seals SET state='complete' WHERE device_id=? AND day=?`, p.DeviceID, p.Day).Error
			}
			ids := make([]int64, 0, len(page))
			for _, d := range page {
				ids = append(ids, d.ID)
			}
			removable, e := removableRows(tx, p.DeviceID, p.Day, p.Policy, m.now(), ids)
			if e != nil {
				return e
			}
			var ranges []seqRange
			if e = tx.Raw(`SELECT run_id,seq_start,seq_end FROM capacity_deleted_ranges WHERE device_id=? AND day=? ORDER BY run_id,seq_start LIMIT 1025`, p.DeviceID, p.Day).Scan(&ranges).Error; e != nil {
				return e
			}
			ranges, e = exactRanges(ranges, removable)
			if e != nil {
				return e
			}
			if len(removable) > 0 {
				ids = ids[:0]
				for _, d := range removable {
					ids = append(ids, d.ID)
				}
				// Sparse audit is projected without payload and detached atomically.
				if e = tx.Exec(`INSERT INTO capacity_compensation_history(request_id,inbox_id,device_id,run_id,seq,ts_ms,actor,reason,outcome,prior_summary,created_at)
 SELECT c.request_id,c.inbox_id,i.device_id,i.run_id,i.seq,i.ts_ms,c.actor,c.reason,c.outcome,
 jsonb_build_object('business_state',c.prior_state->'business_state','failure_code',c.prior_state->'failure_code','processed_at',c.prior_state->'processed_at'),c.created_at
 FROM telemetry_compensations c JOIN telemetry_inbox i ON i.id=c.inbox_id WHERE i.id IN ?`, ids).Error; e != nil {
					return e
				}
				if e = tx.Exec(`DELETE FROM telemetry_compensations WHERE inbox_id IN ?`, ids).Error; e != nil {
					return e
				}
				if e = tx.Exec(`DELETE FROM capacity_deleted_ranges WHERE device_id=? AND day=?`, p.DeviceID, p.Day).Error; e != nil {
					return e
				}
				for _, r := range ranges {
					if e = tx.Exec(`INSERT INTO capacity_deleted_ranges(device_id,day,run_id,seq_start,seq_end) VALUES(?,?,?,?,?)`, p.DeviceID, p.Day, r.Run, r.Start, r.End).Error; e != nil {
						return e
					}
				}
				// Keep only a hash chain of identity/state metadata, never the payload.
				b, _ := json.Marshal(removable)
				sum := sha256.Sum256(append([]byte(seal.Digest), b...))
				seal.Digest = hex.EncodeToString(sum[:])
				r = tx.Exec(`DELETE FROM telemetry_inbox WHERE id IN ?`, ids)
				if r.Error != nil {
					return r.Error
				}
				if r.RowsAffected != int64(len(ids)) {
					return errors.New("delete_count_mismatch")
				}
				deleted = r.RowsAffected
			}
			seal.BatchNo++
			auditID = fmt.Sprintf("%d/%s/%d", p.DeviceID, p.Day, seal.BatchNo)
			var summary auditSummary
			if len(seal.DeletedSummary) > 0 && json.Unmarshal(seal.DeletedSummary, &summary) != nil {
				return errors.New("audit_summary_invalid")
			}
			summaryJSON, _ := json.Marshal(summarize(summary, removable))
			scanned = int64(len(page))
			protected = int64(len(page) - len(removable))
			if e = tx.Exec(`DELETE FROM capacity_rejections WHERE (device_id,recorded_day,reason) IN (SELECT device_id,recorded_day,reason FROM capacity_rejections WHERE recorded_day<(clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date-90 ORDER BY recorded_day LIMIT 500)`).Error; e != nil {
				return e
			}
			return tx.Exec(`UPDATE capacity_day_seals SET cursor_id=?,batch_no=?,deleted_rows=deleted_rows+?,digest=?,deleted_summary=?::jsonb WHERE device_id=? AND day=?`, page[len(page)-1].ID, seal.BatchNo, deleted, seal.Digest, string(summaryJSON), p.DeviceID, p.Day).Error
		})
		if err != nil {
			return out, err
		}
		out.Counts["deleted_rows"] += deleted
		out.Counts["scanned_rows"] += scanned
		out.Counts["protected_rows"] += protected
		if auditID != "" {
			out.AuditID = auditID
		}
		if done {
			return out, nil
		}
		select {
		case <-ctx.Done():
			out.Status = "budget_exhausted"
			return out, nil
		case <-time.After(200 * time.Millisecond):
		}
	}
}
func mustStart(day string) int64 { s, _, _ := dayBounds(day); return s }

// SafeError exposes fixed reason codes, never server text, DSNs or payloads.
func SafeError(err error) string {
	if err != nil && err.Error() == "retention_index_name_conflict" {
		return "retention_index_name_conflict"
	}
	if err == nil {
		return ""
	}
	s := err.Error()
	for _, code := range []string{"sealed_policy_mismatch", "audit_summary_invalid", "retention_isolation_unsupported", "candidate_day_budget_exhausted"} {
		if s == code {
			return code
		}
	}
	if strings.Contains(s, "timeout") || errors.Is(err, context.DeadlineExceeded) {
		return "query_or_lock_budget_exhausted"
	}
	for _, code := range []string{"invalid_retention_policy", "invalid_or_expired_plan", "invalid_plan_day", "database_identity_unavailable", "retention_migration_not_prepared", "database_identity_mismatch", "business_maintenance_closed", "retention_paused_health_or_space", "retention_indexes_not_prepared", "retention_write_fence_missing", "unknown_inbox_foreign_key", "day_inside_retention", "device_day_scan_budget", "unfinished_hold_or_recent_neighbor", "no_day_samples", "energy_recalculation_pending", "energy_quality_unverified", "availability_quality_unverified", "no_candidate_day", "deleted_identity_fragment_budget", "plan_identity_changed", "plan_source_changed", "delete_count_mismatch"} {
		if s == code {
			return code
		}
	}
	return "database_operation_failed"
}
