//go:build !windows

package privatefile

import (
	"os"
	"path/filepath"
	"syscall"
	"testing"
)

func TestWriteGivesMode0600(t *testing.T) {
	// A loose umask must not widen the mode, and a strict one must not
	// narrow it below 0600.
	for _, mask := range []int{0o000, 0o277} {
		path := filepath.Join(t.TempDir(), "token.json")
		if err := os.WriteFile(path, []byte("old"), 0o644); err != nil {
			t.Fatal(err)
		}
		old := syscall.Umask(mask)
		err := Write(path, []byte("secret"))
		syscall.Umask(old)
		if err != nil {
			t.Fatal(err)
		}
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if perm := info.Mode().Perm(); perm != 0o600 {
			t.Fatalf("umask %o: file mode is %o, want 600", mask, perm)
		}
	}
}
