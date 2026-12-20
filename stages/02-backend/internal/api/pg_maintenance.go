package api

import (
	"database/sql/driver"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/gin-gonic/gin"
	"gorm.io/gorm"

	"powersystem/backend/internal/model"
)

const (
	pgMaintenanceSnapshotMaxAge     = 3 * time.Minute
	pgMaintenanceDefaultSnapshotDir = "/run/powersystem-capacity"
	pgMaintenanceDefaultSnapshot    = "pg-maintenance.json"
	pgFreezeMinLead                 = 2 * time.Minute
	pgFreezeMaxHorizon              = 30 * 24 * time.Hour
)

var errPgFreezeActive = errors.New("pg_freeze_schedule_active")

var pgFreezeScheduleMu sync.Mutex

type pgMaintenanceThresholds struct {
	MultixactWarnBytes     int64  `json:"multixact_warn_bytes"`
	MultixactCriticalBytes int64  `json:"multixact_critical_bytes"`
	LagWarn                int64  `json:"lag_warn"`
	LagCritical            int64  `json:"lag_critical"`
	DiskWarnPercent        int    `json:"disk_warn_percent"`
	DiskCriticalPercent    int    `json:"disk_critical_percent"`
	UpdatedAt              string `json:"updated_at,omitempty"`
	UpdatedByName          string `json:"updated_by_name,omitempty"`
	UpdatedByRole          string `json:"updated_by_role,omitempty"`
}

func defaultPgMaintenanceThresholds() pgMaintenanceThresholds {
	return pgMaintenanceThresholds{
		MultixactWarnBytes:     1 << 30,
		MultixactCriticalBytes: 3 << 30,
		LagWarn:                50_000_000,
		LagCritical:            150_000_000,
		DiskWarnPercent:        80,
		DiskCriticalPercent:    90,
	}
}

type pgMaintenanceSnapshotFile struct {
	SchemaVersion            int      `json:"schema_version"`
	ObservedAt               string   `json:"observed_at"`
	PgMultixactBytes         *int64   `json:"pg_multixact_bytes"`
	OldestMultiXid           *int64   `json:"oldest_multi_xid"`
	NextMultixactID          *int64   `json:"next_multixact_id"`
	Lag                      *int64   `json:"lag"`
	OldestDatabase           *string  `json:"oldest_database"`
	OldestDatminmxid         *int64   `json:"oldest_datminmxid"`
	TelemetryInboxRelminmxid *int64   `json:"telemetry_inbox_relminmxid"`
	Errors                   []string `json:"errors"`
}

type pgMaintenanceMonitoring struct {
	Known                    bool     `json:"known"`
	ObservedAt               *string  `json:"observed_at"`
	PgMultixactBytes         *int64   `json:"pg_multixact_bytes"`
	OldestMultiXid           *int64   `json:"oldest_multi_xid"`
	NextMultixactID          *int64   `json:"next_multixact_id"`
	Lag                      *int64   `json:"lag"`
	OldestDatabase           *string  `json:"oldest_database"`
	OldestDatminmxid         *int64   `json:"oldest_datminmxid"`
	TelemetryInboxRelminmxid *int64   `json:"telemetry_inbox_relminmxid"`
	Errors                   []string `json:"errors"`
	Status                   string   `json:"status"`
}

type pgJSON struct {
	Raw json.RawMessage
}

func (j *pgJSON) Scan(value any) error {
	if value == nil {
		j.Raw = nil
		return nil
	}
	var raw []byte
	switch v := value.(type) {
	case []byte:
		raw = v
	case string:
		raw = []byte(v)
	default:
		return fmt.Errorf("unsupported json value %T", value)
	}
	if len(raw) == 0 {
		j.Raw = nil
		return nil
	}
	if !json.Valid(raw) {
		return errors.New("invalid json column")
	}
	j.Raw = append(j.Raw[:0], raw...)
	return nil
}

