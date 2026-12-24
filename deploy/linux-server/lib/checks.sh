# shellcheck shell=bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Step 1 of install.sh: check the machine (form-2 design, section 5, step 1).
# Each check prints one [ok] or [WARN] line, or stops the script with one
# [FAIL] line that says what to fix. Nothing on the machine changes in this
# step. This file is sourced, not run.

readonly MIN_CPUS=4
# /proc/meminfo shows less than the memory of the machine, because the
# firmware and the kernel keep a part of it. A machine with 8 GB shows about
# 7.5 GiB, so the lowest value that passes is 7 GiB.
readonly MIN_MEMORY_KIB=$((7 * 1024 * 1024))
readonly MIN_MEMORY_TEXT="8 GB"
readonly MIN_DISK_FREE_KIB=$((80 * 1000 * 1000 * 1000 / 1024))
readonly MIN_DISK_FREE_TEXT="80 GB"
readonly OTHER_RUNTIMES=(k3s rke2 kubelet containerd dockerd crio)
# RKE2's inbound ports, and 80 and 443, which RKE2's Traefik takes on the host.
# Canal also listens on every address: flanneld on 8081 and calico-node on
# 9091 (ss -tulpn on the week-4 install, RKE2 v1.37.1+rke2r1, #4741).
readonly REQUIRED_TCP_PORTS=(80 443 6443 9345 10250 2379 2380 2381 9099 8081 9091)
readonly REQUIRED_UDP_PORTS=(8472)
# The ports that parts of RKE2 listen on only on 127.0.0.1, on the same
# install: etcd 2382, containerd 10010, the kubelet 10248, kube-proxy 10249
# and 10256, the controller manager 10257, the cloud controller manager
# 10258 and the scheduler 10259. A program that listens on one of them, on
# any address, takes the port from that part: some parts then do not start,
# others lose their health or metrics endpoint. They never answer from
# another machine, so the port list of the firewall leaves them out.
readonly REQUIRED_LOCAL_TCP_PORTS=(2382 10010 10248 10249 10256 10257 10258 10259)
readonly IPV4_IN_TEXT_RE='([0-9]{1,3}\.){3}[0-9]{1,3}'
# The DNS servers that systemd-resolved asks. It writes the real servers to
# this file, never its own address, where it answers from /etc/hosts too.
readonly DNS_SERVERS_FILE=/run/systemd/resolve/resolv.conf
readonly DNS_REPLY_SECONDS=3
# An IPv6 address, with an interface after it for a link-local one: fe80::1%2.
readonly IPV6_RE='^[0-9A-Fa-f]*:[0-9A-Fa-f:.]*(%[0-9A-Za-z_.-]+)?$'
readonly HOSTNAME_FIX="pass the full DNS name with --hostname, for example --hostname meho.example.com."

check_root() {
    [[ $(id -u) == 0 ]] ||
        fail "install.sh does not run as root." "run it with sudo: sudo ./install.sh"
    ok "running as root"
}

# os_release_value <key>: one value of /etc/os-release, without quotes.
os_release_value() {
    local file="${HOST_ROOT}/etc/os-release"
    [[ -r $file ]] || return 0
    awk -F= -v key="$1" '$1 == key {
        value = substr($0, length(key) + 2)
        gsub(/^["\047]|["\047]$/, "", value)
        print value
        exit
    }' "$file"
}

check_os() {
    local arch id version name
    arch=$(uname -m)
    [[ $arch == x86_64 ]] ||
        fail "This machine is $arch. MEHO runs only on x86-64." "use an x86-64 machine."
    [[ -d ${HOST_ROOT}/run/systemd/system ]] ||
        fail "This machine does not run systemd." \
            "use a Linux that starts with systemd, for example Ubuntu 24.04 LTS."
    id=$(os_release_value ID)
    version=$(os_release_value VERSION_ID)
    name=$(os_release_value PRETTY_NAME)
    if [[ $id == ubuntu && $version == 24.04 ]]; then
        ok "${name:-Ubuntu 24.04 LTS} on x86-64 with systemd"
    else
        warn "${name:-This Linux} is not tested with MEHO. Ubuntu 24.04 LTS is tested. The install goes on."
    fi
}

