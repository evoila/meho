// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package harbor

import (
	"encoding/json"
	"fmt"
	"io"

	"github.com/spf13/cobra"

	"github.com/evoila/meho/cli/internal/backplane"
	"github.com/evoila/meho/cli/internal/output"
)

// newRobotCmd returns `meho harbor robot` with list / create / delete subcommands.
func newRobotCmd() *cobra.Command {
	cmd := &cobra.Command{
		Use:          "robot",
		Short:        "List, create, or delete Harbor robot accounts",
		SilenceUsage: true,
	}
	cmd.AddCommand(newRobotListCmd())
	cmd.AddCommand(newRobotCreateCmd())
	cmd.AddCommand(newRobotDeleteCmd())
	return cmd
}

func newRobotListCmd() *cobra.Command {
	var (
		projectName       string
		targetName        string
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "list",
		Short: "List Harbor robot accounts: system-level, or of one project with --project",
		Long: "list dispatches harbor.robot.list against connector_id=\"harbor-rest-2.x\"\n" +
			"and renders a table of robot ids, names, enabled status, and expiry.\n" +
			"Without --project it lists the system-level robots only. With\n" +
			"--project it lists the robots of that project: it first reads the\n" +
			"project by its name (harbor.project.info) to find the project's id.\n" +
			"Robot secrets are never returned by the list endpoint — they are only\n" +
			"available immediately after robot creation.\n" +
			"--json emits the full OperationResult envelope.",
		Example: "  meho harbor robot list --target prod-harbor\n" +
			"  meho harbor robot list --project myproject --target prod-harbor\n" +
			"  meho harbor robot list --target prod-harbor --json | jq '.result[].name'",
		Args:          cobra.NoArgs,
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, _ []string) error {
			if cmd.Flags().Changed("project") && projectName == "" {
				return output.RenderError(cmd.ErrOrStderr(), output.Usage(
					"--project is empty: name a project, or leave out --project to list the system-level robots"), jsonOut)
			}
			return runRobotList(cmd, projectName, targetName, jsonOut, backplaneOverride)
		},
	}
	cmd.Flags().StringVar(&projectName, "project", "", "list the robots of this Harbor project (default: the system-level robots)")
	cmd.Flags().StringVar(&targetName, "target", "", "Harbor target slug")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "emit the full OperationResult envelope as JSON")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL recorded by the most recent `meho login`)")
	return cmd
}

func runRobotList(cmd *cobra.Command, projectName, targetName string, jsonOut bool, backplaneOverride string) error {
	backplaneURL, err := backplane.Resolve(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), jsonOut)
	}
	var params map[string]any
	if projectName != "" {
		projectID, err := findProjectID(cmd, backplaneURL, projectName, targetName, jsonOut)
		if err != nil {
			return err
		}
		// Harbor lists the robots of a project only by the project's id.
		params = map[string]any{"q": fmt.Sprintf("Level=project,ProjectID=%d", projectID)}
	}
	r, err := conn.Call(cmd.Context(), backplaneURL, "harbor.robot.list", targetName, params)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, jsonOut)
	}
	return conn.Render(cmd, "harbor.robot.list", r, jsonOut, printRobotList)
}

// findProjectID reads a project by its name and returns its Harbor id.
// Every other answer is an error that is already printed, so a project
// that cannot be read never looks like a project without robots.
func findProjectID(cmd *cobra.Command, backplaneURL, projectName, targetName string, jsonOut bool) (int64, error) {
	const opID = "harbor.project.info"
	r, err := conn.Call(cmd.Context(), backplaneURL, opID, targetName, map[string]any{"project_name": projectName})
	if err != nil {
		return 0, renderRequestError(cmd, backplaneURL, err, jsonOut)
	}
	if r.Status != "ok" {
		var extras struct {
			HTTPStatus int `json:"http_status"`
		}
		_ = json.Unmarshal(r.Extras, &extras) // no extras: not a 404
		if r.Status == "error" && extras.HTTPStatus == 404 {
			return 0, output.RenderError(cmd.ErrOrStderr(), output.Usage(fmt.Sprintf(
				"Harbor has no project named %q. See the names with `meho harbor project list`.", projectName)), jsonOut)
		}
		if err := conn.Render(cmd, opID, r, jsonOut, nil); err != nil {
			return 0, err
		}
		// The read waits for approval: there is no list, so do not end OK.
		return 0, errOpError
	}
	var project struct {
		ID   int64  `json:"project_id"`
		Name string `json:"name"`
	}
	if err := json.Unmarshal(r.Result, &project); err != nil || project.ID <= 0 {
		return 0, output.RenderError(cmd.ErrOrStderr(), output.Unexpected(fmt.Sprintf(
			"the answer for project %q has no project id, so its robots cannot be listed", projectName)), jsonOut)
	}
	// Harbor reads a name of digits as a project id.
	if project.Name != projectName {
		return 0, output.RenderError(cmd.ErrOrStderr(), output.Unexpected(fmt.Sprintf(
			"Harbor answered with project %q, not %q, so no robots were listed", project.Name, projectName)), jsonOut)
	}
	return project.ID, nil
}

