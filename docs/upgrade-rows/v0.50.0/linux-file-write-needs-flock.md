## Note
`linux.file.write` takes a lock on the folder of the file for the time of the write, so the target host needs the tool `flock` (in util-linux and in busybox). On a host without `flock` the call is an error with the sentence "the host has no flock tool, and a write needs it to keep two writes to one file apart, so nothing was changed", and the file is not changed. A second write to the same file, or to a file in the same folder, waits for up to 5 seconds while another write runs, and is then an error with the sentence "another write to this file, or to a file in the same folder, is running, so nothing was changed".

## Action
Make sure `flock` is installed on every Linux target that gets `linux.file.write` calls (`command -v flock` prints its path). A script or agent prompt that gets the "another write" error runs the call again when the first write has ended.
