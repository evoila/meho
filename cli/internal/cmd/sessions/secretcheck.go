// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package sessions

import (
	"bytes"
	"encoding/json"
	"regexp"
	"strings"
	"unicode/utf8"
)

// The secret check that `meho sessions push` runs on the laptop, before
// a file leaves it. It follows the server's check
// (backend/src/meho_backplane/session_store/secret_check.py), and the
// server checks every upload again:
//
//   - Known secrets are replaced with `[REDACTED:<pattern>]`.
//   - When the check is not sure, the session is held back: a file that
//     is not UTF-8 text, a secret-like name that still has a value, or a
//     private key block in plain text with no END line.
//
// The check works line by line, and a line's result depends only on
// that line (and on an open private key block before it). A private key
// block in plain text becomes one marker; findKeySpans has the rule. So
// when an open session grows, the checked file grows at the end too, and
// the server can add the new tail to what it stored before. One more check
// reads all text lines at once, but it can only hold the session back:
// a BIND secret that runs over more than one line.
//
// A JSON line (a JSON Lines transcript) is parsed and each string in it
// is checked, so a replacement never breaks the JSON. A changed line is
// written back as compact JSON; a line with no finding keeps its bytes.

// secretPattern is one known secret shape. When the regexp has a group
// named "s", only that group is replaced, and the rest of the match stays.
// A pattern with find is code, not a regexp: it returns the spans to
// replace.
type secretPattern struct {
	name string
	re   *regexp.Regexp
	find func(text string) [][2]int
	// skip says that a match is no secret (for example a marker).
	skip func(match string) bool
}

const valueChars = `[^\s'"]`

