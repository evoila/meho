// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

package cmd

import (
	"fmt"
	"strconv"
	"strings"

	"github.com/spf13/cobra"
	"github.com/spf13/pflag"

	"github.com/evoila/meho/cli/internal/output"
)

// installUsageErrors makes a wrong command line print an error for
// every command in the tree under root.
//
// Most subcommands set SilenceErrors so they can print their own
// errors (also as JSON). cobra checks flags and the argument count
// before a command's RunE runs, so for those commands an unknown flag
// or a wrong argument count used to print nothing and only exit 1.
//
// The fix has two parts. The root's flag error function is inherited
// by every child command. The argument check of every command is
// wrapped. Both print one usage_error through output.RenderError, as
// JSON when the command has a --json flag and the command line asks
// for it. Call this after every command (also the discovered ones) is
// added to the tree. args is the command line without the program
// name; cobra stops parsing at an unknown flag, so a --json after it
// is found only in args.
func installUsageErrors(root *cobra.Command, args []string) {
	root.SetFlagErrorFunc(func(c *cobra.Command, err error) error {
		return renderUsageError(c, err, args)
	})
	argCheckWinsOverHelpFlag(root, args)
	wrapArgErrors(root, args)
	argCheckWinsOverHelpCommand(root)
}

// argCheckWinsOverHelpFlag makes the argument check of a command group
// answer the command line args, also when args asks for help.
//
// cobra answers --help before it checks the arguments. So for a word
// that is no sub-command, `meho secret nosuch --help` would print the
// help of `meho secret` and exit 0, as if the command were there. When
// the group refuses the words of args, it reads no flags for this
// command line, so cobra goes on to the argument check and its error
// is the answer.
func argCheckWinsOverHelpFlag(root *cobra.Command, args []string) {
	c, words := groupWords(root, args)
	if c == nil {
		return
	}
	check := c.Args
	if check(c, words) == nil {
		return
	}
	c.DisableFlagParsing = true
	c.Args = func(cc *cobra.Command, _ []string) error {
		return check(cc, words)
	}
}

// argCheckWinsOverHelpCommand does the same for `meho help <group>
// <word>`: cobra's help command would print the help of the group.
// Call it after wrapArgErrors, so the check prints its own error.
func argCheckWinsOverHelpCommand(root *cobra.Command) {
	// cobra adds its help command only when it runs. Add it now to
	// wrap it, and take it out again, so the tree stays as it was;
	// cobra keeps the command and adds it again when it runs.
	root.InitDefaultHelpCmd()
	for _, help := range root.Commands() {
		if help.Name() != "help" || help.Run == nil {
			continue
		}
		show := help.Run
		help.RunE = func(hc *cobra.Command, topic []string) error {
			if c, words := groupWords(root, topic); c != nil {
				if err := c.Args(c, words); err != nil {
					hc.SilenceErrors = true
					return err
				}
			}
			show(hc, topic)
			return nil
		}
		root.RemoveCommand(help)
		return
	}
}

// groupWords finds the command that line runs. When it is a command
// group with its own argument check (for example cobra.NoArgs), it
// returns the group and the words of line that this check gets: the
// words after the group that are no flag and no value of a flag. For
// every other command it returns nil.
func groupWords(root *cobra.Command, line []string) (*cobra.Command, []string) {
	c, rest, err := root.Find(line)
	if err != nil || c == root || !c.HasSubCommands() || c.Args == nil || !c.Runnable() {
		return nil, nil
	}
	// cobra adds --help to a command only when it runs it. Add it now,
	// so the word after --help is not read as its value.
	c.InitDefaultHelpFlag()
	var words []string
	for i := 0; i < len(rest); i++ {
		switch a := rest[i]; {
		case a == "--":
			return c, append(words, rest[i+1:]...)
		case strings.HasPrefix(a, "-"):
			if readsNextWord(c, a) {
				i++
			}
		default:
			words = append(words, a)
		}
	}
	return c, words
}

// readsNextWord reports whether cobra reads the word after the flag a
// as its value when it looks for a sub-command of c. That is every
// flag written without "=" (--name or -n), but not a known flag of c
// that needs no value (every bool flag). So the word after an unknown
// flag counts as its value.
func readsNextWord(c *cobra.Command, a string) bool {
	if strings.Contains(a, "=") {
		return false
	}
	var f *pflag.Flag
	if name, long := strings.CutPrefix(a, "--"); long {
		f = c.Flags().Lookup(name)
	} else if len(a) == 2 {
		f = c.Flags().ShorthandLookup(a[1:])
	} else {
		return false
	}
	return f == nil || f.NoOptDefVal == ""
}

// wrapArgErrors wraps the argument check of c and of all its children.
func wrapArgErrors(c *cobra.Command, args []string) {
	if validate := c.Args; validate != nil {
		c.Args = func(cc *cobra.Command, posArgs []string) error {
			if err := validate(cc, posArgs); err != nil {
				return renderUsageError(cc, err, args)
			}
			return nil
		}
	}
	for _, sub := range c.Commands() {
		wrapArgErrors(sub, args)
	}
}

// renderUsageError prints err for c as a usage_error and returns an
// error that carries exit code 1 and no text. It also silences cobra's
// own printer for c, so a command without SilenceErrors does not print
// the error a second time.
func renderUsageError(c *cobra.Command, err error, args []string) error {
	c.SilenceErrors = true
	detail := fmt.Sprintf("%v (run '%s --help' for usage)", err, c.CommandPath())
	return output.RenderError(c.ErrOrStderr(), output.Usage(detail), wantsJSON(c, args))
}

// wantsJSON reports whether c has a --json flag and the command line
// turns it on. It reads the whole command line up to "--" and keeps
// the last --json setting, as normal flag parsing does. The parsed
// flag value alone is not enough: cobra stops at an unknown flag, so
// a --json after it is found only in args. A word that is the value
// of another flag of c (for example --query --json) is skipped, so
// it does not count as a setting. Both callers run after cobra parsed
// the flags, so c.Flags() already holds the inherited persistent
// flags.
func wantsJSON(c *cobra.Command, args []string) bool {
	if c.Flags().Lookup("json") == nil {
		return false
	}
	on := false
	for i := 0; i < len(args); i++ {
		a := args[i]
		if a == "--" {
			break
		}
		if a == "--json" {
			on = true
			continue
		}
		if v, ok := strings.CutPrefix(a, "--json="); ok {
			b, err := strconv.ParseBool(v)
			on = err == nil && b
			continue
		}
		if takesNextWord(c, a) {
			i++
		}
	}
	return on
}

// takesNextWord reports whether a is a known flag of c that reads its
// value from the next command line word, as pflag does for
// "--name value" and "-n value". A flag written as --name=value,
// -n=value or -nvalue carries its value in the same word. A flag with
// an optional value (every bool flag) never reads the next word.
// Shorthands can be grouped (-vp value): the first one that needs a
// value takes the rest of the word, or the next word when the word
// ends there.
func takesNextWord(c *cobra.Command, a string) bool {
	if name, ok := strings.CutPrefix(a, "--"); ok {
		if strings.Contains(name, "=") {
			return false
		}
		f := c.Flags().Lookup(name)
		return f != nil && f.NoOptDefVal == ""
	}
	shorts, ok := strings.CutPrefix(a, "-")
	if !ok {
		return false
	}
	for i := 0; i < len(shorts); i++ {
		f := c.Flags().ShorthandLookup(shorts[i : i+1])
		if f == nil {
			return false
		}
		if f.NoOptDefVal != "" {
			continue
		}
		return i == len(shorts)-1
	}
	return false
}
