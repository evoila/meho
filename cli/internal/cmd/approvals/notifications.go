// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package approvals

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/spf13/cobra"
	"golang.org/x/term"

	"github.com/evoila/meho/cli/internal/api"
	"github.com/evoila/meho/cli/internal/output"
)

// WebhookURLEnvVar supplies the webhook address without putting it in argv.
const WebhookURLEnvVar = "MEHO_CHAT_WEBHOOK_URL"

const (
	maxChannelListPages     = 500
	maxWebhookURLStdinBytes = 4096
)

const notificationsHelp = "Manage the shared chat channels (Slack, Teams Workflows or " +
	"Mattermost) for the notice \"An approval waits\". You need the tenant_admin role; " +
	"a machine login cannot use these commands.\n\n" +
	"The webhook address is a secret: who has it can post to the channel. It is never a " +
	"flag. Set " + WebhookURLEnvVar + ", or MEHO asks for it (or reads one line from stdin). " +
	"MEHO never shows it again."

// notificationFlags are the flags every subcommand has.
type notificationFlags struct {
	jsonOut   bool
	backplane string
}

func (f *notificationFlags) add(cmd *cobra.Command) {
	cmd.SilenceUsage = true
	cmd.SilenceErrors = true
	cmd.Flags().BoolVar(&f.jsonOut, "json", false, "print JSON")
	cmd.Flags().StringVar(&f.backplane, "backplane", "", "backplane URL (defaults to the URL from `meho login`)")
}

func newNotificationsCmd() *cobra.Command {
	cmd := &cobra.Command{
		Use:          "notifications",
		Short:        "Manage the chat channels for approval notices (list / show / add / update / delete / test)",
		Long:         notificationsHelp,
		SilenceUsage: true,
	}
	cmd.AddCommand(newNotificationsListCmd(), newNotificationsShowCmd(), newNotificationsAddCmd(),
		newNotificationsUpdateCmd(), newNotificationsDeleteCmd(), newNotificationsTestCmd())
	return cmd
}

func newNotificationsListCmd() *cobra.Command {
	var f notificationFlags
	cmd := &cobra.Command{
		Use:   "list",
		Short: "List every chat channel of the tenant",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			url, client, err := runsClient(cmd, f.backplane, f.jsonOut)
			if err != nil {
				return err
			}
			items := []api.ChatopsChannelRead{}
			params := &api.ListChatopsChannelsApiV1ApprovalsChatopsChannelsGetParams{}
			seen := map[string]struct{}{"": {}}
			for page := 0; ; page++ {
				resp, err := client.ListChatopsChannelsApiV1ApprovalsChatopsChannelsGetWithResponse(cmd.Context(), params)
				if err != nil {
					return routeChannelError(cmd, url, err, f.jsonOut)
				}
				if resp.StatusCode() != http.StatusOK {
					return routeChannelError(cmd, url, &httpResponseError{resp.StatusCode(), resp.Body}, f.jsonOut)
				}
				if err := validateChannelListPage(resp.Body); err != nil {
					return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(err.Error()), f.jsonOut)
				}
				if resp.JSON200 == nil {
					return routeChannelError(cmd, url, &httpResponseError{resp.StatusCode(), resp.Body}, f.jsonOut)
				}
				items = append(items, resp.JSON200.Items...)
				next := resp.JSON200.NextCursor
				if next == nil {
					break
				}
				if _, dup := seen[*next]; dup || page+1 >= maxChannelListPages {
					return output.RenderError(cmd.ErrOrStderr(), output.Unexpected("the list of chat channels does not end"), f.jsonOut)
				}
				seen[*next] = struct{}{}
				params.Cursor = next
			}
			if f.jsonOut {
				return output.PrintJSON(cmd.OutOrStdout(), map[string]any{"items": items})
			}
			printChannels(cmd.OutOrStdout(), items)
			return nil
		},
	}
	f.add(cmd)
	return cmd
}