func (j pgJSON) MarshalJSON() ([]byte, error) {
	if len(j.Raw) == 0 {
		return []byte("null"), nil
	}
	return j.Raw, nil
}

func (j pgJSON) Value() (driver.Value, error) {
	if len(j.Raw) == 0 {
		return nil, nil
	}
	return string(j.Raw), nil
}

type pgFreezeJob struct {
	ID              int64      `json:"id" gorm:"column:id"`
	ScheduledAt     time.Time  `json:"scheduled_at" gorm:"column:scheduled_at"`
	Status          string     `json:"status" gorm:"column:status"`
	CreatedByID     int64      `json:"created_by_id" gorm:"column:created_by_id"`
	CreatedByName   string     `json:"created_by_name" gorm:"column:created_by_name"`
	CreatedByRole   string     `json:"created_by_role" gorm:"column:created_by_role"`
	Reason          string     `json:"reason" gorm:"column:reason"`
	CreatedAt       time.Time  `json:"created_at" gorm:"column:created_at"`
	StartedAt       *time.Time `json:"started_at" gorm:"column:started_at"`
	FinishedAt      *time.Time `json:"finished_at" gorm:"column:finished_at"`
	CancelledByName string     `json:"cancelled_by_name" gorm:"column:cancelled_by_name"`
	CancelledByRole string     `json:"cancelled_by_role" gorm:"column:cancelled_by_role"`
	Result          pgJSON     `json:"result" gorm:"column:result"`
	Error           string     `json:"error" gorm:"column:error"`
}

const pgFreezeJobColumns = `id, scheduled_at, status, created_by_id, created_by_name, created_by_role,
 reason, created_at, started_at, finished_at, cancelled_by_name, cancelled_by_role,
 result, COALESCE(error,'') AS error`

func pgMaintenanceSnapshotPath() string {
	if path := strings.TrimSpace(os.Getenv("PG_MAINTENANCE_PATH")); path != "" {
		return path
	}
	return pgMaintenanceDefaultSnapshotDir + "/" + pgMaintenanceDefaultSnapshot
}

func pgMaintenanceUnknown(reason string) pgMaintenanceMonitoring {
	return pgMaintenanceMonitoring{Errors: []string{reason}, Status: "unknown"}
}

func readPgMaintenanceSnapshot(now time.Time, path string) pgMaintenanceMonitoring {
	f, err := os.Open(path)
	if err != nil {
		return pgMaintenanceUnknown("snapshot_missing")
	}
	defer f.Close()
	var snapshot pgMaintenanceSnapshotFile
	if err := json.NewDecoder(io.LimitReader(f, 1<<20)).Decode(&snapshot); err != nil {
		return pgMaintenanceUnknown("snapshot_invalid")
	}
	at, err := time.Parse(time.RFC3339, snapshot.ObservedAt)
	if err != nil || at.After(now.Add(30*time.Second)) || now.Sub(at) > pgMaintenanceSnapshotMaxAge {
		return pgMaintenanceUnknown("snapshot_stale")
	}
	if snapshot.SchemaVersion != 1 || len(snapshot.Errors) > 0 || snapshot.PgMultixactBytes == nil ||
		snapshot.OldestMultiXid == nil || snapshot.NextMultixactID == nil ||
		snapshot.OldestDatabase == nil || snapshot.OldestDatminmxid == nil {
		reason := "snapshot_incomplete"
		if len(snapshot.Errors) > 0 {
			reason = "snapshot_error"
		}
		return pgMaintenanceUnknown(reason)
	}
	if *snapshot.PgMultixactBytes < 0 || *snapshot.OldestMultiXid <= 0 || *snapshot.NextMultixactID <= 0 ||
		*snapshot.NextMultixactID < *snapshot.OldestMultiXid || *snapshot.OldestDatminmxid < 0 ||
		strings.TrimSpace(*snapshot.OldestDatabase) == "" {
		return pgMaintenanceUnknown("snapshot_inconsistent")
	}
	lag := *snapshot.NextMultixactID - *snapshot.OldestMultiXid
	if snapshot.Lag != nil && *snapshot.Lag != lag {
		return pgMaintenanceUnknown("snapshot_inconsistent")
	}
	observed := at.UTC().Format(time.RFC3339)
	size := *snapshot.PgMultixactBytes
	oldest := *snapshot.OldestMultiXid
	next := *snapshot.NextMultixactID
	oldestDB := strings.TrimSpace(*snapshot.OldestDatabase)
	oldestDatmin := *snapshot.OldestDatminmxid
	var inboxRelminmxid *int64
	if snapshot.TelemetryInboxRelminmxid != nil && *snapshot.TelemetryInboxRelminmxid >= 0 {
		v := *snapshot.TelemetryInboxRelminmxid
		inboxRelminmxid = &v
	}
	return pgMaintenanceMonitoring{
		Known:                    true,
		ObservedAt:               &observed,
		PgMultixactBytes:         &size,
		OldestMultiXid:           &oldest,
		NextMultixactID:          &next,
		Lag:                      &lag,
		OldestDatabase:           &oldestDB,
		OldestDatminmxid:         &oldestDatmin,
		TelemetryInboxRelminmxid: inboxRelminmxid,
		Errors:                   []string{},
		Status:                   "ok",
	}
}

