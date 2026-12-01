// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package sessions

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"
)

// All values here are made up. The key marks are built from parts, so
// the secret scanners of the repo do not take the fixtures for keys.
const (
	keyKind  = "PRIVATE " + "KEY-----"
	keyBegin = "-----BEGIN " + keyKind
	keyEnd   = "-----END " + keyKind
)

func TestCheckReplacesKnownSecretsInText(t *testing.T) {
	cases := map[string]string{
		"authorization_header": "Authorization: Basic bWFkZTp1cA==",
		"bearer_token":         "use Bearer madeUpOpaque123 now",
		"jwt":                  "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.c2lnbmF0dXJlMTIz",
		"url_secret":           "https://alice:madeUpPass@example.com/x",
		"api_key":              "DB_PASSWORD=madeUpPassword1",
		"github_token":         "ghp_" + strings.Repeat("Ab12", 9),
		"aws_access_key":       "AKIA" + "ABCDEFGHIJKLMNOP",
		"vendor_token":         "gl" + "pat-" + strings.Repeat("Ab12", 5),
		"pem_private_key":      keyBegin + "abc" + keyEnd,
	}
	for name, text := range cases {
		got := checkFile([]byte(text + "\n"))
		if !strings.Contains(string(got.Content), "[REDACTED:"+name+"]") || got.Redactions == 0 {
			t.Errorf("%s: got %q", name, got.Content)
		}
		if len(got.Unsure) != 0 {
			t.Errorf("%s: unsure %v", name, got.Unsure)
		}
	}
}

func TestCheckKeepsTheSafePartOfAURL(t *testing.T) {
	got := string(checkFile([]byte("get https://example.com/f?X-Amz-Signature=abc123&expires=60\n")).Content)
	if !strings.Contains(got, "example.com/f?X-Amz-Signature=[REDACTED:url_secret]&expires=60") {
		t.Fatalf("got %q", got)
	}
}

func TestCheckLeavesNormalTextAndAMarker(t *testing.T) {
	for _, text := range []string{
		"restart vm web-01 on host 10.0.0.1\n",
		"password: [REDACTED:api_key]\n",
		`{"type":"user","message":"hello"}` + "\n",
	} {
		got := checkFile([]byte(text))
		if string(got.Content) != text || got.Redactions != 0 || len(got.Unsure) != 0 {
			t.Errorf("%q changed: %q %v", text, got.Content, got.Unsure)
		}
	}
}

func TestCheckKeepsJSONLinesValid(t *testing.T) {
	line := `{"b":1,"msg":"token=madeUpTokenValue1 \"q\" <x>","n":1.50}` + "\n"
	got := checkFile([]byte(line))
	var parsed map[string]any
	if err := json.Unmarshal(got.Content, &parsed); err != nil {
		t.Fatalf("not JSON: %v; %q", err, got.Content)
	}
	if !strings.Contains(parsed["msg"].(string), "[REDACTED:api_key]") {
		t.Fatalf("msg = %q", parsed["msg"])
	}
	if !strings.Contains(string(got.Content), `"n":1.50`) || !strings.Contains(string(got.Content), "<x>") {
		t.Fatalf("numbers or text changed: %q", got.Content)
	}
}

func TestCheckIsNotSure(t *testing.T) {
	cases := map[string]string{
		reasonPossible:     `{"input":{"api_key":"madeup1"}}` + "\n",
		reasonOpenKeyBlock: "-----BEGIN RSA " + keyKind + "\nmadeup\n",
	}
	for reason, text := range cases {
		got := checkFile([]byte(text))
		if len(got.Unsure) != 1 || got.Unsure[0] != reason {
			t.Errorf("%q: unsure = %v", text, got.Unsure)
		}
	}
	got := checkFile([]byte{0xff, 0xfe, 'a'})
	if len(got.Unsure) != 1 || got.Unsure[0] != reasonNotUTF8 {
		t.Fatalf("not UTF-8: %v", got.Unsure)
	}
	// A variable or a placeholder is no value.
	if got := checkFile([]byte(`{"password":"${DB_PASS}","token":"<token>"}` + "\n")); len(got.Unsure) != 0 {
		t.Fatalf("placeholders: %v", got.Unsure)
	}
}