func newNotificationsShowCmd() *cobra.Command {
	var f notificationFlags
	return channelCmd(&f, "show <channel-id>", "Show one chat channel", "",
		func(cmd *cobra.Command, url string, client *api.AuthedClient, id uuid.UUID) error {
			resp, err := client.ShowChatopsChannelApiV1ApprovalsChatopsChannelsChannelIdGetWithResponse(cmd.Context(), id, nil)
			if err != nil {
				return routeChannelError(cmd, url, err, f.jsonOut)
			}
			return finishChannel(cmd, url, resp.JSON200, resp.StatusCode(), resp.Body, f.jsonOut)
		})
}

func newNotificationsAddCmd() *cobra.Command {
	var f notificationFlags
	var label, provider, minRisk string
	var disabled bool
	cmd := &cobra.Command{
		Use:   "add",
		Short: "Add a chat channel",
		Long:  "add checks the webhook address and saves the channel.\n\n" + notificationsHelp,
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			body := map[string]any{"label": label, "provider": provider, "enabled": !disabled}
			if minRisk != "" {
				body["min_risk_level"] = minRisk
			}
			payload, err := channelBody(cmd, &f, body, true)
			if err != nil {
				return err
			}
			url, client, err := runsClient(cmd, f.backplane, f.jsonOut)
			if err != nil {
				return err
			}
			resp, err := client.CreateChatopsChannelApiV1ApprovalsChatopsChannelsPostWithBodyWithResponse(cmd.Context(), nil, "application/json", payload)
			if err != nil {
				return routeChannelError(cmd, url, err, f.jsonOut)
			}
			return finishChannel(cmd, url, resp.JSON201, resp.StatusCode(), resp.Body, f.jsonOut)
		},
	}
	cmd.Flags().StringVar(&label, "label", "", "the name people see, unique in the tenant (required)")
	cmd.Flags().StringVar(&provider, "provider", "", "slack, teams_workflows or mattermost (required)")
	cmd.Flags().StringVar(&minRisk, "min-risk-level", "", "lowest risk level that causes a notice: safe, caution, dangerous or destructive (default: every level)")
	cmd.Flags().BoolVar(&disabled, "disabled", false, "save the channel turned off")
	_ = cmd.MarkFlagRequired("label")
	_ = cmd.MarkFlagRequired("provider")
	f.add(cmd)
	return cmd
}

func newNotificationsUpdateCmd() *cobra.Command {
	var f notificationFlags
	var label, minRisk string
	var enabled, newURL bool
	cmd := channelCmd(&f, "update <channel-id>", "Change a chat channel",
		"update changes only what you name. To change the product, delete the channel and add it again.",
		func(cmd *cobra.Command, url string, client *api.AuthedClient, id uuid.UUID) error {
			body := map[string]any{}
			if cmd.Flags().Changed("label") {
				body["label"] = label
			}
			if cmd.Flags().Changed("enabled") {
				body["enabled"] = enabled
			}
			if cmd.Flags().Changed("min-risk-level") {
				body["min_risk_level"] = minRisk
				if minRisk == "all" {
					body["min_risk_level"] = nil
				}
			}
			payload, err := channelBody(cmd, &f, body, newURL)
			if err != nil {
				return err
			}
			resp, err := client.UpdateChatopsChannelApiV1ApprovalsChatopsChannelsChannelIdPatchWithBodyWithResponse(cmd.Context(), id, nil, "application/json", payload)
			if err != nil {
				return routeChannelError(cmd, url, err, f.jsonOut)
			}
			return finishChannel(cmd, url, resp.JSON200, resp.StatusCode(), resp.Body, f.jsonOut)
		})
	cmd.Flags().StringVar(&label, "label", "", "the new name")
	cmd.Flags().StringVar(&minRisk, "min-risk-level", "", "safe, caution, dangerous, destructive, or all for every level")
	cmd.Flags().BoolVar(&enabled, "enabled", true, "turn the channel on, or off with --enabled=false")
	cmd.Flags().BoolVar(&newURL, "new-webhook-url", false, "replace the webhook address: from "+WebhookURLEnvVar+", or MEHO asks for it")
	return cmd
}