func pgMaintenanceStatus(monitor pgMaintenanceMonitoring, thresholds pgMaintenanceThresholds) string {
	if !monitor.Known || monitor.PgMultixactBytes == nil || monitor.Lag == nil {
		return "unknown"
	}
	if *monitor.PgMultixactBytes >= thresholds.MultixactCriticalBytes || *monitor.Lag >= thresholds.LagCritical {
		return "critical"
	}
	if *monitor.PgMultixactBytes >= thresholds.MultixactWarnBytes || *monitor.Lag >= thresholds.LagWarn {
		return "warn"
	}
	return "ok"
}

func (s *Server) pgMaintenanceThresholds(db *gorm.DB) pgMaintenanceThresholds {
	def := defaultPgMaintenanceThresholds()
	if db == nil {
		return def
	}
	var rows []struct {
		MultixactWarnBytes     int64     `gorm:"column:multixact_warn_bytes"`
		MultixactCriticalBytes int64     `gorm:"column:multixact_critical_bytes"`
		LagWarn                int64     `gorm:"column:lag_warn"`
		LagCritical            int64     `gorm:"column:lag_critical"`
		DiskWarnPercent        int       `gorm:"column:disk_warn_percent"`
		DiskCriticalPercent    int       `gorm:"column:disk_critical_percent"`
		UpdatedAt              time.Time `gorm:"column:updated_at"`
		UpdatedByName          string    `gorm:"column:updated_by_name"`
		UpdatedByRole          string    `gorm:"column:updated_by_role"`
	}
	query := `SELECT multixact_warn_bytes, multixact_critical_bytes, lag_warn, lag_critical,
 disk_warn_percent, disk_critical_percent, updated_at, updated_by_name, updated_by_role
 FROM pg_maintenance_settings WHERE id=1`
	if err := db.Raw(query).Scan(&rows).Error; err != nil || len(rows) == 0 {
		return def
	}
	row := rows[0]
	if row.MultixactWarnBytes <= 0 || row.MultixactCriticalBytes <= row.MultixactWarnBytes ||
		row.LagWarn <= 0 || row.LagCritical <= row.LagWarn ||
		row.DiskWarnPercent < 50 || row.DiskWarnPercent > 99 ||
		row.DiskCriticalPercent <= row.DiskWarnPercent || row.DiskCriticalPercent > 100 {
		return def
	}
	return pgMaintenanceThresholds{
		MultixactWarnBytes:     row.MultixactWarnBytes,
		MultixactCriticalBytes: row.MultixactCriticalBytes,
		LagWarn:                row.LagWarn,
		LagCritical:            row.LagCritical,
		DiskWarnPercent:        row.DiskWarnPercent,
		DiskCriticalPercent:    row.DiskCriticalPercent,
		UpdatedAt:              row.UpdatedAt.UTC().Format(time.RFC3339),
		UpdatedByName:          row.UpdatedByName,
		UpdatedByRole:          row.UpdatedByRole,
	}
}