func TestCheckRemovesAPrivateKeyOverManyLines(t *testing.T) {
	text := "before\n-----BEGIN OPENSSH " + keyKind + "\nmadeupline1\nmadeupline2\n" +
		"-----END OPENSSH " + keyKind + "\nafter\n"
	got := checkFile([]byte(text))
	want := "before\n" + keyMarker + "\nafter\n"
	if string(got.Content) != want || len(got.Unsure) != 0 {
		t.Fatalf("got %q, unsure %v", got.Content, got.Unsure)
	}
}

func TestCheckRemovesAKeyWithTwoSpacesInItsLabel(t *testing.T) {
	text := "before\n-----BEGIN RSA  " + keyKind + "\nmadeupline1\nmadeupline2\n" +
		"-----END RSA  " + keyKind + "\nafter\n"
	got := checkFile([]byte(text))
	want := "before\n" + keyMarker + "\nafter\n"
	if string(got.Content) != want || len(got.Unsure) != 0 {
		t.Fatalf("got %q, unsure %v", got.Content, got.Unsure)
	}
	// An open session: the END line comes in a later push. Until then the
	// session is held back, and no line of the key is in the checked file.
	open := checkFile([]byte("before\n-----BEGIN RSA  " + keyKind + "\nmadeupline1\n"))
	if strings.Contains(string(open.Content), "madeupline1") {
		t.Fatalf("the key body is in %q", open.Content)
	}
	if len(open.Unsure) != 1 || open.Unsure[0] != reasonOpenKeyBlock {
		t.Fatalf("unsure = %v", open.Unsure)
	}
}

func TestCheckGrowsOnlyAtTheEnd(t *testing.T) {
	// An open session grows at the end. The checked file must grow at the
	// end too, so the server can add the new tail.
	first := `{"msg":"Bearer madeUpOpaque123"}` + "\n" + "plain text\n" +
		keyBegin + "\nmadeup\n" + keyEnd + "\n"
	grown := first + `{"msg":"token=madeUpTokenValue2"}` + "\nmore\n"
	a := checkFile([]byte(first))
	b := checkFile([]byte(grown))
	if !strings.HasPrefix(string(b.Content), string(a.Content)) {
		t.Fatalf("%q is no prefix of %q", a.Content, b.Content)
	}
}

func TestCheckReplacesBINDKeySecrets(t *testing.T) {
	cases := []string{
		`key "rndc-key" { algorithm hmac-sha256; secret "bWFkZVVwU2VjcmV0VmFsdWU=" ; };`,
		`options { cookie-secret "0123456789abcdef0123456789abcdef"; };`,
		`secret /* the key */ bWFkZVVwU2VjcmV0VmFsdWU=;`,
		`# secret "bWFkZVVwU2VjcmV0VmFsdWU=";`,
	}
	for _, text := range cases {
		got := checkFile([]byte(text + "\n"))
		if strings.Contains(string(got.Content), "bWFkZVVwU2VjcmV0VmFsdWU=") ||
			strings.Contains(string(got.Content), "0123456789abcdef0123456789abcdef") ||
			!strings.Contains(string(got.Content), "[REDACTED:bind_key_secret]") || len(got.Unsure) != 0 {
			t.Errorf("%q: got %q, unsure %v", text, got.Content, got.Unsure)
		}
	}
	// The keyword in a string and plain prose are left alone.
	for _, text := range []string{
		`key "transfer-secret" { algorithm hmac-sha256; };`,
		"the secret is in the vault",
	} {
		got := checkFile([]byte(text + "\n"))
		if string(got.Content) != text+"\n" || len(got.Unsure) != 0 {
			t.Errorf("%q changed: %q, unsure %v", text, got.Content, got.Unsure)
		}
	}
}

func TestCheckHoldsBackABINDSecretOverTwoLines(t *testing.T) {
	got := checkFile([]byte("secret \"bWFkZVVw\n  U2VjcmV0VmFsdWU=\";\n"))
	if !slices.Contains(got.Unsure, reasonPossible) {
		t.Fatalf("unsure = %v", got.Unsure)
	}
}