func newNotificationsDeleteCmd() *cobra.Command {
	var f notificationFlags
	var confirm bool
	cmd := channelCmd(&f, "delete <channel-id>", "Delete a chat channel and its saved webhook address",
		"delete asks you to type yes. --confirm skips the question.",
		func(cmd *cobra.Command, url string, client *api.AuthedClient, id uuid.UUID) error {
			if !confirm {
				fmt.Fprintf(cmd.ErrOrStderr(), "Server: %s\n", shownServer(url))
				if !askYes(bufio.NewReader(cmd.InOrStdin()), cmd.ErrOrStderr(), "Delete chat channel "+id.String()+"? Type yes: ") {
					return printChannelResult(cmd, id, "not deleted", f.jsonOut)
				}
			}
			resp, err := client.DeleteChatopsChannelApiV1ApprovalsChatopsChannelsChannelIdDeleteWithResponse(cmd.Context(), id, nil)
			if err != nil {
				return routeChannelError(cmd, url, err, f.jsonOut)
			}
			if resp.StatusCode() != http.StatusNoContent {
				return routeChannelError(cmd, url, &httpResponseError{resp.StatusCode(), resp.Body}, f.jsonOut)
			}
			return printChannelResult(cmd, id, "deleted", f.jsonOut)
		})
	cmd.Flags().BoolVar(&confirm, "confirm", false, "delete without asking")
	return cmd
}

func newNotificationsTestCmd() *cobra.Command {
	var f notificationFlags
	return channelCmd(&f, "test <channel-id>", "Send a fixed test message to a saved chat channel",
		"test works for a channel that is turned off too. You cannot choose the address or the text.",
		func(cmd *cobra.Command, url string, client *api.AuthedClient, id uuid.UUID) error {
			resp, err := client.SendChatopsChannelTestApiV1ApprovalsChatopsChannelsChannelIdTestPostWithResponse(cmd.Context(), id, nil)
			if err != nil {
				return routeChannelError(cmd, url, err, f.jsonOut)
			}
			if resp.StatusCode() != http.StatusOK {
				return routeChannelError(cmd, url, &httpResponseError{resp.StatusCode(), resp.Body}, f.jsonOut)
			}
			if err := validateChannelTestResponse(resp.Body, id); err != nil {
				return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(err.Error()), f.jsonOut)
			}
			if resp.JSON200 == nil || !resp.JSON200.Delivered {
				return routeChannelError(cmd, url, &httpResponseError{resp.StatusCode(), resp.Body}, f.jsonOut)
			}
			return printChannelResult(cmd, id, "test message delivered", f.jsonOut)
		})
}

// channelCmd builds a command for one saved channel.
func channelCmd(f *notificationFlags, use, short, long string,
	run func(*cobra.Command, string, *api.AuthedClient, uuid.UUID) error,
) *cobra.Command {
	cmd := &cobra.Command{
		Use:   use,
		Short: short,
		Long:  long,
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			id, err := uuid.Parse(args[0])
			if err != nil {
				// Not repeated: someone may paste the webhook address here.
				return output.RenderError(cmd.ErrOrStderr(), output.Unexpected("channel-id is not a valid UUID"), f.jsonOut)
			}
			url, client, err := runsClient(cmd, f.backplane, f.jsonOut)
			if err != nil {
				return err
			}
			return run(cmd, url, client, id)
		},
	}
	f.add(cmd)
	return cmd
}

func decodeSingleJSONObject(raw []byte) (map[string]json.RawMessage, bool) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	var obj map[string]json.RawMessage
	if err := dec.Decode(&obj); err != nil || obj == nil {
		return nil, false
	}
	var extra any
	if err := dec.Decode(&extra); !errors.Is(err, io.EOF) {
		return nil, false
	}
	return obj, true
}

func parseJSONString(raw json.RawMessage) (string, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '"' {
		return "", false
	}
	var s string
	if err := json.Unmarshal(trimmed, &s); err != nil {
		return "", false
	}
	return s, true
}

func isJSONBool(raw json.RawMessage) bool {
	trimmed := bytes.TrimSpace(raw)
	return bytes.Equal(trimmed, []byte("true")) || bytes.Equal(trimmed, []byte("false"))
}

