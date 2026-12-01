package main

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"regexp"
	"time"
)

const pushStatusPath = "/var/lib/librespan-push-status/status.json"

var pushJIDPattern = regexp.MustCompile(`^[a-z0-9][a-z0-9.-]{1,251}[a-z0-9]$`)

type pushHealthSnapshot struct {
	Version             int    `json:"version"`
	GeneratedAt         int64  `json:"generated_at"`
	Service             string `json:"service"`
	Available           bool   `json:"available"`
	JID                 string `json:"jid"`
	PublicKey           string `json:"vapid_public_key"`
	ActiveSubscriptions *int64 `json:"active_subscriptions"`
	Queued              *int64 `json:"queued"`
	SentRetained        *int64 `json:"sent_retained"`
	FailedRetained      *int64 `json:"failed_retained"`
	ExpiredRetained     *int64 `json:"expired_retained"`
	GoneRetained        *int64 `json:"gone_retained"`
}

// The web process never opens the gateway database or private configuration.
// The exporter writes this one bounded aggregate snapshot atomically.
func readPushHealth(path string, now time.Time, lang string) (HealthCheck, bool) {
	russian := lang == "ru"
	check := HealthCheck{Name: "LibreSpan Push Gateway", State: "warn", StateKey: "unavailable", Summary: "Aggregate Push status unavailable or stale."}
	if russian {
		check.Summary = "Сводка Push недоступна или устарела."
	}
	f, err := openPushStatus(path)
	if os.IsNotExist(err) {
		return HealthCheck{}, false // optional component
	}
	if err != nil {
		return check, true
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Size() > 8192 {
		return check, true
	}
	decoder := json.NewDecoder(io.LimitReader(f, 8193))
	decoder.DisallowUnknownFields()
	var snap pushHealthSnapshot
	if decoder.Decode(&snap) != nil || decoder.Decode(new(any)) != io.EOF || snap.Version != 1 || !snap.Available ||
		snap.GeneratedAt < now.Add(-3*time.Minute).Unix() || snap.GeneratedAt > now.Add(30*time.Second).Unix() {
		return check, true
	}
	key, err := base64.RawURLEncoding.DecodeString(snap.PublicKey)
	if err != nil || len(key) != 65 || key[0] != 4 || !pushJIDPattern.MatchString(snap.JID) {
		return check, true
	}
	for _, count := range []*int64{snap.ActiveSubscriptions, snap.Queued, snap.SentRetained, snap.FailedRetained, snap.ExpiredRetained, snap.GoneRetained} {
		if count == nil || *count < 0 {
			return check, true
		}
	}
	switch snap.Service {
	case "active", "inactive", "failed", "activating", "deactivating", "unknown":
	default:
		return check, true
	}
	if snap.Service == "active" {
		check.State, check.StateKey = "ok", "healthy"
	}
	check.Summary = fmt.Sprintf("Service: %s · enabled subscriptions: %d · queued: %d · accepted / failed (retained): %d / %d. Not a delivery receipt.", snap.Service, *snap.ActiveSubscriptions, *snap.Queued, *snap.SentRetained, *snap.FailedRetained)
	if russian {
		check.Summary = fmt.Sprintf("Служба: %s · включённые подписки: %d · в очереди: %d · принято / ошибки (сохранённые записи): %d / %d. Это не подтверждение доставки на устройство.", snap.Service, *snap.ActiveSubscriptions, *snap.Queued, *snap.SentRetained, *snap.FailedRetained)
	}
	check.Technical = fmt.Sprintf("JID: %s | Public VAPID: %s", snap.JID, snap.PublicKey)
	return check, true
}