var (
	alreadyMarker = regexp.MustCompile(`[=:]\s*['"]?\[REDACTED:[^\]\s'"]+\]['"]?$`)

	knownSecretPatterns = []secretPattern{
		{name: "pem_private_key", find: pemKeyBlocks},
		{name: "kubeconfig", re: regexp.MustCompile(
			`(?i)apiVersion\s*:\s*v1\s*\n(?:.*\n){0,80}?kind\s*:\s*Config(?:\n(?:.*\n){0,200}?(?:\n|$))?`)},
		{name: "authorization_header", re: regexp.MustCompile(
			`(?i)authorization\s*:\s*[A-Za-z]+\s+` + valueChars + `+`)},
		{name: "bearer_token", re: regexp.MustCompile(`(?i)\bbearer\s+` + valueChars + `{8,}`)},
		{name: "jwt", re: regexp.MustCompile(
			`\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}`)},
		{name: "url_secret", find: urlSecretSpans},
		{name: "password_hash", re: regexp.MustCompile(
			`(?:^|[^A-Za-z0-9$])(?P<s>\$(?:1|2[abxy]|5|6|7|y|gy|sha1|argon2(?:id|i|d))\$` +
				`(?:[^\s$:'"]+\$){1,4}[./A-Za-z0-9+=]{8,})`)},
		{name: "ceph_key", re: regexp.MustCompile(
			`(?i:key)['"]?\s*[=:]\s*['"]?AQ[A-Za-z0-9+/]{30,}={0,2}['"]?`)},
		{name: "bind_key_secret", find: bindSecretSpans},
		// The two patterns of the CLI of v0.48.0, word for word and with
		// their names, so the lines that it sent of an open session keep
		// their bytes and the next push adds only the new lines. The other
		// vendor token forms follow as vendor_token, after api_key: a value
		// after a secret-like label keeps the api_key marker that the
		// earlier CLI wrote, as in the server's check.
		{name: "github_token", re: regexp.MustCompile(`\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})`)},
		{name: "aws_access_key", re: regexp.MustCompile(`\b(?:AKIA|ASIA)[0-9A-Z]{16}\b`)},
		{name: "api_key", re: regexp.MustCompile(
			`(?i)(?:^|[^A-Za-z0-9])(?P<s>(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token` +
				`|session[_-]?token|secret(?:[_-]?(?:key|id))?|private[_-]?key|password|passwd|pwd` +
				`|client[_-]?secret|token)\s*[=:]\s*['"]?` + valueChars + `{8,}['"]?)`),
			skip: alreadyMarker.MatchString},
		{name: "vendor_token", find: vendorTokenSpans},
	}

	// A secret-like name, maybe quoted or escaped, then ":" or "=", then a
	// value of at least 6 characters, as in the server's check.
	unsureSecret = regexp.MustCompile(
		`(?i)(?:^|[^A-Za-z0-9])(?:password|passwd|pwd|pw|passphrase|secret|client[_-]?secret` +
			`|api[_-]?key|access[_-]?key|secret[_-]?key|private[_-]?key|token)` +
			`(?:\\?["'])?\s*[:=]\s*(?:\\?["'])?([^\s"'\\,}]{6,})`)
	// A JSON key that names a secret by its last word, as in the server's
	// name rule: also a short password word (DB_PW), a cookie, a one-time
	// code, a PIN, a pre-shared key, an SNMP community named by its access
	// (read_community, rocommunity) and the password variables of database
	// clients (PGPASSWORD, SQLCMDPASSWORD, REDISCLI_AUTH).
	secretName = regexp.MustCompile(
		`(?i)(?:(?:^|[_-])(?:pwd|secret|client[_-]?secret|api[_-]?key` +
			`|access[_-]?key|secret[_-]?key|private[_-]?key|token` +
			`|[th]?otp|pin|psk|preshared` +
			`|(?:read|write|ro|rw|readonly|readwrite|only|trap)[_-]?communit(?:y|ies))` +
			`|password|passwd|passphrase|pw|cookies?|^rediscli_auth)$`)
	// A certificate pin: a pin after a certificate word, or after a key of
	// public or pub (tls_ca_pin, cert_pin, public_key_pin). It is the
	// fingerprint a connection checks, not a secret, as in the server's
	// name rule. Every other key_pin (ssh_key_pin) stays a secret name.
	certificatePin = regexp.MustCompile(
		`(?i)(?:^|[_-])(?:ca|cert|certificate|tls|spki|pubkey|pub[_-]key|public[_-]key)[_-]pin$`)
	// A secret word or key pair anywhere in the name, as in the server's
	// name rule. It keeps a certificate pin name secret (private_key_cert_pin).
	secretAnywhere = regexp.MustCompile(
		`(?i)(?:^|[_-])(?:passwords?|passwd|pwd|passphrases?|pass[_-]?phrases?|kubeconfig` +
			`|(?:api|access|private|encryption|product)[_-]?key|licen[cs]e[_-]?keys?` +
			`|secret[_-]?(?:id|value|data)|shared[_-]?secret)(?:[_-]|$)`)
	notAValue = regexp.MustCompile(`^(?:\[REDACTED|\$|<|\{|\*{3})`)
	// A quoted BIND value that runs to the end of the text: its closing
	// quote is not there yet. See bindValueOpen.
	bindOpenQuoted = regexp.MustCompile(`^"[A-Za-z0-9+/=\s]*$`)

	// keyMark is the BEGIN or END line of a private key, with its label. The
	// label takes the same forms as on the server, also more than one space
	// between the words.
	keyMark = regexp.MustCompile(`-----(BEGIN|END) ((?:[A-Z0-9]+ +)*)PRIVATE KEY-----`)
)

// vendorTokenShapes holds the vendor access token forms of the server,
// entry for entry: VENDOR_TOKEN_SHAPES in
// backend/src/meho_backplane/redaction/patterns.py, where each form is
// explained. backend/tests/test_secret_shapes_go_list.py fails when the
// two lists differ. Change both together.
var vendorTokenShapes = []string{
	`gh[pousr]_[A-Za-z0-9]{20,255}`,
	`github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}`,
	`glpat-[A-Za-z0-9_-]{20,255}`,
	`(?:AKIA|ASIA)[A-Z0-9]{16}`,
	`(?:xoxe\.)?xox[a-z]-[0-9]{1,20}(?:-[0-9]{1,20}){0,3}-[A-Za-z0-9]{20,255}`,
	`xoxb-[0-9]{8,14}-[A-Za-z0-9]{18,26}`,
	`xoxd-(?:[A-Za-z0-9]|%[0-9A-Fa-f][0-9A-Fa-f]){40,1000}`,
	`[rs]k_live_[A-Za-z0-9]{24,255}`,
}