func TestCheckHoldsBackABINDSecretThatRunsOverLines(t *testing.T) {
	for _, text := range []string{
		"secret /* key */ \"bWFkZVVw\nU2VjcmV0VmFsdWU=\";\n",
		"secret\n  \"bWFkZVVwU2VjcmV0VmFsdWU=\";\n",
		"secret // the key\n  \"bWFkZVVwU2VjcmV0VmFsdWU=\";\n",
		"cookie-secret\n  0123456789abcdef0123;\n",
	} {
		got := checkFile([]byte(text))
		if !slices.Contains(got.Unsure, reasonBindLines) {
			t.Errorf("%q: unsure = %v", text, got.Unsure)
		}
	}
}

func TestCheckHoldsBackAnUnfinishedBINDSecret(t *testing.T) {
	// The closing quote is not there yet, so the finder cannot see the value.
	cases := map[string]string{
		"secret \"bWFkZVVwU2VjcmV0VmFsdWU=\n":                    reasonPossible,
		"secret /* key */ \"bWFkZVVwU2VjcmV0VmFsdWU=\n":          reasonPossible,
		"secret /* a */ /* b */\"bWFkZVVwU2VjcmV0VmFsdWU=\n":     reasonPossible,
		"# cookie-secret /* key */ \"bWFkZVVwU2VjcmV0VmFsdWU=\n": reasonPossible,
		"secret\n\"bWFkZVVwU2VjcmV0VmFsdWU=\n":                   reasonBindLines,
		"secret // the key\n\"bWFkZVVwU2VjcmV0VmFsdWU=\n":        reasonBindLines,
		"secret /* the\nkey */ \"bWFkZVVwU2VjcmV0VmFsdWU=\n":     reasonBindLines,
	}
	for text, reason := range cases {
		got := checkFile([]byte(text))
		if !slices.Contains(got.Unsure, reason) {
			t.Errorf("%q: unsure = %v", text, got.Unsure)
		}
	}
	// A comment that hides the quote, or a closed value, is no open value.
	for _, text := range []string{
		"secret # \"not a value\n",
		"secret /* key */ \"bWFkZVVwU2VjcmV0VmFsdWU=\";\n",
	} {
		if got := checkFile([]byte(text)); len(got.Unsure) != 0 {
			t.Errorf("%q: unsure = %v", text, got.Unsure)
		}
	}
}

func TestCheckIsSureAboutABINDSecretOnOneLine(t *testing.T) {
	text := "key \"k\" {\n  secret /* key */ \"bWFkZVVwU2VjcmV0VmFsdWU=\";\n};\nthe secret is rotated\n"
	got := checkFile([]byte(text))
	if len(got.Unsure) != 0 || strings.Contains(string(got.Content), "bWFkZVVw") {
		t.Fatalf("content %q, unsure %v", got.Content, got.Unsure)
	}
}

func TestCheckReplacesEverySecretPartOfAURL(t *testing.T) {
	cases := map[string]string{
		"https://madeUpToken99@example.com/repo.git":                            "madeUpToken99",
		"https://example.com/f?%74oken=madeUpValue42":                           "madeUpValue42",
		"https://example.com/f?accessToken=madeUpValue43":                       "madeUpValue43",
		"https://example.com/f?a=1&amp;sig=madeUpValue44":                       "madeUpValue44",
		"see 'https://example.com/a?sig=madeUpValue45','https://example.com/b'": "madeUpValue45",
	}
	for text, secret := range cases {
		got := checkFile([]byte(text + "\n"))
		if strings.Contains(string(got.Content), secret) || !strings.Contains(string(got.Content), "[REDACTED:url_secret]") {
			t.Errorf("%q: got %q", text, got.Content)
		}
		if !strings.Contains(string(got.Content), "example.com/") {
			t.Errorf("%q: the host is gone: %q", text, got.Content)
		}
	}
	// A link with no secret part, and a scheme glued to a word, stay.
	for _, text := range []string{"https://example.com/f?expires=60", "xhttps://a:b"} {
		if got := checkFile([]byte(text + "\n")); string(got.Content) != text+"\n" {
			t.Errorf("%q changed: %q", text, got.Content)
		}
	}
}

