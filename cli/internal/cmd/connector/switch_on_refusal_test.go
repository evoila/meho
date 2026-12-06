// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"net/http"
	"strings"
	"testing"
)

const switchOnRefusalAnswer = `{"detail":"switch_on_needs_person: Only a person in the web console ` +
	`can switch on the connector 'acme-1.x'. Switch it on in the web console, or ask an Admin ` +
	`to do it there. Nothing was changed."}`

func TestSwitchOnRefusalPrintsTheBackplaneText(t *testing.T) {
	cmd, _, errBuf := newPreferTestCmd()
	if err := renderHTTPStatus(cmd, "https://backplane.example", http.StatusForbidden,
		[]byte(switchOnRefusalAnswer), false); err == nil {
		t.Fatal("a refusal must return an error")
	}
	stderr := errBuf.String()
	if !strings.Contains(stderr, "Switch it on in the web console, or ask an Admin to do it there.") {
		t.Errorf("stderr should carry the refusal text: %q", stderr)
	}
	if strings.Contains(stderr, "requires tenant_admin role") {
		t.Errorf("the refusal is not a missing role: %q", stderr)
	}
}

func TestOther403KeepsTheRoleHint(t *testing.T) {
	cmd, _, errBuf := newPreferTestCmd()
	_ = renderHTTPStatus(cmd, "https://backplane.example", http.StatusForbidden,
		[]byte(`{"detail":"Insufficient role"}`), false)
	if !strings.Contains(errBuf.String(), "requires tenant_admin role") {
		t.Errorf("another 403 keeps the role hint: %q", errBuf.String())
	}
}

func TestSwitchOnVerbsSayTheRuleInTheirHelp(t *testing.T) {
	for name, long := range map[string]string{
		"edit-op":                  newEditOpCmd().Long,
		"enable":                   newEnableCmd().Long,
		"tenant-setting set":       newTenantSettingSetCmd(false).Long,
		"tenant-setting set-group": newTenantSettingSetCmd(true).Long,
	} {
		if !strings.Contains(long, "Only a person in the web console switches") {
			t.Errorf("%s help should say who may switch on: %q", name, long)
		}
	}
	if strings.Contains(newDisableCmd().Long, "Only a person in the web console") {
		t.Error("disable switches off; its help has no switch-on rule")
	}
}