func printRobotList(w io.Writer, r *CallResult) {
	fmt.Fprintf(w, "%s harbor.robot.list — status=%s (%.0fms)\n", ConnectorID, r.Status, r.DurationMs)
	if r.Status != "ok" {
		printErrorTrailer(w, r)
		return
	}
	items, err := decodeHarborList(r.Result)
	if err != nil {
		fallbackResultRender(w, r)
		return
	}
	if len(items) == 0 {
		fmt.Fprintf(w, "  (0 robot accounts)\n")
		return
	}
	fmt.Fprintf(w, "%-6s %-50s %-8s %s\n", "id", "name", "enabled", "expires_at")
	for _, robot := range items {
		id := int64(0)
		if v, ok := robot["id"].(float64); ok {
			id = int64(v)
		}
		name, _ := robot["name"].(string)
		disabled, _ := robot["disable"].(bool)
		enabled := "true"
		if disabled {
			enabled = "false"
		}
		expiresAt := ""
		if v, ok := robot["expires_at"].(float64); ok {
			if int64(v) == -1 {
				expiresAt = "never"
			} else {
				expiresAt = fmt.Sprintf("%d", int64(v))
			}
		}
		fmt.Fprintf(w, "%-6d %-50s %-8s %s\n",
			id, truncate(name, 50), truncate(enabled, 8), expiresAt)
	}
}

func newRobotCreateCmd() *cobra.Command {
	var (
		robotName         string
		projectName       string
		duration          int
		vaultTarget       string
		targetName        string
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "create",
		Short: "Create a project-scoped robot account in Harbor",
		Long: "create dispatches harbor.robot.create against connector_id=\"harbor-rest-2.x\".\n" +
			"MEHO writes the new robot secret to the Vault place in --vault-target\n" +
			"(vault:<path>#<field>) and shows the place, never the secret.\n\n" +
			"--json emits the full OperationResult envelope.",
		Example: "  meho harbor robot create --name ci-push --project myproject --duration 90 \\\n" +
			"    --vault-target 'vault:tenants/<tenant_id>/ci/harbor#secret' --target prod-harbor",
		Args:          cobra.NoArgs,
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runRobotCreate(cmd, robotName, projectName, duration, vaultTarget, targetName, jsonOut, backplaneOverride)
		},
	}
	cmd.Flags().StringVar(&robotName, "name", "", "robot account name (alphanumeric, hyphens, underscores)")
	cmd.Flags().StringVar(&projectName, "project", "", "Harbor project to scope the robot to")
	cmd.Flags().IntVar(&duration, "duration", -1, "validity in days (-1 = never expires)")
	cmd.Flags().StringVar(&vaultTarget, "vault-target", "", "Vault place for the new secret, as vault:<path>#<field>")
	cmd.Flags().StringVar(&targetName, "target", "", "Harbor target slug")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "emit the full OperationResult envelope as JSON")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL recorded by the most recent `meho login`)")
	_ = cmd.MarkFlagRequired("name")
	_ = cmd.MarkFlagRequired("project")
	_ = cmd.MarkFlagRequired("vault-target")
	return cmd
}

func runRobotCreate(cmd *cobra.Command, robotName, projectName string, duration int, vaultTarget, targetName string, jsonOut bool, backplaneOverride string) error {
	backplaneURL, err := backplane.Resolve(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), jsonOut)
	}
	params := map[string]any{
		"name":         robotName,
		"project":      projectName,
		"duration":     duration,
		"vault_target": vaultTarget,
	}
	r, err := conn.Call(cmd.Context(), backplaneURL, "harbor.robot.create", targetName, params)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, jsonOut)
	}
	return conn.Render(cmd, "harbor.robot.create", r, jsonOut, printRobotCreate)
}

