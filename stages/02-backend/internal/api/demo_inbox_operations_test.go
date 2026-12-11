package api

import (
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
)

func TestObservationRequestReadOnlyAndCooldown(t *testing.T) {
	requestDir, dashboardDir := t.TempDir(), t.TempDir()
	request := func(write bool) bool {
		return observationRequest(write, "queue-snapshot", time.Minute, requestDir, dashboardDir)
	}
	marker := filepath.Join(requestDir, "queue-snapshot.request")
	if request(false) {
		t.Fatal("read must not start a collector")
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatalf("read created a marker: %v", err)
	}
	if !request(true) || !request(true) || !request(false) {
		t.Fatal("first request, duplicate and read must report the same pending sample")
	}
	if err := os.Remove(marker); err != nil {
		t.Fatal(err)
	}
	attempt := filepath.Join(dashboardDir, ".queue-snapshot.attempt")
	if err := os.WriteFile(attempt, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if request(true) {
		t.Fatal("cooldown must prevent a new sample")
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatalf("cooldown left a marker: %v", err)
	}
	old := time.Now().Add(-2 * time.Minute)
	if err := os.Chtimes(attempt, old, old); err != nil {
		t.Fatal(err)
	}
	if !request(true) {
		t.Fatal("request after cooldown must start a fresh sample")
	}
}

func TestDemoConsoleInboxOperationsUsesBoundedSnapshot(t *testing.T) {
	gin.SetMode(gin.TestMode)
	s := &Server{expiry: inboxExpirySettings{Enabled: true}}
	s.telemetry.auxValues = unknownInboxQueueValues()
	s.telemetry.counts = map[string]uint64{"expiry_rows": 12, "expiry_probe_rows": 2}
	call := func() map[string]any {
		t.Helper()
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest("GET", "/api/v1/demo-console/inbox-operations", nil)
		s.demoConsoleInboxOperations(c)
		var body struct {
			Data map[string]any `json:"data"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != 200 {
			t.Fatalf("response=%d %s err=%v", w.Code, w.Body.String(), err)
		}
		return body.Data
	}
	unknown := call()
	if unknown["known"] != false || unknown["pending_in_window"] != nil || unknown["pending_outside_window"] != nil {
		t.Fatalf("unknown queue must remain unknown: %+v", unknown)
	}
	s.telemetry.auxValues = map[string]float64{"inbox_queue_stats_known": 1, "inbox_pending_rows_all": 10,
		"inbox_pending_rows_in_window": 7, "inbox_pending_rows_outside_window": 3,
		"inbox_outside_window_oldest_age_seconds": 61.24, "inbox_head_age_devices_total": 4,
		"inbox_head_age_devices_lt_1m": 3, "inbox_head_age_devices_ge_6h": 1,
		"inbox_head_age_device_limit": 5000,
		"inbox_receive_per_minute": 120, "inbox_process_per_minute": 119.5, "inbox_retry_per_minute": math.NaN()}
	s.telemetry.times = map[string]time.Time{"inbox_queue": time.Now().UTC(), "expiry_run": time.Now().UTC()}
	known := call()
	if known["known"] != true || known["pending_in_window"] != float64(7) || known["pending_outside_window"] != float64(3) || known["expiry_rows_since_start"] != float64(10) || known["s02_enabled"] != true {
		t.Fatalf("wrong bounded snapshot: %+v", known)
	}
	if known["pending_all"] != float64(10) || known["outside_window_oldest_age_seconds"] != 61.2 {
		t.Fatalf("pending totals must come from the same probe: %+v", known)
	}
	head, _ := known["head_age"].(map[string]any)
	if head["devices"] != float64(4) || head["lt_1m"] != float64(3) || head["ge_6h"] != float64(1) || head["m1_5m"] != nil {
		t.Fatalf("head age buckets must not invent empty values: %+v", head)
	}
	rates, _ := known["rates"].(map[string]any)
	if rates["receive_per_minute"] != float64(120) || rates["process_per_minute"] != float64(120) || rates["retry_per_minute"] != nil {
		t.Fatalf("rates must round and keep unknown as null: %+v", rates)
	}
	stores, _ := known["stores"].(map[string]any)
	if stores["known"] != false || stores["gateway_pending"] != nil {
		t.Fatalf("missing host snapshot must stay unknown: %+v", stores)
	}
	admission, _ := known["admission"].(map[string]any)
	if admission["queued"] != float64(0) || admission["head_age_seconds"] != float64(0) {
		t.Fatalf("empty admission buffer is a real zero: %+v", admission)
	}
	if got := known["pending_in_window"]; got != float64(7) {
		t.Fatalf("unexpected window count: %+v", got)
	}
	s.telemetry.auxValues["inbox_pending_rows_all"] = 5
	if got := call(); got["pending_all"] != nil {
		t.Fatalf("inconsistent total must not be displayed: %+v", got)
	}
	s.telemetry.auxValues["inbox_pending_rows_all"] = 10
	s.telemetry.auxValues["inbox_pending_rows_in_window"] = math.NaN()
	if got := call(); got["known"] != false || got["pending_in_window"] != nil || got["pending_all"] != nil {
		t.Fatalf("NaN must not become a displayed count: %+v", got)
	}
}

func TestQueueSnapshotRejectsStaleMissingAndPartialFiles(t *testing.T) {
	write := func(t *testing.T, body string) string {
		t.Helper()
		path := t.TempDir() + "/queue-snapshot.json"
		if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
			t.Fatalf("write: %v", err)
		}
		t.Setenv("QUEUE_SNAPSHOT_PATH", path)
		return path
	}
	now := time.Now().UTC()
	fresh := func(age time.Duration, gateway, simulator, mqtt string) string {
		return fmt.Sprintf(`{"schema_version":1,"observed_at":%q,"gateway":{"pending":%s},"simulator":{"outbox_pending":%s},"mqtt":{"enqueued":%s,"inflight":0,"awaiting_rel":0,"clients":[{"client_id":"a"}]},"errors":[]}`,
			now.Add(-age).Format(time.RFC3339), gateway, simulator, mqtt)
	}
	write(t, fresh(10*time.Second, "51", "0", "0"))
	got := readQueueSnapshot(now)
	if got["known"] != true || got["gateway_pending"] != int64(51) || got["simulator_outbox_pending"] != int64(0) || got["mqtt_enqueued"] != int64(0) {
		t.Fatalf("fresh snapshot not read: %+v", got)
	}
	write(t, fresh(queueSnapshotMaxAge+time.Second, "51", "0", "0"))
	if got := readQueueSnapshot(now); got["known"] != false || got["gateway_pending"] != nil {
		t.Fatalf("stale snapshot must be unknown: %+v", got)
	}
	write(t, fresh(10*time.Second, "null", "null", "null"))
	if got := readQueueSnapshot(now); got["known"] != false {
		t.Fatalf("snapshot with every source failed must be unknown: %+v", got)
	}
	write(t, fresh(10*time.Second, "51", "null", "null"))
	if got := readQueueSnapshot(now); got["known"] != true || got["gateway_pending"] != int64(51) || got["mqtt_enqueued"] != nil {
		t.Fatalf("partial snapshot must expose only measured sources: %+v", got)
	}
	write(t, fresh(10*time.Second, "51", "0", "0")[:60])
	if got := readQueueSnapshot(now); got["known"] != false {
		t.Fatalf("truncated snapshot must be unknown: %+v", got)
	}
	t.Setenv("QUEUE_SNAPSHOT_PATH", t.TempDir()+"/absent.json")
	if got := readQueueSnapshot(now); got["known"] != false {
		t.Fatalf("missing file must be unknown: %+v", got)
	}
}

func TestDemoConsoleDiskCapacityOnlyShowsFreshHostMetric(t *testing.T) {
	gin.SetMode(gin.TestMode)
	stale := false
	sampleAt := time.Now().Add(-15 * time.Second).Unix()
	metrics := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.Contains(r.URL.Query().Get("query"), `mountpoint="/srv/powersystem-data"`) {
			t.Fatal("must monitor the production data disk, not the OS root filesystem")
		}
		if !strings.HasSuffix(r.URL.Query().Get("query"), "[2m]") {
			t.Error("query must preserve raw sample timestamps")
			http.Error(w, "range selector required", http.StatusBadRequest)
			return
		}
		value := "200"
		if strings.Contains(r.URL.Query().Get("query"), "avail") {
			value = "30"
		}
		at := float64(sampleAt)
		if stale {
			at -= 180
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(fmt.Sprintf(`{"status":"success","data":{"resultType":"matrix","result":[{"values":[[%f,"999"],[%f,%q]]}]}}`, at-15, at, value)))
	}))
	defer metrics.Close()
	old, had := os.LookupEnv("PROMETHEUS_URL")
	if err := os.Setenv("PROMETHEUS_URL", metrics.URL); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if had {
			_ = os.Setenv("PROMETHEUS_URL", old)
		} else {
			_ = os.Unsetenv("PROMETHEUS_URL")
		}
	})
	s := &Server{}
	call := func() map[string]any {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest("GET", "/api/v1/demo-console/disk-capacity", nil)
		s.demoConsoleDiskCapacity(c)
		var body struct {
			Data map[string]any `json:"data"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || w.Code != 200 {
			t.Fatalf("response=%d %s err=%v", w.Code, w.Body.String(), err)
		}
		return body.Data
	}
	if got := call(); got["known"] != true || got["used_percent"] != float64(85) || got["available_bytes"] != float64(30) || got["observed_at"] != time.Unix(sampleAt, 0).UTC().Format(time.RFC3339) {
		t.Fatalf("wrong capacity: %+v", got)
	}
	stale = true
	if got := call(); got["known"] != false {
		t.Fatalf("stale sample must be unknown: %+v", got)
	}
	metrics.Close()
	if got := call(); got["known"] != false {
		t.Fatalf("unavailable source must be unknown: %+v", got)
	}
}

func TestDiskBreakdownRejectsStaleAndInconsistentSnapshots(t *testing.T) {
	path := t.TempDir() + "/disk-breakdown.json"
	t.Setenv("DISK_BREAKDOWN_PATH", path)
	now := time.Now().UTC()
	ids := []string{"postgres", "tdengine", "simulator", "restore_volumes", "emqx_data", "tdengine_logs", "rag_qdrant", "other_volumes", "container_logs", "images_cache", "other_docker", "backups", "project", "containerd", "incoming", "other_files"}
	write := func(at time.Time, scanned int64) {
		t.Helper()
		categories := make([]diskBreakdownCategory, 0, len(ids))
		for _, id := range ids {
			categories = append(categories, diskBreakdownCategory{ID: id, Label: id, ActualBytes: 10})
		}
		body, err := json.Marshal(diskBreakdown{SchemaVersion: 1, Mountpoint: "/srv/powersystem-data",
			ObservedAt: at.Format(time.RFC3339), ScannedBytes: scanned, UnattributedBytes: 5, Categories: categories})
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, body, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write(now, 160)
	if snapshot, err := readDiskBreakdown(now); err != nil || len(snapshot.Categories) != 16 {
		t.Fatalf("fresh complete snapshot rejected: %v", err)
	}
	write(now.Add(-16*time.Minute), 160)
	if _, err := readDiskBreakdown(now); err == nil {
		t.Fatal("stale snapshot must be unknown")
	}
	write(now, 159)
	if _, err := readDiskBreakdown(now); err == nil {
		t.Fatal("unreconciled categories must be unknown")
	}
}
