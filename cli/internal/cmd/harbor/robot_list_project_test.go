// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package harbor

import (
	"bytes"
	"encoding/json"
	"net/http"
	"reflect"
	"strings"
	"testing"
)

// listRobots runs `meho harbor robot list` with args. project and robots
// are the answers of harbor.project.info and harbor.robot.list. It
// returns the calls MEHO got.
func listRobots(t *testing.T, project, robots CallResult, args ...string) (calls []callRequestBody, stdout, stderr string, err error) {
	t.Helper()
	srv := mockBackplane(t, map[string]mockHandler{
		"POST /api/v1/operations/call": func(w http.ResponseWriter, r *http.Request) {
			var body callRequestBody
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Errorf("decode body: %v", err)
			}
			calls = append(calls, body)
			if body.OpID == "harbor.project.info" {
				writeJSON(t, w, 200, project)
				return
			}
			writeJSON(t, w, 200, robots)
		},
	})
	defer srv.Close()
	primeToken(t, srv.URL)
	cmd := newRobotListCmd()
	var out, errOut bytes.Buffer
	cmd.SetOut(&out)
	cmd.SetErr(&errOut)
	cmd.SetArgs(append(args, "--target", "prod-harbor", "--backplane", srv.URL))
	err = cmd.Execute()
	return calls, out.String(), errOut.String(), err
}

func okResult(raw string) CallResult {
	return CallResult{Status: "ok", Result: json.RawMessage(raw)}
}

func TestRobotListOfAProjectAsksByTheProjectID(t *testing.T) {
	calls, stdout, stderr, err := listRobots(t,
		okResult(`{"project_id":7,"name":"myproject","repo_count":3}`),
		okResult(`[{"id":42,"name":"robot$myproject+ci-push","disable":false,"expires_at":-1}]`),
		"--project", "myproject")
	if err != nil {
		t.Fatalf("list: %v\n%s", err, stderr)
	}
	if len(calls) != 2 || calls[0].OpID != "harbor.project.info" || calls[1].OpID != "harbor.robot.list" {
		t.Fatalf("calls: %+v", calls)
	}
	if !reflect.DeepEqual(calls[0].Params, map[string]any{"project_name": "myproject"}) ||
		!reflect.DeepEqual(calls[1].Params, map[string]any{"q": "Level=project,ProjectID=7"}) {
		t.Errorf("params: %v, %v", calls[0].Params, calls[1].Params)
	}
	if calls[0].Target["name"] != "prod-harbor" || !reflect.DeepEqual(calls[0].Target, calls[1].Target) {
		t.Errorf("the two calls must go to the same target: %v, %v", calls[0].Target, calls[1].Target)
	}
	if !strings.Contains(stdout, "42 ") || !strings.Contains(stdout, "robot$myproject+ci-push") {
		t.Errorf("stdout:\n%s", stdout)
	}
}

func TestRobotListWithoutAProjectSendsNoQuery(t *testing.T) {
	calls, _, _, err := listRobots(t, CallResult{}, okResult(`[]`))
	if err != nil || len(calls) != 1 || calls[0].OpID != "harbor.robot.list" || len(calls[0].Params) != 0 {
		t.Errorf("err %v, calls %+v", err, calls)
	}
}

// A project that cannot be read is an error. It never looks like a
// project without robots, and the robots are not asked for.
func TestRobotListStopsWhenTheProjectIsNotKnown(t *testing.T) {
	failed := func(status, extras string) CallResult {
		msg := "connector_error: HTTPStatusError"
		return CallResult{Status: status, Error: &msg, Extras: json.RawMessage(extras)}
	}
	cases := map[string]struct {
		project CallResult
		name    string
		want    string
	}{
		"no such project":      {failed("error", `{"http_status":404}`), "nope", `Harbor has no project named "nope"`},
		"no rights":            {failed("error", `{"http_status":403}`), "p", "connector_error"},
		"Harbor is down":       {failed("error", `{"http_status":502}`), "p", "connector_error"},
		"no extras":            {failed("error", `null`), "p", "connector_error"},
		"refused by MEHO":      {failed("denied", `{}`), "p", "status=denied"},
		"waits for approval":   {CallResult{Status: "awaiting_approval"}, "p", "status=awaiting_approval"},
		"a status not known":   {CallResult{Status: "odd"}, "p", "odd"},
		"no result":            {okResult(`null`), "p", "has no project id"},
		"no id":                {okResult(`{"name":"p"}`), "p", "has no project id"},
		"id of the wrong type": {okResult(`{"name":"p","project_id":"7"}`), "p", "has no project id"},
		"a list":               {okResult(`[]`), "p", "has no project id"},
		"digits read as an id": {okResult(`{"name":"other","project_id":7}`), "7", `answered with project "other", not "7"`},
	}
	for name, tc := range cases {
		for _, extra := range [][]string{nil, {"--json"}} {
			t.Run(name+strings.Join(extra, ""), func(t *testing.T) {
				calls, stdout, stderr, err := listRobots(t, tc.project, okResult(`[]`), append(extra, "--project", tc.name)...)
				if err == nil || len(calls) != 1 {
					t.Errorf("err %v, %d calls; want an error after one call", err, len(calls))
				}
				if strings.Contains(stdout, "robot accounts") {
					t.Errorf("the output looks like an empty list:\n%s", stdout)
				}
				if extra == nil && !strings.Contains(stdout+stderr, tc.want) {
					t.Errorf("output misses %q:\n%s%s", tc.want, stdout, stderr)
				}
			})
		}
	}
}

func TestRobotListRefusesAnEmptyProject(t *testing.T) {
	calls, _, stderr, err := listRobots(t, CallResult{}, okResult(`[]`), "--project", "")
	if err == nil || len(calls) != 0 || !strings.Contains(stderr, "--project is empty") {
		t.Errorf("err %v, %d calls, stderr %q", err, len(calls), stderr)
	}
}