func (s *Server) pgMaintenanceThresholdsForRequest(c *gin.Context) pgMaintenanceThresholds {
	if s.db == nil {
		return defaultPgMaintenanceThresholds()
	}
	return s.pgMaintenanceThresholds(s.db.WithContext(c.Request.Context()))
}

func (s *Server) findActivePgFreeze(c *gin.Context) (any, error) {
	var rows []pgFreezeJob
	err := s.db.WithContext(c.Request.Context()).Raw(`SELECT ` + pgFreezeJobColumns + `
 FROM pg_freeze_schedule WHERE status IN ('scheduled','running')
 ORDER BY scheduled_at ASC, id ASC LIMIT 1`).Scan(&rows).Error
	if err != nil {
		return nil, err
	}
	if len(rows) == 0 {
		return nil, nil
	}
	return rows[0], nil
}

func (s *Server) recentPgFreezeJobs(c *gin.Context) ([]pgFreezeJob, error) {
	rows := []pgFreezeJob{}
	err := s.db.WithContext(c.Request.Context()).Raw(`SELECT ` + pgFreezeJobColumns + `
 FROM pg_freeze_schedule ORDER BY created_at DESC, id DESC LIMIT 10`).Scan(&rows).Error
	return rows, err
}

func (s *Server) loadPgFreezeJob(c *gin.Context, id int64) (pgFreezeJob, bool, error) {
	var rows []pgFreezeJob
	err := s.db.WithContext(c.Request.Context()).Raw(`SELECT `+pgFreezeJobColumns+`
 FROM pg_freeze_schedule WHERE id=?`, id).Scan(&rows).Error
	if err != nil {
		return pgFreezeJob{}, false, err
	}
	if len(rows) == 0 {
		return pgFreezeJob{}, false, nil
	}
	return rows[0], true, nil
}

func (s *Server) demoConsolePgMaintenance(c *gin.Context) {
	now := time.Now().UTC()
	monitoring := readPgMaintenanceSnapshot(now, pgMaintenanceSnapshotPath())
	thresholds := s.pgMaintenanceThresholdsForRequest(c)
	monitoring.Status = pgMaintenanceStatus(monitoring, thresholds)
	if s.db == nil {
		fail(c, 500, 50000, "读取冻结预约记录失败")
		return
	}
	active, err := s.findActivePgFreeze(c)
	if err != nil {
		fail(c, 500, 50000, "读取冻结预约记录失败")
		return
	}
	recent, err := s.recentPgFreezeJobs(c)
	if err != nil {
		fail(c, 500, 50000, "读取冻结预约记录失败")
		return
	}
	ok(c, gin.H{
		"server_time": now.Format(time.RFC3339),
		"monitoring":  monitoring,
		"thresholds":  thresholds,
		"schedule":    active,
		"recent":      recent,
	})
}

type maintenanceActor struct {
	ID   int64
	Name string
	Role string
}

func (s *Server) pgMaintenanceActor(c *gin.Context) (maintenanceActor, error) {
	var user model.User
	err := s.db.WithContext(c.Request.Context()).Select("id", "username", "real_name", "role", "disabled_at").
		First(&user, c.GetInt64("user_id")).Error
	if err != nil || user.DisabledAt != nil || (user.Role != "admin" && user.Role != "operator") {
		return maintenanceActor{}, errors.New("user_unavailable")
	}
	name := strings.TrimSpace(user.RealName)
	if name == "" {
		name = user.Username
	}
	return maintenanceActor{ID: user.ID, Name: name, Role: user.Role}, nil
}