func TestCheckReplacesAWholeBINDKeyThatEndsInPadding(t *testing.T) {
	// The same made-up rows as the BIND key rows of
	// backend/tests/test_secret_shapes_table.py: valid base64 keys that hold
	// a secret word ("key", "pWD") and end in "=" or "==".
	values := []string{"keyQDwKWoxbmpQATtEAJLTNHxkU=", "pWDqDwKWoxbmpQATtEAJLg=="}
	algorithms := []string{"hmac-md5", "hmac-sha1", "hmac-sha224", "hmac-sha256", "hmac-sha384", "hmac-sha512"}
	for _, algorithm := range algorithms {
		for _, value := range values {
			head := `key "rndc-key" { algorithm ` + algorithm + `; secret `
			got := checkFile([]byte(head + `"` + value + `"; };` + "\n"))
			want := head + "[REDACTED:bind_key_secret]; };\n"
			if string(got.Content) != want || len(got.Unsure) != 0 {
				t.Errorf("%s %q: got %q, unsure %v", algorithm, value, got.Content, got.Unsure)
			}
		}
	}
}

func TestCheckIsNotSureAboutMoreSecretNames(t *testing.T) {
	for _, key := range []string{
		"cookie", "session_cookie", "DB_PW", "admin-pw", "ADMINPW", "otp", "totp", "pin",
		"read_community", "rocommunity", "rw-community", "preshared", "psk",
		"PGPASSWORD", "SQLCMDPASSWORD", "REDISCLI_AUTH",
		"key_pin", "ssh_key_pin", "secret_key_pin", "shared_key_pin", "auth_key_pin",
		"signing_key_pin", "hmac_key_pin", "private_key_pin",
		"private_key_cert_pin", "apikey_tls_pin", "password_ca_pin",
	} {
		got := checkFile([]byte(`{"` + key + `":"madeup1"}` + "\n"))
		if len(got.Unsure) != 1 || got.Unsure[0] != reasonPossible {
			t.Errorf("%q: unsure = %v", key, got.Unsure)
		}
	}
	for _, key := range []string{
		"pinned", "opinion", "cookie_policy", "pw_length", "otp_enabled", "community", "pgpassfile",
		"tls_ca_pin", "cert_pin", "ca_pin", "spki_pin", "public_key_pin", "pubkey_pin",
	} {
		if got := checkFile([]byte(`{"` + key + `":"madeup1"}` + "\n")); len(got.Unsure) != 0 {
			t.Errorf("%q: unsure = %v", key, got.Unsure)
		}
	}
	if got := checkFile([]byte("pw: madeup12\n")); len(got.Unsure) != 1 {
		t.Errorf("pw label: unsure = %v", got.Unsure)
	}
}

// bindEchoKeys are the made-up keys of the echo rows of
// backend/tests/test_secret_shapes_table.py: a 32-byte key that holds
// "Pwd", a 16-byte key that holds "key", and a 32-byte key with no such word.
var bindEchoKeys = []string{
	"xQzmPwdTqrLkavNbusYzbaHcgeFgjJoauWiwpDqRtcA=",
	"aBcmkeyTqrLkVvNbusYzTg==",
	"aBcmRxtLzQkavNbusYzbaHcgeFgjJoauWiwpDqRtXyk=",
}

func TestCheckReplacesABINDKeyInAnEchoWithEscapedQuotes(t *testing.T) {
	for _, value := range bindEchoKeys {
		head := `echo "key \"k\" { algorithm hmac-sha256; secret `
		tail := `; };" > rndc.key` + "\n"
		got := checkFile([]byte(head + `\"` + value + `\"` + tail))
		want := head + "[REDACTED:bind_key_secret]" + tail
		if string(got.Content) != want || len(got.Unsure) != 0 {
			t.Errorf("%q: got %q, unsure %v", value, got.Content, got.Unsure)
		}
	}
	// A cookie secret between escaped quotes is hidden too.
	text := `echo "options { cookie-secret \"0123456789abcdef0123456789abcdef\"; };"` + "\n"
	if got := checkFile([]byte(text)); strings.Contains(string(got.Content), "0123456789abcdef") {
		t.Errorf("cookie secret: got %q", got.Content)
	}
	// A name after "secret" that is no BIND key stays.
	for _, text := range []string{
		`echo "kubectl delete secret \"name\";"` + "\n",
		`echo "kubectl delete secret \"aBcmkeyTqrLkVvNbusYzTg\";"` + "\n",
	} {
		if got := checkFile([]byte(text)); string(got.Content) != text || len(got.Unsure) != 0 {
			t.Errorf("%q changed: %q, unsure %v", text, got.Content, got.Unsure)
		}
	}
}