var vendorTokenRe = regexp.MustCompile(`(?:` + strings.Join(vendorTokenShapes, "|") + `)`)

func isTokenChar(b byte) bool {
	return b == '_' || b >= '0' && b <= '9' || b >= 'A' && b <= 'Z' || b >= 'a' && b <= 'z'
}

// vendorTokenSpans finds the vendor tokens in text.
func vendorTokenSpans(text string) [][2]int {
	return tokenSpans(vendorTokenRe, text)
}

// tokenSpans finds the matches of re in text that are whole tokens. As on
// the server, a letter, a digit or "_" right before or after a match makes
// it part of a longer name, so it is not a token. Go regexps have no
// look-around, so the check is here.
func tokenSpans(re *regexp.Regexp, text string) [][2]int {
	var spans [][2]int
	for pos := 0; pos < len(text); {
		loc := re.FindStringIndex(text[pos:])
		if loc == nil {
			break
		}
		start, end := pos+loc[0], pos+loc[1]
		if (start > 0 && isTokenChar(text[start-1])) || (end < len(text) && isTokenChar(text[end])) {
			pos = start + 1
			continue
		}
		spans = append(spans, [2]int{start, end})
		pos = end
	}
	return spans
}

const keyMarker = "[REDACTED:pem_private_key]"

// Reasons why the check is not sure. They never hold a found value.
const (
	reasonNotUTF8      = "not UTF-8 text"
	reasonPossible     = "a secret-like name still has a value"
	reasonOpenKeyBlock = "a private key block has no END line"
	reasonJSONReEncode = "a JSON line could not be written back"
	reasonBindLines    = "a BIND secret runs over more than one line"
)

// checkedFile is the result of the check on one file.
type checkedFile struct {
	Content    []byte
	Redactions int
	// Unsure lists why the check is not sure. Empty when it is sure.
	Unsure []string
}

func (p secretPattern) spans(text string) [][2]int {
	if p.find != nil {
		return p.find(text)
	}
	group := p.re.SubexpIndex("s")
	var spans [][2]int
	for _, m := range p.re.FindAllStringSubmatchIndex(text, -1) {
		start, end := m[0], m[1]
		if group > 0 && m[2*group] >= 0 {
			start, end = m[2*group], m[2*group+1]
		}
		spans = append(spans, [2]int{start, end})
	}
	return spans
}

func (p secretPattern) replace(text string) (string, int) {
	spans := p.spans(text)
	if spans == nil {
		return text, 0
	}
	var out strings.Builder
	last, count := 0, 0
	for _, sp := range spans {
		start, end := sp[0], sp[1]
		if p.skip != nil && p.skip(text[start:end]) {
			continue
		}
		out.WriteString(text[last:start])
		out.WriteString("[REDACTED:" + p.name + "]")
		last = end
		count++
	}
	if count == 0 {
		return text, 0
	}
	out.WriteString(text[last:])
	return out.String(), count
}

func replaceKnown(text string) (string, int) {
	total := 0
	for _, p := range knownSecretPatterns {
		var n int
		text, n = p.replace(text)
		total += n
	}
	return text, total
}

func hasUnsureSecret(text string) bool {
	if bindValueOpen(text) {
		return true
	}
	for _, m := range unsureSecret.FindAllStringSubmatch(text, -1) {
		if !notAValue.MatchString(m[1]) {
			return true
		}
	}
	return false
}

// lineCheck holds the findings of one file while its lines are checked.
type lineCheck struct {
	redactions int
	unsure     bool
	badJSON    bool
	// plain holds the checked text lines; a JSON line adds only its line
	// break. See bindAcrossLines.
	plain strings.Builder
}

