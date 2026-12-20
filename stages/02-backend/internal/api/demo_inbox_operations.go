package api

import (
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
)

// 读取生产业务数据盘，数据库、容器及备份均在此盘，不能用系统根分区代替。
// 指标缺失或过期时返回未知，页面不能沿用上次的正常结论。
// queueSnapshot 是主机按需写入的只读队列深度（SQLite 侧队列与 MQTT 待投递）。
// 三个来源各自可能失败：失败时该字段为 null 并把原因写进 errors，页面不能把
// 缺失读成 0。
type queueSnapshot struct {
	SchemaVersion int    `json:"schema_version"`
	ObservedAt    string `json:"observed_at"`
	Gateway       struct {
		Pending *int64 `json:"pending"`
	} `json:"gateway"`
	Simulator struct {
		OutboxPending *int64 `json:"outbox_pending"`
	} `json:"simulator"`
	MQTT struct {
		Enqueued    *int64 `json:"enqueued"`
		Inflight    *int64 `json:"inflight"`
		AwaitingRel *int64 `json:"awaiting_rel"`
		Clients     []struct {
			ClientID string `json:"client_id"`
		} `json:"clients"`
	} `json:"mqtt"`
	Errors []string `json:"errors"`
}

const queueSnapshotMaxAge = 180 * time.Second

// GET 只读。POST 可以在独立挂载中登记一个空文件，主机据此运行固定的采集器。
// 主机记录最近一次尝试，失败也冷却。O_EXCL 合并同时到达的多标签页请求。
func observationSampling(c *gin.Context, name string, interval time.Duration) bool {
	return observationRequest(c.Request.Method == http.MethodPost, name, interval,
		"/run/powersystem-observation-requests", "/run/powersystem-capacity")
}

func observationRequest(request bool, name string, interval time.Duration, requestDir, dashboardDir string) bool {
	marker := filepath.Join(requestDir, name+".request")
	if _, err := os.Lstat(marker); err == nil {
		return true
	}
	if !request {
		return false
	}
	attempt, err := os.Stat(filepath.Join(dashboardDir, "."+name+".attempt"))
	if err == nil && time.Since(attempt.ModTime()) < interval {
		return false
	}
	f, err := os.OpenFile(marker, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return os.IsExist(err)
	}
	_ = f.Close()
	return true
}

func readQueueSnapshot(now time.Time) gin.H {
	unknown := gin.H{"known": false, "observed_at": nil,
		"gateway_pending": nil, "simulator_outbox_pending": nil,
		"mqtt_enqueued": nil, "mqtt_inflight": nil, "errors": nil}
	var snapshot queueSnapshot
	path := strings.TrimSpace(os.Getenv("QUEUE_SNAPSHOT_PATH"))
	if path == "" {
		path = "/run/powersystem-capacity/queue-snapshot.json"
	}
	f, err := os.Open(path)
	if err != nil {
		return unknown
	}
	defer f.Close()
	if err := json.NewDecoder(io.LimitReader(f, 1<<16)).Decode(&snapshot); err != nil {
		return unknown
	}
	at, err := time.Parse(time.RFC3339, snapshot.ObservedAt)
	if err != nil || at.After(now.Add(30*time.Second)) || now.Sub(at) > queueSnapshotMaxAge {
		return unknown
	}
	if snapshot.SchemaVersion != 1 || len(snapshot.MQTT.Clients) == 0 {
		return unknown
	}
	if snapshot.Gateway.Pending == nil && snapshot.Simulator.OutboxPending == nil && snapshot.MQTT.Enqueued == nil {
		return unknown
	}
	for _, value := range []*int64{snapshot.Gateway.Pending, snapshot.Simulator.OutboxPending,
		snapshot.MQTT.Enqueued, snapshot.MQTT.Inflight, snapshot.MQTT.AwaitingRel} {
		if value != nil && (*value < 0 || *value > math.MaxInt64/2) {
			return unknown
		}
	}
	errors := snapshot.Errors
	if errors == nil {
		errors = []string{}
	}
	return gin.H{"known": true, "observed_at": at.UTC().Format(time.RFC3339),
		"gateway_pending": int64OrNil(snapshot.Gateway.Pending),
		"simulator_outbox_pending": int64OrNil(snapshot.Simulator.OutboxPending),
		"mqtt_enqueued": int64OrNil(snapshot.MQTT.Enqueued),
		"mqtt_inflight": int64OrNil(snapshot.MQTT.Inflight),
		"errors": errors}
}

