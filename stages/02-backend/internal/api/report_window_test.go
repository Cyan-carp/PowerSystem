package api

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
)

func availabilityWindowFor(t *testing.T, query string) (time.Time, time.Time, bool) {
	t.Helper()
	gin.SetMode(gin.TestMode)
	c, _ := gin.CreateTestContext(httptest.NewRecorder())
	c.Request = httptest.NewRequest(http.MethodGet, "/reports/availability"+query, nil)
	var s Server
	return s.availabilityWindow(c)
}

// 默认窗口两端必须落在整点，否则每台设备要在首尾各补一次原始区间查询。
func TestAvailabilityWindowAlignsDefaultToClosedHours(t *testing.T) {
	start, end, valid := availabilityWindowFor(t, "")
	if !valid {
		t.Fatal("default window must be valid")
	}
	if end.Minute() != 0 || end.Second() != 0 || end.Nanosecond() != 0 {
		t.Fatalf("end not hour aligned: %s", end)
	}
	if start.Minute() != 0 || start.Second() != 0 || start.Nanosecond() != 0 {
		t.Fatalf("start not hour aligned: %s", start)
	}
	if end.Sub(start) != 7*24*time.Hour {
		t.Fatalf("window=%s, want 168h", end.Sub(start))
	}
	if end.After(time.Now().UTC()) {
		t.Fatalf("end %s must not run ahead of now", end)
	}
}

func TestAvailabilityWindowKeepsExplicitBounds(t *testing.T) {
	start, end, valid := availabilityWindowFor(t, "?start=2026-11-01T10:30:00Z&end=2026-11-08T10:30:00Z")
	if !valid {
		t.Fatal("explicit window must be valid")
	}
	if !start.Equal(time.Date(2026, 11, 1, 10, 30, 0, 0, time.UTC)) {
		t.Fatalf("start rewritten: %s", start)
	}
	if !end.Equal(time.Date(2026, 11, 8, 10, 30, 0, 0, time.UTC)) {
		t.Fatalf("end rewritten: %s", end)
	}
}

func TestAvailabilityWindowKeepsExplicitEndOnly(t *testing.T) {
	start, end, valid := availabilityWindowFor(t, "?end=2026-11-08T10:30:00Z")
	if !valid {
		t.Fatal("end-only window must be valid")
	}
	if end.Minute() != 30 {
		t.Fatalf("explicit end must stay unaligned, got %s", end)
	}
	if end.Sub(start) != 7*24*time.Hour {
		t.Fatalf("window=%s, want 168h", end.Sub(start))
	}
}

func TestAvailabilityWindowKeepsExplicitStartOnly(t *testing.T) {
	// 起点须落在 reportMaxDays(31 天) 之内，否则 reportWindow 先一步判非法。
	start, end, valid := availabilityWindowFor(t, "?start=2026-11-20T10:30:00Z")
	if !valid {
		t.Fatal("start-only window must be valid")
	}
	if start.Minute() != 30 {
		t.Fatalf("explicit start must stay unaligned, got %s", start)
	}
	if time.Since(end) > time.Minute {
		t.Fatalf("end should still be now, got %s", end)
	}
}

func TestAvailabilityWindowAlignsCSVDefault(t *testing.T) {
	_, end, valid := availabilityWindowFor(t, "?format=csv")
	if !valid {
		t.Fatal("csv default window must be valid")
	}
	if end.Minute() != 0 || end.Second() != 0 || end.Nanosecond() != 0 {
		t.Fatalf("csv end not hour aligned: %s", end)
	}
}

func TestAvailabilityWindowRejectsInvalidFormat(t *testing.T) {
	if _, _, valid := availabilityWindowFor(t, "?format=json"); valid {
		t.Fatal("format=json must be rejected")
	}
}

func TestAvailabilityWindowRejectsInvertedRange(t *testing.T) {
	if _, _, valid := availabilityWindowFor(t, "?start=2026-11-08T10:30:00Z&end=2026-11-01T10:30:00Z"); valid {
		t.Fatal("inverted window must be rejected")
	}
}
