// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package sessions

import (
	"regexp"
	"strings"
)

// The name rule of the secret check: does a JSON key name a secret? It
// gives the same answer as the server's upload check
// (is_secret_key_name in
// backend/src/meho_backplane/session_store/secret_check.py), which uses
// the shared name rule of the server (is_secret_param_name in
// backend/src/meho_backplane/broadcast/events.py). The word lists below
// are copies of the lists there, and the rule follows the same steps.
//
// The tests of both read one table of names with their answers:
// testdata/secret_names.json. A name added to the rule goes into that
// table.

func wordSet(words ...string) map[string]bool {
	set := make(map[string]bool, len(words))
	for _, w := range words {
		set[w] = true
	}
	return set
}

func pairSet(pairs ...[2]string) map[[2]string]bool {
	set := make(map[[2]string]bool, len(pairs))
	for _, p := range pairs {
		set[p] = true
	}
	return set
}

func joinedPairs(sets ...map[[2]string]bool) map[string]bool {
	joined := map[string]bool{}
	for _, set := range sets {
		for p := range set {
			joined[p[0]+p[1]] = true
		}
	}
	return joined
}

func snmpCommunityPairs() [][2]string {
	var pairs [][2]string
	for _, access := range []string{"read", "write", "ro", "rw", "readonly", "readwrite", "only", "trap"} {
		for _, word := range []string{"community", "communities"} {
			pairs = append(pairs, [2]string{access, word})
		}
	}
	return pairs
}

var (
	// sessionSecretName is _SECRET_NAME of the server's upload check. Its
	// end also matches before a last line break, as in Python.
	sessionSecretName = regexp.MustCompile(
		`(?i)(?:^|[_-])(?:password|passwd|pwd|passphrase|secret|client[_-]?secret|api[_-]?key` +
			`|access[_-]?key|secret[_-]?key|private[_-]?key|token)\n?$`)
	// The server's pattern matches without case, so a dotless i and a
	// dotted capital I count as an i there.
	sessionSecretNameFold = strings.NewReplacer("\u0131", "i", "\u0130", "i")

	// Secret words in any place of the name.
	nameWordsAnywhere = wordSet("password", "passwords", "passwd", "pwd", "passphrase",
		"passphrases", "apikey", "kubeconfig")
	// Secret words that count only as the last word (token, but not token_ttl).
	nameWordsFinal = wordSet("secret", "secrets", "token", "credential", "credentials", "psk",
		"preshared", "pw", "cookie", "cookies", "otp", "totp", "hotp", "pin")
	// Endings of a last word that make it a password name (PGPASSWORD, DBPW),
	// and the endings that keep it plain (NOPASSWD, the sudo option).
	nameWordEndings      = []string{"password", "passwords", "passwd", "passphrase", "pw", "cookie", "cookies"}
	plainNameWordEndings = []string{"nopasswd"}
	// Whole names that hold a password with no secret word in them.
	nameWhole = wordSet("rediscli_auth")
	// Endings that make a name secret once its words are written as one:
	// client-key-data is the private key inside a kubeconfig.
	nameJoinedEndings = []string{"clientkeydata"}
	// A pin after one of these words is a certificate pin, not a secret.
	certificatePinWords = wordSet("ca", "cert", "certificate", "tls", "spki", "pubkey")
	publicKeyWords      = wordSet("public", "pub")
	// Pairs of words in any place of the name.
	namePairs = pairSet(
		[2]string{"api", "key"}, [2]string{"access", "key"}, [2]string{"private", "key"},
		[2]string{"encryption", "key"}, [2]string{"license", "key"}, [2]string{"licence", "key"},
		[2]string{"license", "keys"}, [2]string{"licence", "keys"}, [2]string{"product", "key"},
		[2]string{"secret", "id"}, [2]string{"secret", "value"}, [2]string{"secret", "data"},
		[2]string{"pass", "phrase"}, [2]string{"pass", "phrases"}, [2]string{"shared", "secret"})
	// Pairs of words that count only at the end of the name.
	nameFinalPairs = pairSet(
		[2]string{"secret", "key"}, [2]string{"shared", "key"}, [2]string{"preshared", "key"},
		[2]string{"pre", "shared"}, [2]string{"connection", "string"},
		[2]string{"connection", "strings"}, [2]string{"otp", "code"}, [2]string{"pin", "code"})
	// Pairs that name a device or protocol key, at the end of the name or
	// before a last word ref.
	nameKeyFinalPairs = pairSet(append([][2]string{
		{"authentication", "key"}, {"privacy", "key"}, {"store", "key"},
		{"application", "key"}, {"snmp", "community"}, {"community", "string"},
		{"community", "strings"}, {"auth", "key"}, {"priv", "key"}, {"tacacs", "key"},
		{"radius", "key"}, {"hmac", "key"}, {"signing", "key"},
	}, snmpCommunityPairs()...)...)
	// Names that end in a key word but are plain identifiers.
	plainKeyNames = wordSet("primary_key", "partition_key", "sort_key", "key_id", "public_key")
	// Last words that name another copy of the secret (password_confirm).
	copyWords = wordSet("confirm", "confirmation", "repeat", "again", "verify", "new", "old", "current")

	namePairsAsWord         = joinedPairs(namePairs)
	nameFinalPairsAsWord    = joinedPairs(nameFinalPairs)
	nameKeyFinalPairsAsWord = joinedPairs(nameKeyFinalPairs)
	nameAllPairs            = func() map[[2]string]bool {
		all := map[[2]string]bool{}
		for _, set := range []map[[2]string]bool{namePairs, nameFinalPairs, nameKeyFinalPairs} {
			for p := range set {
				all[p] = true
			}
		}
		return all
	}()
)