func int64OrNil(value *int64) any {
	if value == nil {
		return nil
	}
	return *value
}

func (s *Server) demoConsoleDiskCapacity(c *gin.Context) {
	now := time.Now().UTC()
	sampling := observationSampling(c, "disk-breakdown", 5*time.Minute)
	thresholds := s.pgMaintenanceThresholdsForRequest(c)
	unknown := gin.H{"known": false, "mountpoint": "/srv/powersystem-data", "observed_at": nil,
		"warning_percent": thresholds.DiskWarnPercent, "critical_percent": thresholds.DiskCriticalPercent,
		"breakdown_known": false, "sampling": sampling}
	base := strings.TrimRight(strings.TrimSpace(os.Getenv("PROMETHEUS_URL")), "/")
	if base == "" {
		base = "http://prometheus:9090"
	}
	client := &http.Client{Timeout: 3 * time.Second}
	selector := `{job="node",mountpoint="/srv/powersystem-data",fstype!~"tmpfs|overlay"}`
	size, sizeAt, err := readDiskMetric(c, client, base, "node_filesystem_size_bytes"+selector)
	if err != nil {
		ok(c, unknown)
		return
	}
	avail, availAt, err := readDiskMetric(c, client, base, "node_filesystem_avail_bytes"+selector)
	if err != nil || size <= 0 || size > math.MaxInt64 || avail < 0 || avail > size || math.Abs(sizeAt-availAt) > 30 || sizeAt > float64(now.Add(30*time.Second).Unix()) || availAt > float64(now.Add(30*time.Second).Unix()) || now.Sub(time.Unix(int64(math.Min(sizeAt, availAt)), 0)) > 90*time.Second {
		ok(c, unknown)
		return
	}
	observed := time.Unix(int64(math.Min(sizeAt, availAt)), 0).UTC()
	capacity := gin.H{"known": true, "mountpoint": "/srv/powersystem-data", "total_bytes": int64(size), "available_bytes": int64(avail),
		"used_percent": math.Round((1-avail/size)*1000) / 10, "observed_at": observed.Format(time.RFC3339),
		"warning_percent": thresholds.DiskWarnPercent, "critical_percent": thresholds.DiskCriticalPercent, "breakdown_known": false, "sampling": sampling}
	if breakdown, err := readDiskBreakdown(now); err == nil {
		capacity["breakdown_known"] = true
		capacity["breakdown_observed_at"] = breakdown.ObservedAt
		capacity["breakdown_categories"] = breakdown.Categories
		capacity["unattributed_bytes"] = breakdown.UnattributedBytes
	}
	ok(c, capacity)
}

type diskBreakdownCategory struct {
	ID          string `json:"id"`
	Label       string `json:"label"`
	ActualBytes int64  `json:"actual_bytes"`
	BudgetBytes *int64 `json:"budget_bytes"`
}

type diskBreakdown struct {
	SchemaVersion     int                     `json:"schema_version"`
	Mountpoint        string                  `json:"mountpoint"`
	ObservedAt        string                  `json:"observed_at"`
	ScannedBytes      int64                   `json:"scanned_bytes"`
	UnattributedBytes int64                   `json:"unattributed_bytes"`
	Categories        []diskBreakdownCategory `json:"categories"`
}

