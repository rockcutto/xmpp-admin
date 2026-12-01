package main

import (
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testPushSnapshot(now time.Time) map[string]any {
	key := make([]byte, 65)
	key[0] = 4
	return map[string]any{"version": 1, "generated_at": now.Unix(), "service": "active", "available": true,
		"jid": "push.example.org", "vapid_public_key": base64.RawURLEncoding.EncodeToString(key),
		"active_subscriptions": 3, "queued": 2, "sent_retained": 5, "failed_retained": 1, "expired_retained": 0, "gone_retained": 0}
}

func TestPushHealthOptionalAndValid(t *testing.T) {
	p := filepath.Join(t.TempDir(), "status.json")
	now := time.Unix(1700000000, 0)
	if _, ok := readPushHealth(p, now, "en"); ok {
		t.Fatal("absent optional gateway should not display")
	}
	data, _ := json.Marshal(testPushSnapshot(now))
	if err := os.WriteFile(p, data, 0600); err != nil {
		t.Fatal(err)
	}
	health, ok := readPushHealth(p, now, "en")
	if !ok || health.State != "ok" || !strings.Contains(health.Summary, "queued: 2") || !strings.Contains(health.Technical, "push.example.org") {
		t.Fatalf("unexpected check: %+v", health)
	}
	ru, _ := readPushHealth(p, now, "ru")
	if !strings.Contains(ru.Summary, "в очереди: 2") {
		t.Fatal(ru.Summary)
	}
}

func TestPushHealthRejectsUnsafeOrStaleSnapshots(t *testing.T) {
	now := time.Unix(1700000000, 0)
	p := filepath.Join(t.TempDir(), "status.json")
	for name, mutate := range map[string]func(map[string]any){
		"stale":         func(s map[string]any) { s["generated_at"] = now.Add(-4 * time.Minute).Unix() },
		"future":        func(s map[string]any) { s["generated_at"] = now.Add(time.Hour).Unix() },
		"unknown-field": func(s map[string]any) { s["endpoint"] = "must-not-display" },
		"bad-key":       func(s map[string]any) { s["vapid_public_key"] = "private-key" },
		"negative":      func(s map[string]any) { s["queued"] = -1 },
		"missing-count": func(s map[string]any) { delete(s, "sent_retained") },
		"unavailable":   func(s map[string]any) { s["available"] = false },
	} {
		t.Run(name, func(t *testing.T) {
			s := testPushSnapshot(now)
			mutate(s)
			raw, _ := json.Marshal(s)
			if err := os.WriteFile(p, raw, 0600); err != nil {
				t.Fatal(err)
			}
			h, ok := readPushHealth(p, now, "en")
			if !ok || h.State != "warn" || h.Technical != "" || strings.Contains(h.Summary, "must-not-display") {
				t.Fatalf("invalid snapshot was trusted: %+v", h)
			}
		})
	}
	s := testPushSnapshot(now)
	s["service"] = "inactive"
	raw, _ := json.Marshal(s)
	if err := os.WriteFile(p, raw, 0600); err != nil {
		t.Fatal(err)
	}
	if h, _ := readPushHealth(p, now, "en"); h.State != "warn" {
		t.Fatalf("inactive service: %+v", h)
	}
}