func isJSONNull(raw json.RawMessage) bool {
	return bytes.Equal(bytes.TrimSpace(raw), []byte("null"))
}

// validateChannelObject checks that raw is a single JSON object containing
// every required ChatopsChannelRead field with the expected JSON type.
func validateChannelObject(raw json.RawMessage) error {
	const invalidMsg = "unexpected response for chat channel"
	obj, ok := decodeSingleJSONObject(raw)
	if !ok {
		return errors.New(invalidMsg)
	}
	idStr, ok := parseJSONString(obj["id"])
	if !ok {
		return errors.New(invalidMsg)
	}
	parsedID, err := uuid.Parse(idStr)
	if err != nil || parsedID == uuid.Nil {
		return errors.New(invalidMsg)
	}
	label, ok := parseJSONString(obj["label"])
	if !ok || strings.TrimSpace(label) == "" {
		return errors.New(invalidMsg)
	}
	provider, ok := parseJSONString(obj["provider"])
	if !ok || strings.TrimSpace(provider) == "" {
		return errors.New(invalidMsg)
	}
	if !isJSONBool(obj["enabled"]) {
		return errors.New(invalidMsg)
	}
	rawRisk, hasRisk := obj["min_risk_level"]
	if !hasRisk {
		return errors.New(invalidMsg)
	}
	if !isJSONNull(rawRisk) {
		risk, ok := parseJSONString(rawRisk)
		if !ok || strings.TrimSpace(risk) == "" {
			return errors.New(invalidMsg)
		}
	}
	for _, field := range []string{"created_at", "updated_at"} {
		ts, ok := parseJSONString(obj[field])
		if !ok {
			return errors.New(invalidMsg)
		}
		if _, err := time.Parse(time.RFC3339Nano, ts); err != nil {
			return errors.New(invalidMsg)
		}
	}
	return nil
}

// validateChannelTestResponse checks that an HTTP 200 test body is a single
// JSON object with the expected channel_id UUID and an explicit boolean delivered.
func validateChannelTestResponse(body []byte, expectedID uuid.UUID) error {
	const invalidMsg = "unexpected response for chat channel test"
	obj, ok := decodeSingleJSONObject(body)
	if !ok {
		return errors.New(invalidMsg)
	}
	idStr, ok := parseJSONString(obj["channel_id"])
	if !ok {
		return errors.New(invalidMsg)
	}
	parsedID, err := uuid.Parse(idStr)
	if err != nil || parsedID == uuid.Nil || parsedID != expectedID {
		return errors.New(invalidMsg)
	}
	if !isJSONBool(obj["delivered"]) {
		return errors.New(invalidMsg)
	}
	return nil
}

// validateChannelListPage checks that an HTTP 200 list body is a single JSON
// object with an "items" array of valid channels and an explicit "next_cursor"
// (string or null).
func validateChannelListPage(body []byte) error {
	const invalidMsg = "unexpected response for chat channels list"
	obj, ok := decodeSingleJSONObject(body)
	if !ok {
		return errors.New(invalidMsg)
	}
	rawItems, ok := obj["items"]
	if !ok {
		return errors.New(invalidMsg)
	}
	trimmedItems := bytes.TrimSpace(rawItems)
	if len(trimmedItems) == 0 || trimmedItems[0] != '[' {
		return errors.New(invalidMsg)
	}
	var items []json.RawMessage
	if err := json.Unmarshal(trimmedItems, &items); err != nil || items == nil {
		return errors.New(invalidMsg)
	}
	for _, item := range items {
		if err := validateChannelObject(item); err != nil {
			return errors.New(invalidMsg)
		}
	}
	rawNext, ok := obj["next_cursor"]
	if !ok {
		return errors.New(invalidMsg)
	}
	if !isJSONNull(rawNext) {
		if _, ok := parseJSONString(rawNext); !ok {
			return errors.New(invalidMsg)
		}
	}
	return nil
}