func readDiskBreakdown(now time.Time) (diskBreakdown, error) {
	var snapshot diskBreakdown
	path := strings.TrimSpace(os.Getenv("DISK_BREAKDOWN_PATH"))
	if path == "" {
		path = "/run/powersystem-capacity/disk-breakdown.json"
	}
	f, err := os.Open(path)
	if err != nil {
		return snapshot, err
	}
	defer f.Close()
	if err := json.NewDecoder(io.LimitReader(f, 1<<16)).Decode(&snapshot); err != nil {
		return snapshot, err
	}
	at, err := time.Parse(time.RFC3339, snapshot.ObservedAt)
	if err != nil || at.After(now.Add(30*time.Second)) || now.Sub(at) > 15*time.Minute {
		return snapshot, fmt.Errorf("disk breakdown missing or stale")
	}
	if snapshot.SchemaVersion != 1 || snapshot.Mountpoint != "/srv/powersystem-data" || snapshot.ScannedBytes < 0 || snapshot.UnattributedBytes < 0 || len(snapshot.Categories) != 16 {
		return snapshot, fmt.Errorf("invalid disk breakdown header")
	}
	allowed := map[string]bool{"postgres": true, "tdengine": true, "simulator": true, "restore_volumes": true, "emqx_data": true,
		"tdengine_logs": true, "rag_qdrant": true, "other_volumes": true, "container_logs": true,
		"images_cache": true, "other_docker": true, "backups": true, "project": true, "containerd": true, "incoming": true, "other_files": true}
	seen := make(map[string]bool, len(allowed))
	var sum int64
	for _, category := range snapshot.Categories {
		if !allowed[category.ID] || seen[category.ID] || category.Label == "" || category.ActualBytes < 0 ||
			category.ActualBytes > snapshot.ScannedBytes || (category.BudgetBytes != nil && *category.BudgetBytes <= 0) ||
			sum > snapshot.ScannedBytes-category.ActualBytes {
			return snapshot, fmt.Errorf("invalid disk breakdown category")
		}
		seen[category.ID] = true
		sum += category.ActualBytes
	}
	if sum != snapshot.ScannedBytes {
		return snapshot, fmt.Errorf("disk breakdown does not reconcile")
	}
	return snapshot, nil
}