func printRobotCreate(w io.Writer, r *CallResult) {
	fmt.Fprintf(w, "%s harbor.robot.create — status=%s (%.0fms)\n", ConnectorID, r.Status, r.DurationMs)
	if r.Status != "ok" {
		printErrorTrailer(w, r)
		return
	}
	if len(r.Result) == 0 || string(r.Result) == "null" {
		return
	}
	var robot struct {
		ID       int    `json:"id"`
		Name     string `json:"name"`
		StoredTo struct {
			Mount string `json:"mount"`
			Path  string `json:"path"`
			Field string `json:"field"`
		} `json:"stored_to"`
	}
	if err := jsonUnmarshalStrict(r.Result, &robot); err != nil || robot.Name == "" {
		fallbackResultRender(w, r)
		return
	}
	fmt.Fprintf(w, "  id:        %d\n", robot.ID)
	fmt.Fprintf(w, "  name:      %s\n", robot.Name)
	fmt.Fprintf(w, "  stored to: %s/%s#%s\n", robot.StoredTo.Mount, robot.StoredTo.Path, robot.StoredTo.Field)
}

func newRobotDeleteCmd() *cobra.Command {
	var (
		projectName       string
		robotID           int
		targetName        string
		jsonOut           bool
		backplaneOverride string
	)
	cmd := &cobra.Command{
		Use:   "delete",
		Short: "Delete a project-scoped robot account from Harbor (waits for approval)",
		Long: "delete dispatches harbor.robot.delete against connector_id=\"harbor-rest-2.x\".\n" +
			"Requires the numeric --id returned by harbor robot create.\n" +
			"This operation is irreversible.\n\n" +
			"harbor.robot.delete is on the destructive risk level. So the command\n" +
			"first previews the delete, then sends it with the preview_hash. The\n" +
			"request then waits for approval (status=awaiting_approval).\n" +
			"Approving it runs the delete. If the preview fails,\n" +
			"the command stops and shows why; nothing is sent.\n\n" +
			"--json emits the full OperationResult envelope.",
		Example: "  meho harbor robot delete --project myproject --id 42 --target prod-harbor\n" +
			"  meho harbor robot delete --project myproject --id 42 --target prod-harbor --json",
		Args:          cobra.NoArgs,
		SilenceUsage:  true,
		SilenceErrors: true,
		RunE: func(cmd *cobra.Command, _ []string) error {
			return runRobotDelete(cmd, projectName, robotID, targetName, jsonOut, backplaneOverride)
		},
	}
	cmd.Flags().StringVar(&projectName, "project", "", "Harbor project that scopes the robot account")
	cmd.Flags().IntVar(&robotID, "id", 0, "numeric robot account ID")
	cmd.Flags().StringVar(&targetName, "target", "", "Harbor target slug")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "emit the full OperationResult envelope as JSON")
	cmd.Flags().StringVar(&backplaneOverride, "backplane", "",
		"backplane URL (defaults to the URL recorded by the most recent `meho login`)")
	_ = cmd.MarkFlagRequired("project")
	_ = cmd.MarkFlagRequired("id")
	return cmd
}

func runRobotDelete(cmd *cobra.Command, projectName string, robotID int, targetName string, jsonOut bool, backplaneOverride string) error {
	backplaneURL, err := backplane.Resolve(backplaneOverride)
	if err != nil {
		return output.RenderError(cmd.ErrOrStderr(), backplane.ClassifyError(err), jsonOut)
	}
	params := map[string]any{
		"project": projectName,
		"id":      robotID,
	}
	r, p, err := conn.PreviewAndCall(cmd.Context(), backplaneURL, "harbor.robot.delete", targetName, params)
	if err != nil {
		return renderRequestError(cmd, backplaneURL, err, jsonOut)
	}
	if r == nil {
		return conn.RenderPreviewFailure(cmd, "harbor.robot.delete", p, jsonOut)
	}
	return conn.Render(cmd, "harbor.robot.delete", r, jsonOut, printRobotDelete)
}

func printRobotDelete(w io.Writer, r *CallResult) {
	fmt.Fprintf(w, "%s harbor.robot.delete — status=%s (%.0fms)\n", ConnectorID, r.Status, r.DurationMs)
	if r.Status != "ok" {
		printErrorTrailer(w, r)
		return
	}
	if len(r.Result) == 0 || string(r.Result) == "null" {
		return
	}
	var result struct {
		ID      int  `json:"id"`
		Deleted bool `json:"deleted"`
	}
	if err := jsonUnmarshalStrict(r.Result, &result); err != nil {
		fallbackResultRender(w, r)
		return
	}
	fmt.Fprintf(w, "  id:      %d\n", result.ID)
	fmt.Fprintf(w, "  deleted: %v\n", result.Deleted)
}
