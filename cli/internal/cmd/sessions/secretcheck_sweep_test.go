// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package sessions

import (
	"crypto/rand"
	"fmt"
	"math/big"
	"regexp"
	"strings"
	"testing"
)

// The vendor token patterns of v0.48.0, kept here as fixed text: the
// pattern of the server (the stored result of a call) and the two patterns
// of the CLI. The check of this head must hide every made-up value that one
// of them hides. backend/tests/test_secret_shapes_sweep.py runs the same
// sweep for the places of the server.
var (
	oldServerToken = regexp.MustCompile(`(?:` +
		`gh[pousr]_[A-Za-z0-9]{36,255}` +
		`|github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}` +
		`|(?:AKIA|ASIA)[A-Z0-9]{16}` +
		`|(?:xoxe\.)?xox[a-z]-[0-9]{1,20}(?:-[0-9]{1,20}){0,3}-[A-Za-z0-9]{20,255}` +
		`|xoxd-(?:[A-Za-z0-9]|%[0-9A-Fa-f][0-9A-Fa-f]){40,1000}` +
		`|[rs]k_live_[A-Za-z0-9]{24,255}` +
		`)`)
	oldCLIToken = []*regexp.Regexp{
		regexp.MustCompile(`\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})`),
		regexp.MustCompile(`\b(?:AKIA|ASIA)[0-9A-Z]{16}\b`),
	}
)

const (
	sweepAlnum  = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
	sweepDigits = "0123456789"
	sweepUpper  = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
)

func sweepWord(t *testing.T, length int, alphabet string) string {
	t.Helper()
	var b strings.Builder
	for range length {
		n, err := rand.Int(rand.Reader, big.NewInt(int64(len(alphabet))))
		if err != nil {
			t.Fatal(err)
		}
		b.WriteByte(alphabet[n.Int64()])
	}
	return b.String()
}

func sweepCookie(t *testing.T, units int, percent bool) string {
	parts := make([]string, units)
	for i := range parts {
		parts[i] = sweepWord(t, 1, sweepAlnum)
		if percent && i%7 == 0 {
			parts[i] = "%2F"
		}
	}
	return "xoxd-" + strings.Join(parts, "")
}

// sweepValues makes the values of the sweep, one for each point of each
// dimension, as the Python sweep does.
func sweepValues(t *testing.T) []string {
	w := func(n int) string { return sweepWord(t, n, sweepAlnum) }
	d := func(n int) string { return sweepWord(t, n, sweepDigits) }
	var values []string
	for letter := 'a'; letter <= 'z'; letter++ {
		for team := 1; team <= 21; team++ {
			values = append(values, fmt.Sprintf("xox%c-%s-%s", letter, d(team), w(20)))
		}
		values = append(values,
			fmt.Sprintf("xoxe.xox%c-1-%s", letter, w(20)),
			fmt.Sprintf("xox%c-%s-%s-%s-%s-%s", letter, d(12), d(12), d(13), d(2), w(20)))
	}
	for _, team := range []int{7, 8, 14, 15} {
		for _, tail := range []int{17, 18, 19, 26, 27} {
			values = append(values, "xoxb-"+d(team)+"-"+w(tail))
		}
	}
	for _, units := range []int{39, 40, 41, 400, 801, 1000, 1001} {
		values = append(values, sweepCookie(t, units, false), sweepCookie(t, units, true))
	}
	for _, prefix := range []string{"ghp_", "gho_", "ghu_", "ghs_", "ghr_", "glpat-", "sk_live_", "rk_live_"} {
		for _, length := range []int{19, 20, 23, 24, 35, 36, 255, 256, 300} {
			values = append(values, prefix+w(length))
		}
	}
	values = append(values,
		"github_pat_"+w(22)+"_"+w(59), "github_pat_"+w(30), "github_pat_"+w(22)+"_"+w(60),
		"github_"+"pat_"+"expiry_notification_days")
	for _, prefix := range []string{"AKIA", "ASIA"} {
		for _, length := range []int{15, 16, 17} {
			values = append(values, prefix+sweepWord(t, length, sweepUpper))
		}
	}
	return values
}

func oldCLIHides(sentence, value string) bool {
	if spans := tokenSpans(oldServerToken, sentence); len(spans) > 0 {
		return true
	}
	for _, re := range oldCLIToken {
		if !strings.Contains(re.ReplaceAllString(sentence, "[REDACTED]"), value) {
			return true
		}
	}
	return false
}

