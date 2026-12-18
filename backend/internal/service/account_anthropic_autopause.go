package service

import (
	"context"
	"log/slog"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
)

// anthropicDefault5hAutoPauseThreshold is the global default utilization (0-1) at
// which Anthropic OAuth accounts are removed from scheduling for the remainder of
// their 5h subscription window.
//
// Rationale: when an account has pay-as-you-go credit, Anthropic keeps serving
// requests past the included 5h quota WITHOUT returning 429, so the reactive
// rate-limit path (SetRateLimited on 429) never triggers and the account silently
// spends credit. This proactively caps usage at the 5h boundary, mirroring the
// OpenAI/Grok quota auto-pause behaviour.
//
// Override globally with ANTHROPIC_AUTO_PAUSE_5H_THRESHOLD (a 0-1 fraction; set 0
// to disable auto-pause entirely). Per-account overrides via account Extra:
//   - "auto_pause_5h_disabled" (bool): exempt this account
//   - "auto_pause_5h_threshold" (0-1): custom threshold for this account
var anthropicDefault5hAutoPauseThreshold = loadAnthropic5hAutoPauseDefault()

func loadAnthropic5hAutoPauseDefault() float64 {
	if raw := strings.TrimSpace(os.Getenv("ANTHROPIC_AUTO_PAUSE_5H_THRESHOLD")); raw != "" {
		if v, err := strconv.ParseFloat(raw, 64); err == nil {
			return clamp01(v)
		}
	}
	return 1.0
}

// anthropic5hAutoPauseThreshold resolves the effective 5h auto-pause threshold for an
// account: 0 means auto-pause is disabled for it.
func anthropic5hAutoPauseThreshold(account *Account) float64 {
	if account == nil || account.Platform != PlatformAnthropic || account.Type != AccountTypeOAuth {
		return 0
	}
	if resolveAccountExtraBool(account.Extra, "auto_pause_5h_disabled") {
		return 0
	}
	threshold := anthropicDefault5hAutoPauseThreshold
	if t, ok := resolveAccountExtraNumber(account.Extra, "auto_pause_5h_threshold"); ok && t > 0 {
		threshold = clamp01(t)
	}
	if threshold <= 0 {
		return 0
	}
	return threshold
}

// anthropic5hAutoPauseTriggered is the shared decision: an Anthropic OAuth account has
// reached its 5h utilization cap and should be unscheduled until `end`. It gates on a
// known, future window end so paused accounts auto-resume when the window rolls over
// (no traffic flows to refresh utilization while paused). A missing/past end returns
// false (fail-open), so an account can never get stuck disabled on stale data.
func anthropic5hAutoPauseTriggered(account *Account, util float64, end *time.Time, now time.Time) bool {
	threshold := anthropic5hAutoPauseThreshold(account)
	if threshold <= 0 {
		return false
	}
	if end == nil || !now.Before(*end) {
		return false
	}
	return util+1e-9 >= threshold
}

// shouldAutoPauseAnthropic5h is the scheduling-time (read) guard used by IsSchedulable,
// reading the passively-sampled "session_window_utilization" (0-1) from account Extra.
func (a *Account) shouldAutoPauseAnthropic5h(now time.Time) bool {
	util, ok := resolveAccountExtraNumber(a.Extra, "session_window_utilization")
	if !ok {
		return false
	}
	return anthropic5hAutoPauseTriggered(a, util, a.SessionWindowEnd, now)
}

// parseAnthropic5hReset extracts the 5h window end from the unified-5h-reset header
// (Unix seconds; tolerates millisecond timestamps), returning nil when absent or out
// of a sane range. Mirrors the validation in UpdateSessionWindow.
func parseAnthropic5hReset(headers http.Header) *time.Time {
	resetStr := headers.Get("anthropic-ratelimit-unified-5h-reset")
	if resetStr == "" {
		return nil
	}
	ts, err := strconv.ParseInt(resetStr, 10, 64)
	if err != nil {
		return nil
	}
	if ts > 1e11 {
		ts = ts / 1000
	}
	end := time.Unix(ts, 0)
	now := time.Now()
	if end.Before(now.Add(-5*time.Hour)) || end.After(now.Add(7*24*time.Hour)) {
		return nil
	}
	return &end
}

// maybeAutoPauseAnthropic5h is the response-time (write) guard, invoked from passive
// header sampling. When utilization reaches the cap it rate-limits the account until
// the window resets, reusing RateLimitResetAt (which enqueues a scheduler rebuild) so
// the exclusion takes effect immediately rather than waiting for the periodic snapshot
// rebuild — session_window_utilization changes alone do not trigger a rebuild. The
// window end is taken from the response headers (the in-memory account may still hold
// the previous window's end at this point), falling back to the stored value.
func (s *RateLimitService) maybeAutoPauseAnthropic5h(ctx context.Context, account *Account, util float64, headers http.Header) {
	end := parseAnthropic5hReset(headers)
	if end == nil {
		end = account.SessionWindowEnd
	}
	now := time.Now()
	if !anthropic5hAutoPauseTriggered(account, util, end, now) {
		return
	}
	// Already rate-limited at least until this window end → nothing to do.
	if account.RateLimitResetAt != nil && now.Before(*account.RateLimitResetAt) && !account.RateLimitResetAt.Before(*end) {
		return
	}
	if err := s.accountRepo.SetRateLimited(ctx, account.ID, *end); err != nil {
		slog.Warn("anthropic_5h_autopause_set_rate_limited_failed", "account_id", account.ID, "error", err)
		return
	}
	s.notifyAccountSchedulingBlocked(account, *end, "5h_autopause")
	slog.Info("anthropic_5h_autopause_triggered",
		"account_id", account.ID, "utilization", util,
		"threshold", anthropic5hAutoPauseThreshold(account), "until", *end)
}