// isSecretKeyName says whether a JSON key names a secret.
func isSecretKeyName(name string) bool {
	return sessionSecretName.MatchString(sessionSecretNameFold.Replace(name)) || isSecretParamName(name)
}

// nameForms returns the name with "-" and "." as "_", once split at
// camel case and lowered, and once only lowered. It lowers as Python does:
// a dotted capital I becomes an i and a combining dot.
func nameForms(name string) (split, flat string) {
	flat = strings.NewReplacer("-", "_", ".", "_").Replace(name)
	var b strings.Builder
	for i := 0; i < len(flat); i++ {
		c := flat[i]
		if i > 0 && c >= 'A' && c <= 'Z' {
			prev := flat[i-1]
			if prev >= 'a' && prev <= 'z' || prev >= '0' && prev <= '9' {
				b.WriteByte('_')
			}
		}
		b.WriteByte(c)
	}
	return lower(b.String()), lower(flat)
}

func lower(s string) string {
	return strings.ToLower(strings.ReplaceAll(s, "\u0130", "i\u0307"))
}

func isSecretParamName(name string) bool {
	split, flat := nameForms(name)
	if plainKeyNames[split] {
		return false
	}
	return tokensAreSecret(split) || tokensAreSecret(flat) || nameEndsInSecretWord(name)
}

func nameTokens(normalised string) []string {
	var tokens []string
	for _, t := range strings.Split(normalised, "_") {
		if t != "" {
			tokens = append(tokens, t)
		}
	}
	return tokens
}

func lastPair(tokens []string) ([2]string, bool) {
	if len(tokens) < 2 {
		return [2]string{}, false
	}
	return [2]string{tokens[len(tokens)-2], tokens[len(tokens)-1]}, true
}

func hasAnySuffix(word string, endings []string) bool {
	for _, ending := range endings {
		if strings.HasSuffix(word, ending) {
			return true
		}
	}
	return false
}

func endsInSecretWord(word string) bool {
	return hasAnySuffix(word, nameWordEndings) && !hasAnySuffix(word, plainNameWordEndings)
}

func tokensAreSecret(normalised string) bool {
	tokens := nameTokens(normalised)
	if len(tokens) == 0 {
		return false
	}
	for _, t := range tokens {
		if nameWordsAnywhere[t] || namePairsAsWord[t] {
			return true
		}
	}
	last := tokens[len(tokens)-1]
	if (nameWordsFinal[last] || endsInSecretWord(last)) && !isCertificatePin(tokens) {
		return true
	}
	if nameWhole[normalised] || hasAnySuffix(strings.Join(tokens, ""), nameJoinedEndings) || nameFinalPairsAsWord[last] {
		return true
	}
	if pair, ok := lastPair(tokens); ok && nameFinalPairs[pair] {
		return true
	}
	keyTokens := tokens
	if len(tokens) > 1 && last == "ref" {
		keyTokens = tokens[:len(tokens)-1]
	}
	if pair, ok := lastPair(keyTokens); ok && nameKeyFinalPairs[pair] {
		return true
	}
	if nameKeyFinalPairsAsWord[keyTokens[len(keyTokens)-1]] {
		return true
	}
	for i := 1; i < len(tokens); i++ {
		if namePairs[[2]string{tokens[i-1], tokens[i]}] {
			return true
		}
	}
	return false
}

// isCertificatePin says whether the name ends in a pin after a certificate
// word (tls_ca_pin), or after a key of public or pub (public_key_pin).
func isCertificatePin(tokens []string) bool {
	n := len(tokens)
	if n < 2 || tokens[n-1] != "pin" {
		return false
	}
	if tokens[n-2] == "key" {
		return n > 2 && publicKeyWords[tokens[n-3]]
	}
	return certificatePinWords[tokens[n-2]]
}

// nameEndsInSecretWord says whether the last word of the name names the
// secret itself, after copy words (password_confirm, token_1) are taken off.
func nameEndsInSecretWord(name string) bool {
	split, flat := nameForms(name)
	if plainKeyNames[split] {
		return false
	}
	return lastWordsAreSecret(split) || lastWordsAreSecret(flat)
}

// hasNoLetter says whether a word has no letter from a to z (token_1).
func hasNoLetter(word string) bool {
	for i := 0; i < len(word); i++ {
		if word[i] >= 'a' && word[i] <= 'z' {
			return false
		}
	}
	return true
}

func lastWordsAreSecret(normalised string) bool {
	tokens := nameTokens(normalised)
	for len(tokens) > 1 && (copyWords[tokens[len(tokens)-1]] || hasNoLetter(tokens[len(tokens)-1])) {
		tokens = tokens[:len(tokens)-1]
	}
	if len(tokens) == 0 {
		return false
	}
	certPin := isCertificatePin(tokens)
	if tokensAreSecret(tokens[len(tokens)-1]) && !certPin {
		return true
	}
	if certPin && tokensAreSecret(strings.Join(tokens, "_")) {
		return true
	}
	pair, ok := lastPair(tokens)
	return ok && nameAllPairs[pair]
}
