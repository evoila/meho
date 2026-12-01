## Note
linux.file.read and linux.log.tail also refuse these files: everything under /etc/openvpn, /etc/vault.d, /var/lib/vault, /etc/apt/auth.conf.d, /etc/credstore and /run/credstore, /etc/apt/auth.conf, /etc/nslcd.conf, /etc/mysql/debian.cnf, the container config.json files under /run/containerd/io.containerd.runtime.v2.task and /run/k3s/containerd, /var/lib/rabbitmq/.erlang.cookie and /var/lib/kubelet/config.json. In every text answer, a line that starts with `bindpw` or `rootpw` has the rest of the line hidden. A knowledge page with a placeholder after `bindpw` or `rootpw` and a comment on the same line is skipped at import; take the comment out or move it to its own line.

## Action
None. A check or a script that reads one of these files gets an error. Read the setting you need with a command on the host, or read another file that holds no secret.
