// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package connector

import (
	"encoding/json"
	"strings"
)

// errCodeSwitchOnNeedsPerson is the code of the backplane's 403 when a
// caller that is not a person in the web console asks to switch an
// operation, a group or a connector on.
const errCodeSwitchOnNeedsPerson = "switch_on_needs_person"

// switchOnRuleHelp is the help line of the verbs that can switch on.
const switchOnRuleHelp = "Only a person in the web console switches an operation, a group or a\n" +
	"connector on. This command uses your token, so a call that would switch\n" +
	"something on is refused (switch_on_needs_person) and nothing is changed:\n" +
	"switch it on in the web console, or ask an Admin to do it there.\n" +
	"Switching off works here."

// switchOnRefusal returns the backplane's text when *body* is the
// switch-on refusal, so the CLI prints it as it is and not as a missing
// role.
func switchOnRefusal(body []byte) (string, bool) {
	var envelope struct {
		Detail string `json:"detail"`
	}
	if err := json.Unmarshal(body, &envelope); err != nil {
		return "", false
	}
	if !strings.HasPrefix(envelope.Detail, errCodeSwitchOnNeedsPerson+":") {
		return "", false
	}
	return envelope.Detail, true
}
