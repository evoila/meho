## Note
A BIND9 write (`bind9.config.apply_file`, `bind9.config.apply_views` and the record writes) keeps the mode and owner of each file it replaces. A new file gets mode 640 and owner `root:bind`. Before `bind9.config.apply_file` and `bind9.config.apply_views` write, MEHO asks the DNS server for the real path of each file (`realpath -m`, after symlinks) and of the BIND folder, and refuses the write when a file is outside the BIND folder. The write script then checks the same real paths again as root, under the write lock, before it reads or changes a file; this check decides. MEHO now refuses a path that ends in a space or a tab, for `bind9.config.apply_file`, `bind9.config.apply_views` and `bind9.config.show`, with `ConfigPathRejectedError`.

## Action
Check the mode and owner of the key files in the BIND folder (for example `rndc.key`), and set them to mode 640 and owner `root:bind` where needed. The DNS server needs GNU `realpath` with `-m`. No schema action.