# check_download <download dir> <file>...: every listed file is next to
# install.sh.
check_download() {
    local download_dir=$1 file missing=()
    shift
    for file in "$@"; do
        [[ -f $download_dir/$file ]] || missing+=("$file")
    done
    if ((${#missing[@]} > 0)); then
        fail "The download is not complete. Missing: $(join_by ', ' "${missing[@]}")." \
            "unpack the whole download again, and run install.sh from its folder."
    fi
    ok "the download is complete"
}

check_cpus() {
    local cpus
    cpus=$(getconf _NPROCESSORS_ONLN)
    if ! [[ $cpus =~ ^[0-9]+$ ]] || ((cpus < MIN_CPUS)); then
        fail "This machine has $cpus processors. MEHO needs at least $MIN_CPUS." \
            "give the machine at least $MIN_CPUS processors."
    fi
    ok "$cpus processors (at least $MIN_CPUS)"
}

kib_to_gib() { awk -v kib="$1" 'BEGIN { printf "%.1f", kib / 1048576 }'; }

kib_to_gb() { awk -v kib="$1" 'BEGIN { printf "%.0f", kib * 1024 / 1e9 }'; }

check_memory() {
    local kib
    kib=$(awk '$1 == "MemTotal:" { print $2; exit }' "${HOST_ROOT}/proc/meminfo")
    if ! [[ $kib =~ ^[0-9]+$ ]] || ((kib < MIN_MEMORY_KIB)); then
        fail "This machine has $(kib_to_gib "$kib") GiB of memory. MEHO needs a machine with at least $MIN_MEMORY_TEXT." \
            "give the machine at least $MIN_MEMORY_TEXT of memory."
    fi
    ok "$(kib_to_gib "$kib") GiB of memory (the machine needs at least $MIN_MEMORY_TEXT)"
}

check_disk() {
    local kib
    kib=$(df -P -k "${HOST_ROOT}/var/lib" | awk 'NR == 2 { print $4 }')
    if ! [[ $kib =~ ^[0-9]+$ ]] || ((kib < MIN_DISK_FREE_KIB)); then
        fail "/var/lib has $(kib_to_gb "$kib") GB free. MEHO needs at least $MIN_DISK_FREE_TEXT free there." \
            "make the file system of /var/lib larger, or free space in it."
    fi
    ok "$(kib_to_gb "$kib") GB free for /var/lib (at least $MIN_DISK_FREE_TEXT)"
}

check_no_other_runtime() {
    local name found=() names
    for name in "${OTHER_RUNTIMES[@]}"; do
        if command -v "$name" >/dev/null 2>&1 || pgrep -x "$name" >/dev/null 2>&1; then
            found+=("$name")
        fi
    done
    if ((${#found[@]} > 0)); then
        names=$(join_by ', ' "${found[@]}")
        fail "Another Kubernetes or container runtime is on this machine: $names." \
            "use a clean machine, or remove $names first."
    fi
    ok "no other Kubernetes or container runtime"
}

# listening_ports <tcp|udp>: the local ports that sockets of this kind listen on.
listening_ports() {
    local kind=-t
    if [[ $1 == udp ]]; then
        kind=-u
    fi
    ss -H -l -n "$kind" | awk '{ count = split($4, part, ":"); print part[count] }' | sort -u
}

check_ports() {
    local tcp udp port busy=()
    tcp=$(listening_ports tcp)
    udp=$(listening_ports udp)
    for port in "${REQUIRED_TCP_PORTS[@]}" "${REQUIRED_LOCAL_TCP_PORTS[@]}"; do
        if grep -qxF -- "$port" <<<"$tcp"; then
            busy+=("$port/tcp")
        fi
    done
    for port in "${REQUIRED_UDP_PORTS[@]}"; do
        if grep -qxF -- "$port" <<<"$udp"; then
            busy+=("$port/udp")
        fi
    done
    if ((${#busy[@]} > 0)); then
        fail "Ports that RKE2 needs are in use: $(join_by ', ' "${busy[@]}")." \
            "stop the programs that use them. 'ss -tulpn' shows which programs they are."
    fi
    ok "the ports RKE2 needs are free: TCP $(join_by ', ' "${REQUIRED_TCP_PORTS[@]}" "${REQUIRED_LOCAL_TCP_PORTS[@]}"); UDP $(join_by ', ' "${REQUIRED_UDP_PORTS[@]}")"
}

check_clock() {
    local synchronised
    synchronised=$(timedatectl show --property=NTPSynchronized --value 2>/dev/null || true)
    [[ $synchronised == yes ]] ||
        fail "The clock of this machine is not synchronised." \
            "turn on time sync with chrony or systemd-timesyncd (for example: timedatectl set-ntp true), and check that the time server answers."
    ok "the clock is synchronised"
}

# is_fqdn <name>: true for a full DNS name with at least two labels, such as
# meho.example.com. The last label must hold a letter, so an address is not a name.
is_fqdn() {
    local name=$1
    local label='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
    local fqdn_re="^(${label}\\.)+${label}\$"
    ((${#name} <= 253)) && [[ $name =~ $fqdn_re ]] && [[ ${name##*.} =~ [a-z] ]]
}

check_hostname() {
    local name=$1
    [[ -n $name ]] ||
        fail "The full name of this machine is not known." "$HOSTNAME_FIX"
    is_fqdn "$name" ||
        fail "The host name '$name' is not a fully qualified DNS name." "$HOSTNAME_FIX"
    ok "$name is a fully qualified name"
}

# is_own_host_name <name>: true when the name is the host name of this
# machine, as "hostname" or "hostname -f" gives it. Upper and lower case and
# a final dot make no difference.
is_own_host_name() {
    local name=${1%.} own
    for own in "$(hostname 2>/dev/null || true)" "$(hostname -f 2>/dev/null || true)"; do
        own=${own%.}
        if [[ ${own,,} == "${name,,}" ]]; then
            return 0
        fi
    done
    return 1
}

# dns_servers: the addresses of the DNS servers that systemd-resolved asks,
# IPv4 and IPv6, one per line, in the order of its file. The address becomes
# a part of a /dev/udp path, and bash looks up a name there. So a line that
# holds no plain address is left out.
dns_servers() {
    local file="${HOST_ROOT}${DNS_SERVERS_FILE}" keyword server
    [[ -r $file ]] || return 0
    while read -r keyword server _; do
        if [[ $keyword == nameserver ]] && { is_ipv4 "$server" || [[ $server =~ $IPV6_RE ]]; }; then
            printf '%s\n' "$server"
        fi
    done <"$file"
}

# dns_port: 53. Only a test can name another port: MEHO_TEST_DNS_PORT counts
# only together with MEHO_TEST_ROOT, which is not set on a real machine.
dns_port() {
    if [[ -n $HOST_ROOT ]]; then
        printf '%s' "${MEHO_TEST_DNS_PORT:-53}"
    else
        printf 53
    fi
}

# dns_query <name>: a DNS query for the type A records of the name, as decimal
# byte values, because a bash string cannot hold a zero byte (RFC 1035,
# section 4.1). It holds a random id, the flag "recursion desired", the count
# of one question, and the question: the name, type A (1), class IN (1).
dns_query() {
    local bytes labels label position value
    read -r -a bytes <<<"$(od -An -N2 -tu1 /dev/urandom)"
    bytes+=(1 0 0 1 0 0 0 0 0 0)
    IFS=. read -r -a labels <<<"${1,,}"
    for label in "${labels[@]}"; do
        bytes+=("${#label}")
        for ((position = 0; position < ${#label}; position++)); do
            printf -v value '%d' "'${label:position:1}"
            bytes+=("$value")
        done
    done
    bytes+=(0 0 1 0 1)
    printf '%s\n' "${bytes[*]}"
}

# ask_dns_server <address> <query>: send the query to the server over UDP and
# print the bytes of one reply as decimal values. It prints nothing when no
# reply comes in time or the server cannot be reached.
ask_dns_server() {
    local bytes packet port
    port=$(dns_port)
    read -r -a bytes <<<"$2"
    printf -v packet '\\x%02x' "${bytes[@]}"
    {
        # The query must leave in one write, because each write to the socket
        # is a packet of its own. bash's printf starts a new write after every
        # byte 10, and a label with 10 letters has that byte. So dd collects
        # the whole query first. A reply has at most 512 bytes, because the
        # query does not allow more (RFC 1035, section 4.2.1).
        printf '%b' "$packet" | dd bs=512 iflag=fullblock status=none >&3
        timeout "$DNS_REPLY_SECONDS" dd bs=512 count=1 status=none <&3 | od -An -v -tu1
    } 2>/dev/null 3<>"/dev/udp/$1/$port" || true
}

# dns_reply_addresses <query>: read the bytes of a DNS reply, and print every
# address of a type A record in its answer section, one per line. Exit code 0
# means that the server answered the query, also when it says that the name or
# the record does not exist. Exit code 1 means that this is no answer: no
# reply, another id or question, a broken or cut reply, or an error of the
# server such as SERVFAIL or REFUSED.
#
# The reply comes from the network, so no count or length in it is trusted.
# The names of the records are only stepped over: every type A record counts,
# also after a CNAME. A compression pointer is the end of a name in its place.
# It must point back, and the code never goes to where it points, so pointers
# cannot make a loop.
dns_reply_addresses() {
    awk -v query="$1" '
        function number(at) { return byte[at] * 256 + byte[at + 1] }
        # The place after the name that starts at this place, or -1.
        function after_name(at) {
            while (at < size) {
                if (byte[at] == 0) return at + 1
                if (byte[at] >= 192)
                    return (at + 1 < size && number(at) - 49152 < at) ? at + 2 : -1
                if (byte[at] > 63) return -1
                at += byte[at] + 1
            }
            return -1
        }
        { for (i = 1; i <= NF; i++) byte[size++] = $i }
        END {
            asked = split(query, sent, " ")
            if (size < asked || byte[0] != sent[1] || byte[1] != sent[2]) exit 1
            # A reply (128) to a standard query (0 in the next four bits)
            # that is not cut (2).
            if (byte[2] < 128 || byte[2] >= 136 || int(byte[2] / 2) % 2) exit 1
            if (number(4) != 1) exit 1
            for (at = 12; at < asked; at++) {
                same = byte[at]
                if (same >= 65 && same <= 90) same += 32
                if (same != sent[at + 1]) exit 1
            }
            code = byte[3] % 16
            if (code == 3) exit 0
            if (code != 0) exit 1
            for (left = number(6); left > 0; left--) {
                at = after_name(at)
                if (at < 0 || at + 10 > size) exit 1
                type = number(at)
                class = number(at + 2)
                bytes = number(at + 8)
                at += 10
                if (at + bytes > size) exit 1
                if (type == 1 && class == 1) {
                    if (bytes != 4) exit 1
                    found = found byte[at] "." byte[at + 1] "." byte[at + 2] "." byte[at + 3] "\n"
                }
                at += bytes
            }
            printf "%s", found
        }'
}

# ask_dns_servers <name>: ask the DNS servers of the machine directly, one
# after the other. The first server that answers decides, also when its answer
# is that there is no record. A server that gives no answer is passed over.
ask_dns_servers() {
    local servers server query addresses
    servers=$(dns_servers)
    [[ -n $servers ]] || return 0
    while IFS= read -r server; do
        query=$(dns_query "$1")
        if addresses=$(ask_dns_server "$server" "$query" | dns_reply_addresses "$query"); then
            printf '%s\n' "$addresses"
            return 0
        fi
    done <<<"$servers"
}

# dns_addresses <name>: the IPv4 addresses that DNS gives for the name, one
# per line. An entry in /etc/hosts must not count. systemd-resolved answers
# from /etc/hosts too, so resolvectl asks with --synthesize=no. Without
# systemd-resolved, getent asks only the "dns" source of the name service.
# From systemd 256 on, systemd-resolved never sends a query for the host name
# of the machine itself to a DNS server, so resolvectl finds nothing for it.
# The DNS servers are then asked directly.
dns_addresses() {
    local name=$1 addresses
    if systemctl is-active --quiet systemd-resolved 2>/dev/null; then
        addresses=$(resolvectl query --legend=no --synthesize=no --cache=no -4 "$name" 2>/dev/null |
            sed -e 's/^[^ ]*: //' -e 's/([^)]*)//g' |
            grep -oE "$IPV4_IN_TEXT_RE" || true)
        if [[ -z $addresses ]] && is_own_host_name "$name"; then
            addresses=$(ask_dns_servers "$name")
        fi
        if [[ -n $addresses ]]; then
            sort -u <<<"$addresses"
        fi
    else
        getent -s dns ahostsv4 "$name" 2>/dev/null | awk '{ print $1 }' | sort -u || true
    fi
}

machine_addresses() {
    ip -4 -o addr show scope global | awk '{ split($4, part, "/"); print part[1] }' | sort -u
}

# check_dns <name> <public address or empty> [<update 0|1>]: the name resolves
# through DNS, to an address of this machine or to the --public-address. An
# update keeps the answers of the install and refuses --public-address, so
# its fix names only the DNS record.
check_dns() {
    local name=$1 public_address=$2 update=${3:-0} addresses shown local_addresses address
    addresses=$(dns_addresses "$name")
    [[ -n $addresses ]] ||
        fail "$name does not resolve through DNS. An entry in /etc/hosts does not count." \
            "create a DNS A record for $name that points to this machine."
    shown=${addresses//$'\n'/, }
    ok "$name resolves through DNS to $shown"
    if [[ -n $public_address ]]; then
        if ! grep -qxF -- "$public_address" <<<"$addresses"; then
            if ((update)); then
                fail "$name resolves to $shown, not to the address the install was given with --public-address ($public_address)." \
                    "correct the DNS record so that it points to $public_address. An update keeps the answers of the install."
            fi
            fail "$name resolves to $shown, not to the address given with --public-address ($public_address)." \
                "correct the DNS record, or pass the address it points to with --public-address."
        fi
        ok "$name points to the address given with --public-address"
        return 0
    fi
    local_addresses=$(machine_addresses)
    while IFS= read -r address; do
        if grep -qxF -- "$address" <<<"$local_addresses"; then
            ok "$address is an address of this machine"
            return 0
        fi
    done <<<"$addresses"
    if ((update)); then
        fail "$name resolves to $shown, which is not an address of this machine." \
            "correct the DNS record so that it points to an address of this machine. An update keeps the answers of the install and takes no --public-address."
    fi
    fail "$name resolves to $shown, which is not an address of this machine." \
        "correct the DNS record. Behind address translation in your network, pass the translated address with --public-address."
}

# machine_networks: the IPv4 ranges of this machine's addresses and routes,
# one per line. The default route is left out, because it covers every address.
machine_networks() {
    ip -4 -o addr show | awk '{ print $4 }'
    ip -4 route show | awk '
        { destination = ($1 ~ /^(unicast|local|broadcast|multicast|throw|unreachable|prohibit|blackhole|nat)$/) ? $2 : $1 }
        destination != "default" { print destination }'
}

check_ranges() {
    local cluster_cidr=$1 service_cidr=$2 networks network
    if cidrs_overlap "$cluster_cidr" "$service_cidr"; then
        fail "The pod range $cluster_cidr and the service range $service_cidr overlap." \
            "choose two separate ranges with --cluster-cidr and --service-cidr."
    fi
    networks=$(machine_networks)
    while IFS= read -r network; do
        is_ipv4 "${network%/*}" || continue
        if cidrs_overlap "$cluster_cidr" "$network"; then
            fail "The pod range $cluster_cidr overlaps $network, an address or a route of this machine." \
                "choose a free range with --cluster-cidr."
        fi
        if cidrs_overlap "$service_cidr" "$network"; then
            fail "The service range $service_cidr overlaps $network, an address or a route of this machine." \
                "choose a free range with --service-cidr."
        fi
    done <<<"$networks"
    ok "the pod range $cluster_cidr and the service range $service_cidr are free on this machine"
}