func (s *Server) demoConsolePgMaintenanceSchedule(c *gin.Context) {
	var request struct {
		ScheduledAt string `json:"scheduled_at"`
		Reason      string `json:"reason"`
	}
	if err := c.ShouldBindJSON(&request); err != nil {
		fail(c, 400, 40001, "请求格式无效")
		return
	}
	scheduledAt, err := time.Parse(time.RFC3339Nano, strings.TrimSpace(request.ScheduledAt))
	if err != nil {
		fail(c, 400, 40001, "预约时间格式无效")
		return
	}
	now := time.Now().UTC()
	scheduledAt = scheduledAt.UTC()
	if scheduledAt.Before(now.Add(pgFreezeMinLead)) {
		fail(c, 400, 40001, "预约时间至少要在两分钟之后")
		return
	}
	if scheduledAt.After(now.Add(pgFreezeMaxHorizon)) {
		fail(c, 400, 40001, "预约时间不能超过 30 天")
		return
	}
	reason := strings.TrimSpace(request.Reason)
	if utf8.RuneCountInString(reason) > 200 {
		fail(c, 400, 40001, "备注不能超过 200 字")
		return
	}
	actor, err := s.pgMaintenanceActor(c)
	if err != nil {
		fail(c, 401, 40101, "用户不可用")
		return
	}
	if s.db == nil {
		fail(c, 500, 50000, "保存冻结预约失败")
		return
	}
	pgFreezeScheduleMu.Lock()
	defer pgFreezeScheduleMu.Unlock()
	var inserted struct {
		ID int64 `gorm:"column:id"`
	}
	err = s.db.WithContext(c.Request.Context()).Transaction(func(tx *gorm.DB) error {
		var active int64
		if err := tx.Raw("SELECT count(*) FROM pg_freeze_schedule WHERE status IN ('scheduled','running')").Scan(&active).Error; err != nil {
			return err
		}
		if active > 0 {
			return errPgFreezeActive
		}
		return tx.Raw(`INSERT INTO pg_freeze_schedule
 (scheduled_at,status,created_by_id,created_by_name,created_by_role,reason,created_at)
 VALUES (?,?,?,?,?,?,?) RETURNING id`,
			scheduledAt, "scheduled", actor.ID, actor.Name, actor.Role, reason, now).Scan(&inserted).Error
	})
	if errors.Is(err, errPgFreezeActive) {
		fail(c, 409, 40901, "已有待执行或执行中的冻结任务，请先取消或等待完成")
		return
	}
	if err != nil || inserted.ID == 0 {
		fail(c, 500, 50000, "保存冻结预约失败")
		return
	}
	job, found, err := s.loadPgFreezeJob(c, inserted.ID)
	if err != nil || !found {
		fail(c, 500, 50000, "读取冻结预约失败")
		return
	}
	ok(c, gin.H{"schedule": job})
}

func (s *Server) demoConsolePgMaintenanceCancel(c *gin.Context) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil || id < 1 {
		fail(c, 400, 40001, "预约编号无效")
		return
	}
	actor, err := s.pgMaintenanceActor(c)
	if err != nil {
		fail(c, 401, 40101, "用户不可用")
		return
	}
	if s.db == nil {
		fail(c, 500, 50000, "取消冻结预约失败")
		return
	}
	now := time.Now().UTC()
	query := `UPDATE pg_freeze_schedule SET status='cancelled', finished_at=?, error=?, cancelled_by_name=?, cancelled_by_role=? WHERE id=? AND status='scheduled'`
	update := s.db.WithContext(c.Request.Context()).Exec(query, now, "cancelled_by_user", actor.Name, actor.Role, id)
	if update.Error != nil {
		fail(c, 500, 50000, "取消冻结预约失败")
		return
	}
	if update.RowsAffected == 0 {
		job, found, loadErr := s.loadPgFreezeJob(c, id)
		if loadErr != nil {
			fail(c, 500, 50000, "读取冻结预约失败")
			return
		}
		if !found {
			fail(c, 404, 40401, "预约不存在")
			return
		}
		if job.Status == "running" {
			fail(c, 409, 40901, "冻结任务正在执行，不能取消")
			return
		}
		fail(c, 409, 40901, "预约已结束，无需取消")
		return
	}
	job, found, err := s.loadPgFreezeJob(c, id)
	if err != nil || !found {
		fail(c, 500, 50000, "读取冻结预约失败")
		return
	}
	ok(c, gin.H{"schedule": job})
}