func (c *lineCheck) text(value string) string {
	cleaned, n := replaceKnown(value)
	c.redactions += n
	if hasUnsureSecret(cleaned) {
		c.unsure = true
	}
	return cleaned
}

func (c *lineCheck) walk(node any) any {
	switch v := node.(type) {
	case string:
		return c.text(v)
	case []any:
		for i := range v {
			v[i] = c.walk(v[i])
		}
		return v
	case map[string]any:
		for key, value := range v {
			checked := c.walk(value)
			if s, ok := checked.(string); ok && secretName.MatchString(key) &&
				(!certificatePin.MatchString(key) || secretAnywhere.MatchString(key)) &&
				len(s) >= 6 && !notAValue.MatchString(s) {
				c.unsure = true
			}
			v[key] = checked
		}
		return v
	default:
		return node
	}
}

// jsonValue returns the parsed JSON object or array of one line, or nil.
func jsonValue(body string) any {
	trimmed := strings.TrimLeft(body, " \t")
	if !strings.HasPrefix(trimmed, "{") && !strings.HasPrefix(trimmed, "[") {
		return nil
	}
	dec := json.NewDecoder(strings.NewReader(body))
	dec.UseNumber()
	var parsed any
	if err := dec.Decode(&parsed); err != nil || dec.More() {
		return nil
	}
	return parsed
}

func compactJSON(value any) (string, bool) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(value); err != nil {
		return "", false
	}
	return strings.TrimSuffix(buf.String(), "\n"), true
}

// line returns the checked line. The first and the last line of a part
// between two private key blocks can be parts of a line.
func (c *lineCheck) line(line string) string {
	checked, isJSON := c.checkLine(line)
	if isJSON || checked == "" {
		c.plain.WriteString("\n")
	} else {
		c.plain.WriteString(checked)
	}
	return checked
}

func (c *lineCheck) checkLine(line string) (string, bool) {
	body := strings.TrimRight(line, "\r\n")
	ending := line[len(body):]
	if parsed := jsonValue(body); parsed != nil {
		before := c.redactions
		checked := c.walk(parsed)
		if c.redactions == before {
			return line, true
		}
		encoded, ok := compactJSON(checked)
		if !ok {
			c.badJSON = true
			return "", true
		}
		return encoded + ending, true
	}
	return c.text(body) + ending, false
}

// keySpans holds the private key spans of one text.
type keySpans struct {
	spans [][2]int
	// open says that a key is still open at the end of the text.
	open bool
}

// findKeySpans finds the private key blocks in one pass over the BEGIN and
// END lines, by the rule of the server's check (_key_spans in
// backend/src/meho_backplane/session_store/secret_check.py):
//
//   - It counts the open keys per label. A block starts at a BEGIN line
//     while no key is open, and ends at the END line that closes the last
//     open key. So keys whose lines are mixed are one block.
//   - An END line with no open key of its label does not count here.
//     Outside a key block, the laptop sends that text as it is, and the
//     server's check hides the text before such a line. Inside the block
//     of another key, the line is part of that block: the laptop hides
//     the block with it, so the server gets no such line in that upload.
//   - A key that stays open runs the block to the end of the text. In
//     plain text the last line break stays.
//
// With plain set, the marks in a JSON line do not count while no key is
// open: each string of that line is checked on its own.
func findKeySpans(text string, plain bool) keySpans {
	labels := map[string]int{}
	count, blockStart := 0, 0
	var spans [][2]int
	for _, m := range keyMark.FindAllStringSubmatchIndex(text, -1) {
		if plain && count == 0 && inJSONLine(text, m[0]) {
			continue
		}
		kind, label := text[m[2]:m[3]], text[m[4]:m[5]]
		switch {
		case kind == "BEGIN":
			if count == 0 {
				blockStart = m[0]
			}
			labels[label]++
			count++
		case labels[label] > 0:
			labels[label]--
			count--
			if count == 0 {
				spans = append(spans, [2]int{blockStart, m[1]})
			}
		}
	}
	if count > 0 {
		end := len(text)
		if plain {
			end = len(strings.TrimSuffix(text, "\n"))
		}
		spans = append(spans, [2]int{blockStart, end})
	}
	return keySpans{spans: spans, open: count > 0}
}