func readDiskMetric(c *gin.Context, client *http.Client, base, query string) (float64, float64, error) {
	u, err := url.Parse(base + "/api/v1/query")
	if err != nil {
		return 0, 0, err
	}
	params := u.Query()
	// 区间选择器保留原始采样时间；普通即时向量的时间是查询求值时间。
	params.Set("query", query+"[2m]")
	u.RawQuery = params.Encode()
	req, err := http.NewRequestWithContext(c.Request.Context(), http.MethodGet, u.String(), nil)
	if err != nil {
		return 0, 0, err
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return 0, 0, fmt.Errorf("prometheus status %d", resp.StatusCode)
	}
	var result struct {
		Status string `json:"status"`
		Data   struct {
			ResultType string `json:"resultType"`
			Result     []struct {
				Values [][]json.RawMessage `json:"values"`
			} `json:"result"`
		} `json:"data"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&result); err != nil {
		return 0, 0, err
	}
	if result.Status != "success" || result.Data.ResultType != "matrix" || len(result.Data.Result) != 1 || len(result.Data.Result[0].Values) == 0 {
		return 0, 0, fmt.Errorf("disk metric missing or ambiguous")
	}
	values := result.Data.Result[0].Values
	latest := values[len(values)-1]
	if len(latest) != 2 {
		return 0, 0, fmt.Errorf("invalid disk sample")
	}
	var valueString string
	if err := json.Unmarshal(latest[1], &valueString); err != nil {
		return 0, 0, err
	}
	var timestamp float64
	if err := json.Unmarshal(latest[0], &timestamp); err != nil {
		return 0, 0, err
	}
	value, err := strconv.ParseFloat(valueString, 64)
	if err != nil || math.IsNaN(value) || math.IsInf(value, 0) || math.IsNaN(timestamp) || math.IsInf(timestamp, 0) {
		return 0, 0, fmt.Errorf("invalid disk metric")
	}
	return value, timestamp, nil
}

// 演示台只读运行快照。复用现成的限时队列探测结果，不在网页刷新时查询大表。
// 过期计数是 API 进程启动后的累计值，不能拿它当业务成功数或历史总数。
func (s *Server) demoConsoleInboxOperations(c *gin.Context) {
	sampling := observationSampling(c, "queue-snapshot", time.Minute)
	snapshot := s.inboxOperationsSnapshot(time.Now().UTC())
	snapshot["sampling"] = sampling
	ok(c, snapshot)
}

func (s *Server) inboxOperationsSnapshot(now time.Time) gin.H {
	m := &s.telemetry
	m.mu.Lock()
	queueAt := m.times["inbox_queue"]
	expiryAt := m.times["expiry_run"]
	expiryRows := m.counts["expiry_rows"]
	probeRows := m.counts["expiry_probe_rows"]
	known := m.auxValues["inbox_queue_stats_known"] == 1 && !queueAt.IsZero() && now.Sub(queueAt) <= 3*inboxQueueProbeInterval
	aux := make(map[string]float64, len(m.auxValues))
	for key, value := range m.auxValues {
		aux[key] = value
	}
	m.mu.Unlock()
	if probeRows > expiryRows {
		probeRows = expiryRows
	}

	var pendingIn, pendingOutside, pendingAll, outsideOldest any
	if known && useCount(aux["inbox_pending_rows_in_window"]) && useCount(aux["inbox_pending_rows_outside_window"]) {
		pendingIn, pendingOutside = int64(aux["inbox_pending_rows_in_window"]), int64(aux["inbox_pending_rows_outside_window"])
		if useCount(aux["inbox_pending_rows_all"]) && aux["inbox_pending_rows_all"] >= aux["inbox_pending_rows_in_window"]+aux["inbox_pending_rows_outside_window"] {
			pendingAll = int64(aux["inbox_pending_rows_all"])
		}
		outsideOldest = useSeconds(aux["inbox_outside_window_oldest_age_seconds"])
	} else {
		known = false
	}
	observedAt := now
	if !queueAt.IsZero() {
		observedAt = queueAt.UTC()
	}
	var lastRun any
	if !expiryAt.IsZero() {
		lastRun = expiryAt.UTC().Format(time.RFC3339)
	}
	stores := readQueueSnapshot(now)
	return gin.H{
		"observed_at":             observedAt.Format(time.RFC3339),
		"known":                   known,
		"pending_all":             pendingAll,
		"pending_in_window":       pendingIn,
		"pending_outside_window":  pendingOutside,
		"outside_window_oldest_age_seconds": outsideOldest,
		"head_age":                headAgeBuckets(aux, known),
		"admission":               s.admissionSnapshot(),
		"rates":                   inboxRateSnapshot(aux, known),
		"stores":                  stores,
		"expiry_rows_since_start": expiryRows - probeRows,
		"s02_enabled":             s.expiry.Enabled,
		"s02_last_run_at":         lastRun,
	}
}

// useCount 只接受有限、非负、可安全转 int64 的浮点；NaN 与 Inf 一律视为没有测量。
func useCount(value float64) bool {
	return !math.IsNaN(value) && !math.IsInf(value, 0) && value >= 0 && value <= math.MaxInt64/2
}

func useSeconds(value float64) any {
	if math.IsNaN(value) || math.IsInf(value, 0) || value < 0 {
		return nil
	}
	return math.Round(value*10) / 10
}

// headAgeBuckets 是 S01 冻结口径的队头年龄分布：每台未删除设备取窗口内最旧
// pending 行，按收到时间分桶。它是台数分布，不是行数分布，不能与 pending 相减。
func headAgeBuckets(aux map[string]float64, known bool) gin.H {
	keys := []string{"lt_1m", "m1_5m", "m5_15m", "m15_1h", "m1_6h", "ge_6h"}
	out := gin.H{"known": known}
	for _, key := range keys {
		out[key] = nil
	}
	var total any
	if known {
		total = int64(aux["inbox_head_age_devices_total"])
		for _, key := range keys {
			value, ok := aux["inbox_head_age_devices_"+key]
			if ok && useCount(value) {
				out[key] = int64(value)
			}
		}
	}
	out["devices"] = total
	out["limit"] = int64(aux["inbox_head_age_device_limit"])
	return out
}

// admissionSnapshot 读 API 进程内的准入缓冲。三个 channel 都是本进程实况，
// 空缓冲就是 0，不存在"未知"；队头年龄从 0 开始计，没有积压时也为 0。
func (s *Server) admissionSnapshot() gin.H {
	var head any
	if raw := s.ingressHead.Load(); raw > 0 {
		head = math.Round(time.Since(time.Unix(0, raw)).Seconds()*10) / 10
	} else {
		head = 0
	}
	return gin.H{
		"queued":           len(s.ingressQueue),
		"inflight":         len(s.ingressSlots),
		"waiting_ack":      len(s.ingressAcks),
		"head_age_seconds": head,
	}
}

func inboxRateSnapshot(aux map[string]float64, known bool) gin.H {
	out := gin.H{"known": known}
	for _, key := range []string{"inbox_receive_per_minute", "inbox_process_per_minute", "inbox_retry_per_minute"} {
		out[strings.TrimPrefix(key, "inbox_")] = nil
		if known && useCount(aux[key]) {
			out[strings.TrimPrefix(key, "inbox_")] = math.Round(aux[key])
		}
	}
	return out
}
