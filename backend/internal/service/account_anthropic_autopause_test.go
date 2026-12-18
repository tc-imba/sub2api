package service

import (
	"testing"
	"time"
)

func TestShouldAutoPauseAnthropic5h(t *testing.T) {
	now := time.Now()
	future := now.Add(2 * time.Hour)
	past := now.Add(-time.Minute)

	base := func() *Account {
		return &Account{
			Platform:         PlatformAnthropic,
			Type:             AccountTypeOAuth,
			SessionWindowEnd: &future,
			Extra:            map[string]any{"session_window_utilization": 1.0},
		}
	}

	cases := []struct {
		name   string
		mutate func(*Account)
		want   bool
	}{
		{"at 100% within window", func(a *Account) {}, true},
		{"1.0 as float noise (0.9999999999) counts", func(a *Account) { a.Extra["session_window_utilization"] = 0.9999999999 }, true},
		{"real 99.9999% does not pause at 100% cap", func(a *Account) { a.Extra["session_window_utilization"] = 0.999999 }, false},
		{"below default threshold", func(a *Account) { a.Extra["session_window_utilization"] = 0.8 }, false},
		{"window already reset -> resume", func(a *Account) { a.SessionWindowEnd = &past }, false},
		{"no window end -> fail-open", func(a *Account) { a.SessionWindowEnd = nil }, false},
		{"disabled per-account", func(a *Account) { a.Extra["auto_pause_5h_disabled"] = true }, false},
		{"per-account lower threshold met", func(a *Account) {
			a.Extra["session_window_utilization"] = 0.9
			a.Extra["auto_pause_5h_threshold"] = 0.85
		}, true},
		{"per-account higher threshold not met", func(a *Account) {
			a.Extra["session_window_utilization"] = 0.9
			a.Extra["auto_pause_5h_threshold"] = 0.95
		}, false},
		{"missing utilization -> no pause", func(a *Account) { delete(a.Extra, "session_window_utilization") }, false},
		{"non-anthropic untouched", func(a *Account) { a.Platform = PlatformOpenAI }, false},
		{"setup-token (not oauth) untouched", func(a *Account) { a.Type = AccountTypeSetupToken }, false},
		{"utilization as string", func(a *Account) { a.Extra["session_window_utilization"] = "1.0" }, true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			a := base()
			tc.mutate(a)
			if got := a.shouldAutoPauseAnthropic5h(now); got != tc.want {
				t.Fatalf("shouldAutoPauseAnthropic5h = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestIsSchedulableHonorsAnthropic5hAutoPause(t *testing.T) {
	now := time.Now()
	future := now.Add(2 * time.Hour)
	acc := &Account{
		Status:           StatusActive,
		Schedulable:      true,
		Platform:         PlatformAnthropic,
		Type:             AccountTypeOAuth,
		SessionWindowEnd: &future,
		Extra:            map[string]any{"session_window_utilization": 0.5},
	}
	if !acc.IsSchedulable() {
		t.Fatal("account at 50% util should be schedulable")
	}
	acc.Extra["session_window_utilization"] = 1.0
	if acc.IsSchedulable() {
		t.Fatal("account at 100% util must be unscheduled by auto-pause")
	}
	// opting out restores schedulability
	acc.Extra["auto_pause_5h_disabled"] = true
	if !acc.IsSchedulable() {
		t.Fatal("disabled auto-pause should keep account schedulable at 100%")
	}
}

func TestLoadAnthropic5hAutoPauseDefault(t *testing.T) {
	t.Setenv("ANTHROPIC_AUTO_PAUSE_5H_THRESHOLD", "")
	if got := loadAnthropic5hAutoPauseDefault(); got != 1.0 {
		t.Fatalf("default = %v, want 1.0", got)
	}
	t.Setenv("ANTHROPIC_AUTO_PAUSE_5H_THRESHOLD", "0.9")
	if got := loadAnthropic5hAutoPauseDefault(); got != 0.9 {
		t.Fatalf("override = %v, want 0.9", got)
	}
	t.Setenv("ANTHROPIC_AUTO_PAUSE_5H_THRESHOLD", "0")
	if got := loadAnthropic5hAutoPauseDefault(); got != 0 {
		t.Fatalf("disable = %v, want 0", got)
	}
}
