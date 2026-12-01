// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

//go:build windows

package privatefile

import (
	"os"
	"path/filepath"
	"testing"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

// shareFolderWithEveryone gives every user read rights on dir, and lets
// new files and folders in dir take that entry.
func shareFolderWithEveryone(t *testing.T, dir string, me *windows.SID) {
	t.Helper()
	everyone, err := windows.CreateWellKnownSid(windows.WinWorldSid)
	if err != nil {
		t.Fatal(err)
	}
	acl, err := windows.ACLFromEntries([]windows.EXPLICIT_ACCESS{
		{
			AccessPermissions: windows.GENERIC_READ,
			AccessMode:        windows.GRANT_ACCESS,
			Inheritance:       windows.SUB_CONTAINERS_AND_OBJECTS_INHERIT,
			Trustee: windows.TRUSTEE{
				TrusteeForm:  windows.TRUSTEE_IS_SID,
				TrusteeType:  windows.TRUSTEE_IS_WELL_KNOWN_GROUP,
				TrusteeValue: windows.TrusteeValueFromSID(everyone),
			},
		},
		{
			AccessPermissions: windows.GENERIC_ALL,
			AccessMode:        windows.GRANT_ACCESS,
			Inheritance:       windows.SUB_CONTAINERS_AND_OBJECTS_INHERIT,
			Trustee: windows.TRUSTEE{
				TrusteeForm:  windows.TRUSTEE_IS_SID,
				TrusteeType:  windows.TRUSTEE_IS_USER,
				TrusteeValue: windows.TrusteeValueFromSID(me),
			},
		},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := windows.SetNamedSecurityInfo(dir, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION, nil, nil, acl, nil); err != nil {
		t.Fatal(err)
	}
}

// checkOwnerOnly fails the test unless the rights of path name only me.
func checkOwnerOnly(t *testing.T, path string, me *windows.SID) {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.OWNER_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	owner, _, err := sd.Owner()
	if err != nil {
		t.Fatal(err)
	}
	if !owner.Equals(me) {
		t.Errorf("owner is %s, want the current user %s", owner, me)
	}
	control, _, err := sd.Control()
	if err != nil {
		t.Fatal(err)
	}
	if control&windows.SE_DACL_PROTECTED == 0 {
		t.Error("the access list is not protected, so it takes entries from the folder")
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		t.Fatal(err)
	}
	if dacl == nil {
		t.Fatal("the file has no access list, so everyone has full rights")
	}
	if dacl.AceCount != 1 {
		t.Fatalf("the access list has %d entries, want 1", dacl.AceCount)
	}
	var ace *windows.ACCESS_ALLOWED_ACE
	if err := windows.GetAce(dacl, 0, &ace); err != nil {
		t.Fatal(err)
	}
	if ace.Header.AceType != windows.ACCESS_ALLOWED_ACE_TYPE {
		t.Errorf("entry type is %d, want an allow entry", ace.Header.AceType)
	}
	if ace.Mask != fileAllAccess {
		t.Errorf("entry rights are %#x, want full rights %#x", ace.Mask, fileAllAccess)
	}
	sid := (*windows.SID)(unsafe.Pointer(&ace.SidStart))
	if !sid.Equals(me) {
		t.Errorf("entry names %s, want the current user %s", sid, me)
	}
}

func TestWriteGivesOnlyTheCurrentUserRightsOnWindows(t *testing.T) {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	me := user.User.Sid
	dir := t.TempDir()
	shareFolderWithEveryone(t, dir, me)

	// A file made the usual way takes the folder's entry for everyone.
	plain := filepath.Join(dir, "plain.txt")
	if err := os.WriteFile(plain, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	sd, err := windows.GetNamedSecurityInfo(plain, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	if dacl, _, err := sd.DACL(); err != nil || dacl == nil || dacl.AceCount < 2 {
		t.Fatalf("the test folder does not pass its entries on (err %v)", err)
	}

	path := filepath.Join(dir, "token.json")
	if err := Write(path, []byte("secret")); err != nil {
		t.Fatal(err)
	}
	checkOwnerOnly(t, path, me)

	// A second write replaces the file and keeps the rights.
	if err := Write(path, []byte("secret 2")); err != nil {
		t.Fatal(err)
	}
	checkOwnerOnly(t, path, me)
	got, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "secret 2" {
		t.Fatalf("file holds %q, want %q", got, "secret 2")
	}
}

func TestOwnerOnlyDescriptorHoldsNoPointers(t *testing.T) {
	sd, err := ownerOnlyDescriptor()
	if err != nil {
		t.Fatal(err)
	}
	control, _, err := sd.Control()
	if err != nil {
		t.Fatal(err)
	}
	if control&windows.SE_SELF_RELATIVE == 0 {
		t.Fatal("the descriptor is absolute, so it points to memory outside itself")
	}
	if control&windows.SE_DACL_PROTECTED == 0 {
		t.Error("the access list is not protected")
	}
	if !sd.IsValid() {
		t.Error("the descriptor is not valid")
	}
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	owner, _, err := sd.Owner()
	if err != nil {
		t.Fatal(err)
	}
	if !owner.Equals(user.User.Sid) {
		t.Errorf("owner is %s, want the current user %s", owner, user.User.Sid)
	}
}

func TestLockFileGivesOnlyTheCurrentUserRightsOnWindows(t *testing.T) {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	me := user.User.Sid
	dir := t.TempDir()
	shareFolderWithEveryone(t, dir, me)
	path := filepath.Join(dir, "credentials.json")
	unlock, err := Lock(path, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer unlock()
	checkOwnerOnly(t, path+".lock", me)
}
