package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"powersystem/backend/internal/retention"
)

func TestDisabledAndArgumentErrorsAreSafe(t *testing.T) {
	t.Setenv("CAPACITY_DATABASE_URL", "")
	var b bytes.Buffer
	if code := run(nil, &b); code != 0 {
		t.Fatal(code)
	}
	var out retention.Result
	if json.Unmarshal(b.Bytes(), &out) != nil || out.Status != "disabled" {
		t.Fatal(b.String())
	}
	b.Reset()
	if run([]string{"--dsn", "secret-password"}, &b) != 2 || strings.Contains(b.String(), "secret-password") {
		t.Fatal("unsafe argument output")
	}
	t.Setenv("CAPACITY_DATABASE_URL", "not-a-dsn-secret")
	b.Reset()
	if run([]string{"--mode", "apply"}, &b) != 2 || strings.Contains(b.String(), "not-a-dsn-secret") {
		t.Fatal("unsafe error")
	}
}

func TestIndexPlanDisabledHasNoStateWrites(t *testing.T) {
	t.Setenv("CAPACITY_DATABASE_URL", "")
	state := filepath.Join(t.TempDir(), "must-not-exist")
	var out bytes.Buffer
	if code := run([]string{"--mode", "index-plan", "--state-dir", state}, &out); code != 0 || !strings.Contains(out.String(), `"status":"disabled"`) {
		t.Fatalf("disabled index plan: %d %s", code, out.String())
	}
	if _, err := os.Stat(state); !os.IsNotExist(err) {
		t.Fatal("read-only index plan created a state directory")
	}
}
func TestStateIsReplacedAndLeaseFailsClosed(t *testing.T) {
	dir := t.TempDir()
	if e := atomicJSON(dir, "plan.json", map[string]int{"v": 1}); e != nil {
		t.Fatal(e)
	}
	if e := atomicJSON(dir, "plan.json", map[string]int{"v": 2}); e != nil {
		t.Fatal(e)
	}
	b, e := os.ReadFile(filepath.Join(dir, "plan.json"))
	if e != nil || string(b) != "{\"v\":2}\n" {
		t.Fatal(string(b), e)
	}
	if e = os.WriteFile(filepath.Join(dir, "retention.lock"), nil, 0600); e != nil {
		t.Fatal(e)
	}
	t.Setenv("CAPACITY_DATABASE_URL", "unused")
	var out bytes.Buffer
	if run([]string{"--mode", "plan", "--state-dir", dir}, &out) != 2 || !strings.Contains(out.String(), "retention_already_running_or_lock_unavailable") {
		t.Fatal(out.String())
	}
}

func TestApplyRejectsSymlinkPlan(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(t.TempDir(), "external.json")
	if e := os.WriteFile(target, []byte("{}"), 0600); e != nil {
		t.Fatal(e)
	}
	if e := os.Symlink(target, filepath.Join(dir, "plan.json")); e != nil {
		t.Skip("symlink creation unavailable")
	}
	t.Setenv("CAPACITY_DATABASE_URL", "unused")
	var out bytes.Buffer
	if run([]string{"--mode", "apply", "--state-dir", dir, "--confirm-plan", strings.Repeat("a", 64)}, &out) != 2 || !strings.Contains(out.String(), "confirmed_plan_unavailable") {
		t.Fatal(out.String())
	}
}
