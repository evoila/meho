// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package settings

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"sort"
	"strings"
)

// The rows below are the one reading of a diff. The console builds the
// same rows in backend/.../ui/routes/settings.py (diff_rows), and both
// are tested against testdata/preview_rows.json, so the CLI and the
// console show the same preview for the same file.

// diffItem is one entry of a section list. Tenants have no key; policy
// changes hold plain values; convention and target changes hold only
// the keys that change. An added entry can carry its Value. The values
// are decoded with json.Number (see decodeAnswer), so a large integer
// prints exactly as the server sent it.
type diffItem struct {
	Tenant string `json:"tenant"`
	Key    string `json:"key"`
	Before any    `json:"before"`
	After  any    `json:"after"`
	Value  any    `json:"value"`
	// hasValue is true when the entry has a "value" key, also a null one.
	hasValue bool
}

// UnmarshalJSON notes whether the entry has a "value" key, as the
// console does, so an added entry whose value is null shows "null".
func (item *diffItem) UnmarshalJSON(data []byte) error {
	type plain diffItem
	var keys map[string]json.RawMessage
	if err := json.Unmarshal(data, &keys); err != nil {
		return err
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var out plain
	if err := decoder.Decode(&out); err != nil {
		return err
	}
	*item = diffItem(out)
	_, item.hasValue = keys["value"]
	return nil
}

type diffSection struct {
	Added     []diffItem `json:"added"`
	Changed   []diffItem `json:"changed"`
	NotInFile []diffItem `json:"not_in_file"`
}

type diffBody struct {
	Tenants     diffSection `json:"tenants"`
	Policies    diffSection `json:"policies"`
	Conventions diffSection `json:"conventions"`
	Targets     diffSection `json:"targets"`
}

func (d *diffBody) sections() []struct {
	name string
	body diffSection
} {
	return []struct {
		name string
		body diffSection
	}{
		{"Tenant", d.Tenants},
		{"Policy", d.Policies},
		{"Convention", d.Conventions},
		{"Target", d.Targets},
	}
}

func (d *diffBody) hasChanges() bool {
	for _, s := range d.sections() {
		if len(s.body.Added) > 0 || len(s.body.Changed) > 0 {
			return true
		}
	}
	return false
}

// diffRow is one line of the rendered diff.
type diffRow struct {
	Section string `json:"section"`
	Kind    string `json:"kind"`
	Tenant  string `json:"tenant"`
	Key     string `json:"key"`
	Detail  string `json:"detail"`
}

func diffRows(d *diffBody) []diffRow {
	rows := []diffRow{}
	for _, s := range d.sections() {
		for _, item := range s.body.Added {
			rows = append(rows, diffRow{s.name, "added", item.Tenant, item.Key, valueDetail(item)})
		}
		for _, item := range s.body.Changed {
			rows = append(rows, diffRow{s.name, "changed", item.Tenant, item.Key,
				compact(item.Before) + " -> " + compact(item.After)})
		}
		for _, item := range s.body.NotInFile {
			rows = append(rows, diffRow{s.name, "not in file", item.Tenant, item.Key, valueDetail(item)})
		}
	}
	return rows
}

func valueDetail(item diffItem) string {
	if !item.hasValue {
		return ""
	}
	return compact(item.Value)
}

// compact is one value as JSON with sorted keys, written the way the
// console writes it (Python's json.dumps with ", " and ": " between
// the parts, and no escaping of non-ASCII letters).
func compact(value any) string {
	var buf strings.Builder
	writeCompact(&buf, value)
	return buf.String()
}

func writeCompact(buf *strings.Builder, value any) {
	switch v := value.(type) {
	case map[string]any:
		keys := make([]string, 0, len(v))
		for key := range v {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		buf.WriteByte('{')
		for i, key := range keys {
			if i > 0 {
				buf.WriteString(", ")
			}
			buf.WriteString(jsonString(key))
			buf.WriteString(": ")
			writeCompact(buf, v[key])
		}
		buf.WriteByte('}')
	case []any:
		buf.WriteByte('[')
		for i, elem := range v {
			if i > 0 {
				buf.WriteString(", ")
			}
			writeCompact(buf, elem)
		}
		buf.WriteByte(']')
	case string:
		buf.WriteString(jsonString(v))
	case json.Number:
		buf.WriteString(v.String())
	default:
		raw, err := json.Marshal(v)
		if err != nil {
			fmt.Fprint(buf, v)
			return
		}
		buf.Write(raw)
	}
}

func jsonString(s string) string {
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	_ = encoder.Encode(s)
	return strings.TrimSpace(buf.String())
}

func printPreview(w io.Writer, answer *importAnswer) {
	printSentences(w, "Mistakes", answer.Mistakes)
	printSentences(w, "Warnings", answer.Warnings)
	if answer.Diff == nil {
		return
	}
	printDiff(w, answer.Diff)
	if !answer.Diff.hasChanges() {
		fmt.Fprintln(w, "Nothing to change.")
	}
}

func printSentences(w io.Writer, title string, sentences []string) {
	if len(sentences) == 0 {
		return
	}
	fmt.Fprintf(w, "%s:\n", title)
	for _, sentence := range sentences {
		fmt.Fprintf(w, "  - %s\n", sentence)
	}
	fmt.Fprintln(w)
}

func printDiff(w io.Writer, d *diffBody) {
	section := ""
	notInFile := false
	for _, row := range diffRows(d) {
		if row.Section != section {
			section = row.Section
			fmt.Fprintf(w, "%s:\n", section)
		}
		notInFile = notInFile || row.Kind == "not in file"
		line := fmt.Sprintf("  %-11s  %s", row.Kind, row.Tenant)
		if row.Key != "" {
			line += "  " + row.Key
		}
		if row.Detail != "" {
			line += "  " + row.Detail
		}
		fmt.Fprintln(w, line)
	}
	if notInFile {
		fmt.Fprintln(w, "\n`not in file` is information only: an import never deletes.")
	}
}

func printApply(w io.Writer, answer *importAnswer) {
	// The apply checks the file again. A mistake it finds then (the
	// settings changed after the preview) is its own sentence.
	printSentences(w, "Mistakes", answer.Mistakes)
	printSentences(w, "Could not be written", answer.Failed)
	switch {
	case answer.RevisionID != nil:
		fmt.Fprintf(w, "\nApplied; revision %s.\n", *answer.RevisionID)
	case answer.Applied:
		fmt.Fprintln(w, "\nApplied.")
	default:
		fmt.Fprintln(w, "\nNothing was changed.")
	}
}