// pemKeyBlocks finds the private key blocks inside one string, as the
// server's pem_private_key pattern does. An END line with no BEGIN line
// before it does not count there.
func pemKeyBlocks(text string) [][2]int {
	return findKeySpans(text, false).spans
}

func inJSONLine(text string, pos int) bool {
	start := strings.LastIndexByte(text[:pos], '\n') + 1
	stop := strings.IndexByte(text[pos:], '\n')
	if stop < 0 {
		return jsonValue(text[start:]) != nil
	}
	return jsonValue(text[start:pos+stop]) != nil
}

// bindAcrossLines says whether the checked text lines still hold a BIND
// secret value. The finder reads one line at a time, so it misses a value
// that starts on a later line than its keyword, or that runs over a line
// break. Reading all text lines at once finds those.
func bindAcrossLines(text string) bool {
	for _, sp := range bindSecretSpans(text) {
		if !strings.HasPrefix(text[sp[0]:sp[1]], "[REDACTED:") {
			return true
		}
	}
	return false
}

// bindValueOpen says whether text ends inside the quoted value of a BIND
// secret: the keyword, then spaces and comments, then a quote that does not
// close. The finder needs the closing quote, so it cannot see that value
// yet. An open session can grow the rest of it later.
func bindValueOpen(text string) bool {
	for _, kw := range bindKeyword.FindAllStringIndex(text, -1) {
		start, end := kw[0], kw[1]
		if start > 0 && !isBindBoundary(text[start-1]) || end < len(text) && !isBindBoundary(text[end]) {
			continue
		}
		if bindOpenQuoted.MatchString(text[skipBindGap(text, end):]) {
			return true
		}
	}
	return false
}

// skipBindGap skips the spaces and comments after pos. An unclosed
// comment runs to the end of the text.
func skipBindGap(text string, pos int) int {
	for {
		pos = skipSpace(text, pos, len(text))
		rest := text[pos:]
		var gap int
		switch {
		case strings.HasPrefix(rest, "/*"):
			gap = strings.Index(rest[2:], "*/")
			if gap >= 0 {
				gap += 4
			}
		case strings.HasPrefix(rest, "//"), strings.HasPrefix(rest, "#"):
			gap = strings.IndexByte(rest, '\n')
		default:
			return pos
		}
		if gap < 0 {
			return len(text)
		}
		pos += gap
	}
}

// lines checks each line of text and writes it to out.
func (c *lineCheck) lines(out *strings.Builder, text string) {
	for len(text) > 0 {
		cut := strings.IndexByte(text, '\n')
		line := text
		if cut >= 0 {
			line = text[:cut+1]
		}
		text = text[len(line):]
		out.WriteString(c.line(line))
	}
}

// checkFile runs the secret check on the bytes of one file.
func checkFile(data []byte) checkedFile {
	if !utf8.Valid(data) {
		return checkedFile{Content: data, Unsure: []string{reasonNotUTF8}}
	}
	var c lineCheck
	var out strings.Builder
	text := string(data)
	keys := findKeySpans(text, true)
	last := 0
	for _, sp := range keys.spans {
		c.lines(&out, text[last:sp[0]])
		out.WriteString(keyMarker)
		c.plain.WriteString(keyMarker)
		c.redactions++
		last = sp[1]
	}
	c.lines(&out, text[last:])
	var unsure []string
	if c.unsure {
		unsure = append(unsure, reasonPossible)
	}
	if plain := c.plain.String(); bindAcrossLines(plain) || bindValueOpen(plain) {
		unsure = append(unsure, reasonBindLines)
	}
	if keys.open {
		unsure = append(unsure, reasonOpenKeyBlock)
	}
	if c.badJSON {
		unsure = append(unsure, reasonJSONReEncode)
	}
	return checkedFile{Content: []byte(out.String()), Redactions: c.redactions, Unsure: unsure}
}