func validatePgMaintenanceThresholds(input pgMaintenanceThresholds) error {
	const (
		minMultixact = 16 << 20
		maxMultixact = 128 << 30
		minLag       = int64(1_000_000)
		maxLag       = int64(8_000_000_000)
	)
	if input.MultixactWarnBytes < minMultixact || input.MultixactWarnBytes > maxMultixact {
		return errors.New("多事务锁警告阈值超出允许范围")
	}
	if input.MultixactCriticalBytes <= input.MultixactWarnBytes || input.MultixactCriticalBytes > maxMultixact {
		return errors.New("多事务锁告警阈值必须大于警告阈值且在允许范围内")
	}
	if input.LagWarn < minLag || input.LagWarn > maxLag {
		return errors.New("边界落后警告阈值超出允许范围")
	}
	if input.LagCritical <= input.LagWarn || input.LagCritical > maxLag {
		return errors.New("边界落后告警阈值必须大于警告阈值且在允许范围内")
	}
	if input.DiskWarnPercent < 50 || input.DiskWarnPercent > 99 {
		return errors.New("磁盘使用率警告阈值必须在 50 到 99 之间")
	}
	if input.DiskCriticalPercent <= input.DiskWarnPercent || input.DiskCriticalPercent > 100 {
		return errors.New("磁盘使用率告警阈值必须大于警告阈值且不超过 100")
	}
	return nil
}

func (s *Server) demoConsolePgMaintenanceThresholds(c *gin.Context) {
	var input pgMaintenanceThresholds
	if err := c.ShouldBindJSON(&input); err != nil {
		fail(c, 400, 40001, "请求格式无效")
		return
	}
	if err := validatePgMaintenanceThresholds(input); err != nil {
		fail(c, 400, 40001, err.Error())
		return
	}
	actor, err := s.pgMaintenanceActor(c)
	if err != nil {
		fail(c, 401, 40101, "用户不可用")
		return
	}
	if s.db == nil {
		fail(c, 500, 50000, "保存阈值失败")
		return
	}
	now := time.Now().UTC()
	db := s.db.WithContext(c.Request.Context())
	update := db.Exec(`UPDATE pg_maintenance_settings SET multixact_warn_bytes=?, multixact_critical_bytes=?,
 lag_warn=?, lag_critical=?, disk_warn_percent=?, disk_critical_percent=?,
 updated_at=?, updated_by_name=?, updated_by_role=? WHERE id=1`,
		input.MultixactWarnBytes, input.MultixactCriticalBytes, input.LagWarn, input.LagCritical,
		input.DiskWarnPercent, input.DiskCriticalPercent, now, actor.Name, actor.Role)
	if update.Error != nil {
		fail(c, 500, 50000, "保存阈值失败")
		return
	}
	if update.RowsAffected == 0 {
		insert := db.Exec(`INSERT INTO pg_maintenance_settings
 (id,multixact_warn_bytes,multixact_critical_bytes,lag_warn,lag_critical,disk_warn_percent,disk_critical_percent,
  updated_at,updated_by_name,updated_by_role) VALUES (1,?,?,?,?,?,?,?,?,?)`,
			input.MultixactWarnBytes, input.MultixactCriticalBytes, input.LagWarn, input.LagCritical,
			input.DiskWarnPercent, input.DiskCriticalPercent, now, actor.Name, actor.Role)
		if insert.Error != nil {
			fail(c, 500, 50000, "保存阈值失败")
			return
		}
	}
	thresholds := s.pgMaintenanceThresholdsForRequest(c)
	ok(c, gin.H{"thresholds": thresholds})
}