func TestTheCheckHidesEveryVendorTokenThatV048Hid(t *testing.T) {
	for _, value := range sweepValues(t) {
		sentence := "the run on Monday used " + value + " at noon\n"
		if !oldCLIHides(sentence, value) {
			continue
		}
		if got := string(checkFile([]byte(sentence)).Content); strings.Contains(got, value) {
			t.Errorf("not hidden: %s (%d characters)", value[:8], len(value))
		}
	}
}

// A session that the CLI of v0.48.0 started goes on with this CLI. The
// lines that the earlier CLI sent keep their bytes, so the server finds no
// conflict and adds only the new line.
func TestCheckKeepsTheBytesThatTheEarlierCLISent(t *testing.T) {
	sent := "first ghp_" + strings.Repeat("Ab12", 9) + "\n" +
		"second AKIA" + "ABCDEFGHIJKLMNOP" + "\n" +
		"third github_" + "pat_" + "expiry_notification_days\n"
	// What the CLI of v0.48.0 sent for these lines.
	before := "first [REDACTED:github_token]\n" +
		"second [REDACTED:aws_access_key]\n" +
		"third [REDACTED:github_token]\n"
	grown := sent + "fourth gl" + "pat-" + strings.Repeat("Cd34", 5) + "\n"
	got := checkFile([]byte(grown))
	want := before + "fourth [REDACTED:vendor_token]\n"
	if string(got.Content) != want || len(got.Unsure) != 0 {
		t.Fatalf("got %q, unsure %v", got.Content, got.Unsure)
	}
}

// earlierCLICheck checks data with the rules of the CLI of v0.48.0: the
// rules of this CLI without vendor_token.
func earlierCLICheck(t *testing.T, data []byte) []byte {
	t.Helper()
	saved := knownSecretPatterns
	defer func() { knownSecretPatterns = saved }()
	var earlier []secretPattern
	for _, p := range saved {
		if p.name != "vendor_token" {
			earlier = append(earlier, p)
		}
	}
	knownSecretPatterns = earlier
	return checkFile(data).Content
}

// A value after a secret-like label, which the earlier CLI hid by its
// label rule, keeps its bytes with this CLI. So a session that the earlier
// CLI sent grows only at the end, and the server's upload plan finds no
// conflict.
func TestALineThatTheEarlierCLIHidKeepsItsBytes(t *testing.T) {
	w := func(n int) string { return sweepWord(t, n, sweepAlnum) }
	d := func(n int) string { return sweepWord(t, n, sweepDigits) }
	values := []string{
		"glpat-" + w(20),
		"ghp_" + w(20),
		"ghp_" + w(30),
		"sk_live_" + w(24),
		"rk_live_" + w(99),
		"xoxb-" + d(11) + "-" + w(24),
		"xoxp-" + d(4) + "-" + w(24),
		"xoxe-1-" + w(140),
		"xoxe.xoxp-1-" + w(140),
		sweepCookie(t, 60, false),
		sweepCookie(t, 60, true),
		"xoxb-" + d(8) + "-" + w(19),
	}
	places := []func(string) string{
		func(v string) string { return "export GITHUB_TOKEN=" + v + "\n" },
		func(v string) string { return "token: " + v + "\n" },
		func(v string) string { return "api_key=" + v + "\n" },
		func(v string) string { return `{"type":"tool","text":"GITHUB_TOKEN=` + v + ` ok"}` + "\n" },
	}
	for i, value := range values {
		for j, place := range places {
			line := place(value)
			earlier := earlierCLICheck(t, []byte(line))
			if strings.Contains(string(earlier), value) {
				t.Fatalf("value %d, place %d: the earlier CLI did not hide it", i, j)
			}
			now := checkFile([]byte(line))
			if string(now.Content) != string(earlier) {
				t.Errorf("value %d, place %d: got %q, the earlier CLI sent %q", i, j, now.Content, earlier)
				continue
			}
			grown := checkFile([]byte(line + "one more line\n"))
			if !strings.HasPrefix(string(grown.Content), string(earlier)) || len(grown.Unsure) != 0 {
				t.Errorf("value %d, place %d: the grown file does not start with the sent bytes", i, j)
			}
		}
	}
}
