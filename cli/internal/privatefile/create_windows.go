// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 evoila Group

//go:build windows

package privatefile

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"runtime"
	"unsafe"

	"golang.org/x/sys/windows"
)

// fileAllAccess is FILE_ALL_ACCESS: every right on a file.
const fileAllAccess = windows.STANDARD_RIGHTS_REQUIRED | windows.SYNCHRONIZE | 0x1FF

// createOwnerOnlyFile makes the file with a security descriptor that
// has the current user as owner and one access entry: full rights for
// that user. The entry list is protected, so the file takes no entries
// from its folder. The descriptor is given to NtCreateFile, so the file
// has these rights from the moment it exists.
//
// The file is made relative to a handle of its folder that root opened,
// so the write stays inside root. FILE_CREATE fails when the name
// exists, and FILE_OPEN_REPARSE_POINT does not follow a link.
func createOwnerOnlyFile(root *os.Root, name string) (*os.File, error) {
	sd, err := ownerOnlyDescriptor()
	if err != nil {
		return nil, fmt.Errorf("set owner-only rights: %w", err)
	}
	dir, err := root.Open(filepath.Dir(name))
	if err != nil {
		return nil, err
	}
	defer func() { _ = dir.Close() }()
	objectName, err := windows.NewNTUnicodeString(filepath.Base(name))
	if err != nil {
		return nil, err
	}
	attrs := &windows.OBJECT_ATTRIBUTES{
		RootDirectory:      windows.Handle(dir.Fd()),
		ObjectName:         objectName,
		Attributes:         windows.OBJ_CASE_INSENSITIVE,
		SecurityDescriptor: sd,
	}
	attrs.Length = uint32(unsafe.Sizeof(*attrs))
	var handle windows.Handle
	err = windows.NtCreateFile(
		&handle,
		windows.SYNCHRONIZE|windows.FILE_GENERIC_WRITE|windows.DELETE,
		attrs,
		&windows.IO_STATUS_BLOCK{},
		nil,
		windows.FILE_ATTRIBUTE_NORMAL,
		windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE,
		windows.FILE_CREATE,
		windows.FILE_NON_DIRECTORY_FILE|windows.FILE_SYNCHRONOUS_IO_NONALERT|windows.FILE_OPEN_REPARSE_POINT,
		0,
		0,
	)
	runtime.KeepAlive(sd)
	runtime.KeepAlive(dir)
	if errors.Is(err, windows.STATUS_OBJECT_NAME_COLLISION) {
		return nil, fs.ErrExist
	}
	if err != nil {
		return nil, fmt.Errorf("create %s with owner-only rights: %w", name, err)
	}
	return os.NewFile(uintptr(handle), name), nil
}

// ownerOnlyDescriptor builds the security descriptor for a private file.
// It returns a self-relative descriptor: one block of memory that holds
// the owner and the access list itself, with no pointer to other memory.
func ownerOnlyDescriptor() (*windows.SECURITY_DESCRIPTOR, error) {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return nil, fmt.Errorf("read the current user: %w", err)
	}
	sid := user.User.Sid
	dacl, err := windows.ACLFromEntries([]windows.EXPLICIT_ACCESS{{
		AccessPermissions: fileAllAccess,
		AccessMode:        windows.SET_ACCESS,
		Inheritance:       windows.NO_INHERITANCE,
		Trustee: windows.TRUSTEE{
			TrusteeForm:  windows.TRUSTEE_IS_SID,
			TrusteeType:  windows.TRUSTEE_IS_USER,
			TrusteeValue: windows.TrusteeValueFromSID(sid),
		},
	}}, nil)
	if err != nil {
		return nil, fmt.Errorf("build the access list: %w", err)
	}
	sd, err := windows.NewSecurityDescriptor()
	if err != nil {
		return nil, err
	}
	if err := sd.SetOwner(sid, false); err != nil {
		return nil, err
	}
	if err := sd.SetDACL(dacl, true, false); err != nil {
		return nil, err
	}
	if err := sd.SetControl(windows.SE_DACL_PROTECTED, windows.SE_DACL_PROTECTED); err != nil {
		return nil, err
	}
	// The absolute descriptor points into user and dacl, so both stay
	// alive until the copy into one block is made.
	selfRelative, err := sd.ToSelfRelative()
	runtime.KeepAlive(user)
	runtime.KeepAlive(dacl)
	if err != nil {
		return nil, fmt.Errorf("copy the security descriptor: %w", err)
	}
	return selfRelative, nil
}