// channelBody adds the webhook address to body when withURL is set, and
// returns the encoded JSON body.
func channelBody(cmd *cobra.Command, f *notificationFlags, body map[string]any, withURL bool) (io.Reader, error) {
	fail := func(err error) (io.Reader, error) {
		return nil, output.RenderError(cmd.ErrOrStderr(), output.Unexpected(err.Error()), f.jsonOut)
	}
	if withURL {
		address, err := readWebhookURL(cmd)
		if err != nil {
			return fail(err)
		}
		body["webhook_url"] = address
	}
	if len(body) == 0 {
		return fail(errors.New("name at least one thing to change"))
	}
	payload, err := json.Marshal(body)
	if err != nil {
		return fail(errors.New("the request could not be encoded"))
	}
	return bytes.NewReader(payload), nil
}

// readWebhookURL reads the address from the environment, a hidden prompt or
// one line of stdin. It is never a flag and never in an error text.
func readWebhookURL(cmd *cobra.Command) (string, error) {
	address := os.Getenv(WebhookURLEnvVar)
	if address == "" {
		in := cmd.InOrStdin()
		if file, ok := in.(*os.File); ok && term.IsTerminal(int(file.Fd())) {
			fmt.Fprint(cmd.ErrOrStderr(), "Webhook address (not shown): ")
			raw, err := term.ReadPassword(int(file.Fd()))
			fmt.Fprintln(cmd.ErrOrStderr())
			if err != nil {
				return "", errors.New("the webhook address could not be read")
			}
			address = string(raw)
		} else {
			line, err := bufio.NewReader(io.LimitReader(in, maxWebhookURLStdinBytes+1)).ReadString('\n')
			if err != nil && !errors.Is(err, io.EOF) {
				return "", errors.New("the webhook address could not be read")
			}
			if len(line) > maxWebhookURLStdinBytes {
				return "", errors.New("the webhook address is too long")
			}
			address = line
		}
	}
	if address = strings.TrimSpace(address); address == "" {
		return "", errors.New("no webhook address: set " + WebhookURLEnvVar + " or send it on stdin")
	}
	return address, nil
}

// routeChannelError is routeRequestError with the right not-found text.
func routeChannelError(cmd *cobra.Command, url string, err error, jsonOut bool) error {
	var he *httpResponseError
	if errors.As(err, &he) && he.statusCode == http.StatusNotFound {
		return output.RenderError(cmd.ErrOrStderr(), output.Unexpected("chatops_channel_not_found"), jsonOut)
	}
	return routeRequestError(cmd, url, err, jsonOut)
}

func finishChannel(cmd *cobra.Command, url string, channel *api.ChatopsChannelRead, status int, body []byte, jsonOut bool) error {
	if channel == nil {
		return routeChannelError(cmd, url, &httpResponseError{status, body}, jsonOut)
	}
	if err := validateChannelObject(body); err != nil {
		return output.RenderError(cmd.ErrOrStderr(), output.Unexpected(err.Error()), jsonOut)
	}
	if jsonOut {
		return output.PrintJSON(cmd.OutOrStdout(), channel)
	}
	printChannels(cmd.OutOrStdout(), []api.ChatopsChannelRead{*channel})
	return nil
}

func printChannelResult(cmd *cobra.Command, id uuid.UUID, result string, jsonOut bool) error {
	if jsonOut {
		return output.PrintJSON(cmd.OutOrStdout(), map[string]string{"channel_id": id.String(), "result": result})
	}
	fmt.Fprintf(cmd.OutOrStdout(), "chat channel %s: %s\n", id, result)
	return nil
}

func printChannels(w io.Writer, channels []api.ChatopsChannelRead) {
	if len(channels) == 0 {
		fmt.Fprintln(w, "no chat channels")
		return
	}
	fmt.Fprintf(w, "%-36s  %-15s  %-5s  %-11s  %s\n", "ID", "PROVIDER", "STATE", "FROM RISK", "LABEL")
	for _, c := range channels {
		state, risk := "off", "all"
		if c.Enabled {
			state = "on"
		}
		if c.MinRiskLevel != nil {
			risk = string(*c.MinRiskLevel)
		}
		fmt.Fprintf(w, "%-36s  %-15s  %-5s  %-11s  %s\n", c.Id, output.SafeText(string(c.Provider)), state, output.SafeText(risk), output.SafeText(c.Label))
	}
}
