// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package targets

import (
	"bytes"
	"strings"
	"testing"
	"time"

	"github.com/evoila/meho/cli/internal/api"
)

// TestPrintTargetSummaryShowsHighRisk — describe names the mark and who set it.
func TestPrintTargetSummaryShowsHighRisk(t *testing.T) {
	yes := true
	source := api.TargetHighRiskSourceMeho
	tgt := &api.Target{
		Id:             mustUUID(t, "11111111-1111-1111-1111-111111111111"),
		TenantId:       mustUUID(t, "22222222-2222-2222-2222-222222222222"),
		Name:           "vault",
		Product:        "vault",
		Host:           "vault.example",
		AuthModel:      "shared_service_account",
		HighRisk:       &yes,
		HighRiskSource: &source,
		CreatedAt:      time.Date(2026, 5, 1, 0, 0, 0, 0, time.UTC),
		UpdatedAt:      time.Date(2026, 5, 1, 0, 0, 0, 0, time.UTC),
	}
	var buf bytes.Buffer
	printTargetSummary(&buf, tgt)
	if !strings.Contains(buf.String(), "high_risk:         yes (set by meho)") {
		t.Errorf("describe misses the high risk line; got %q", buf.String())
	}

	tgt.HighRisk, tgt.HighRiskSource = nil, nil
	buf.Reset()
	printTargetSummary(&buf, tgt)
	if !strings.Contains(buf.String(), "high_risk:         unknown") {
		t.Errorf("describe of a target without the field; got %q", buf.String())
	}
}

// TestHighRiskTextSaysUnknownWhenTheFieldIsMissing — no field is "unknown",
// and only an explicit false is "no".
func TestHighRiskTextSaysUnknownWhenTheFieldIsMissing(t *testing.T) {
	if got := highRiskText(nil, nil); got != "unknown" {
		t.Errorf("highRiskText(nil, nil) = %q, want %q", got, "unknown")
	}
	no := false
	if got := highRiskText(&no, nil); got != "no" {
		t.Errorf("highRiskText(&false, nil) = %q, want %q", got, "no")
	}
}

// TestPrintTargetsTableShowsHighRisk — the list has a HIGH RISK column.
func TestPrintTargetsTableShowsHighRisk(t *testing.T) {
	yes := true
	source := api.TargetSummaryHighRiskSourceAdmin
	rows := []api.TargetSummary{
		{Id: mustUUID(t, "11111111-1111-1111-1111-111111111111"), Name: "kc", Product: "keycloak", Host: "kc.example", HighRisk: &yes, HighRiskSource: &source},
		{Id: mustUUID(t, "22222222-2222-2222-2222-222222222222"), Name: "web", Product: "linux", Host: "web.example"},
	}
	var buf bytes.Buffer
	printTargetsTable(&buf, rows)
	lines := strings.Split(strings.TrimSpace(buf.String()), "\n")
	if len(lines) != 3 || !strings.HasSuffix(lines[0], "HIGH RISK") {
		t.Fatalf("table header; got %q", buf.String())
	}
	if !strings.HasSuffix(lines[1], "yes (set by admin)") || !strings.HasSuffix(lines[2], "unknown") {
		t.Errorf("table rows; got %q", buf.String())
	}
}
