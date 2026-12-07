#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# release-test.sh: the steps of the appliance release test (#4816), which
# .github/workflows/release-test-appliance.yml runs on the lab runner. Each
# command does one step, as an admin does it, and prints [ok] or [FAIL].
#
#   import <vm> <ova> <address/prefix> <host name> <admin network>
#       govc import.spec writes the options file of the OVA, wizard.py fills
#       in the wizard fields, govc import.ova imports it, and the VM starts.
#   first-login <address>
#       The first Linux login as admin (first-login.exp) changes the expired
#       wizard password. Then wait until first start is done.
#   root <address> <command>...
#       Run a command as root on the appliance: sudo -S reads the admin
#       password from standard input.
#   admin-network <address> <range>
#       Change the appliance's admin network with meho-host, and answer its
#       question when the new range leaves out this machine. meho-host's
#       output is shown only on a failure, with every IPv4 address hidden.
#   ports <address> <ssh: open|closed>
#       Scan every TCP port from here. Only 80 and 443 may answer, and 22
#       only when it is open for this address; then 22 must refuse a
#       password.
#   no-old-vms
#       Stop when VMs of an earlier test run (meho-release-test-*) are still
#       there: they hold the test addresses.
#   destroy <vm>...
#       Delete the test VMs that exist. A VM that is not there is fine; a
#       failed lookup is not.
#
# Environment: govc's GOVC_* settings; MEHO_TEST_SSH_KEY_FILE (the private
# test key; its public key is next to it as .pub); MEHO_TEST_KNOWN_HOSTS;
# MEHO_ADMIN_OLD_PASSWORD (the wizard password) and MEHO_ADMIN_NEW_PASSWORD;
# for import also MEHO_TEST_NTP, MEHO_TEST_GATEWAY and MEHO_TEST_DNS.
#
# Exit codes: 0 done; 1 a step failed; 2 wrong usage.

set -Eeuo pipefail

HERE=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
readonly HERE
# Tests make these short.
FIRST_LOGIN_WAIT=${MEHO_TEST_FIRST_LOGIN_WAIT:-2400}
FIRST_START_WAIT=${MEHO_TEST_FIRST_START_WAIT:-3600}
POLL=${MEHO_TEST_POLL:-20}
readonly DONE_FILE=/var/lib/meho/firststart.done
readonly FAILED_FILE=/var/lib/meho/firststart/failed

ok() { printf '[ok]   %s\n' "$*"; }
fail() {
    printf '[FAIL] %s\n' "$*" >&2
    exit 1
}
usage() {
    sed -n '/^#   import/,/^# Exit/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2
    exit 2
}

ssh_admin() {
    ssh -i "$MEHO_TEST_SSH_KEY_FILE" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 \
        -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$MEHO_TEST_KNOWN_HOSTS" \
        "admin@$1" "${@:2}"
}

command_import() {
    (($# == 5)) || usage
    local vm=$1 ova=$2 spec options
    work=$(mktemp -d)
    # The options file holds the wizard password. work is global: the trap
    # runs after this function has returned.
    trap 'rm -rf "$work"' EXIT
    spec=$work/spec.json
    options=$work/options.json
    govc import.spec "$ova" >"$spec" || fail "govc import.spec could not read $ova."
    MEHO_TEST_ADDRESS=$3 MEHO_TEST_HOSTNAME=$4 MEHO_TEST_ADMIN_NETWORK=$5 \
        MEHO_TEST_ADMIN_PASSWORD=$MEHO_ADMIN_OLD_PASSWORD \
        MEHO_TEST_SSH_KEY=$(<"$MEHO_TEST_SSH_KEY_FILE.pub") \
        python3 "$HERE/wizard.py" options "$spec" "$vm" >"$options"
    govc import.ova -name "$vm" -options "$options" "$ova" >/dev/null ||
        fail "govc import.ova could not import $ova as $vm."
    govc vm.power -on "$vm" >/dev/null || fail "govc could not power on $vm."
    ok "imported $vm with the wizard fields and powered it on"
}

command_first_login() {
    (($# == 1)) || usage
    local address=$1 rc failed deadline
    # The real time: each try can take its own ten seconds or more.
    deadline=$((SECONDS + FIRST_LOGIN_WAIT))
    # Until first start has made the admin account, SSH lets nobody in.
    while :; do
        rc=0
        "$HERE/first-login.exp" "$address" "$MEHO_TEST_SSH_KEY_FILE" "$MEHO_TEST_KNOWN_HOSTS" || rc=$?
        ((rc == 0)) && break
        ((rc == 1)) || fail "the first login as admin was refused; the line above says why."
        ((SECONDS < deadline)) ||
            fail "admin could not log in over SSH within $((FIRST_LOGIN_WAIT / 60)) minutes. Open the VM console in vCenter and read the first start's [FAIL] line. No [FAIL] line: check that the admin network holds the address this machine's SSH comes from."
        sleep "$POLL"
    done
    ok "the first login changed the expired wizard password"
    deadline=$((SECONDS + FIRST_START_WAIT))
    # /var/lib/meho is for root only, so both files are read through sudo.
    until command_root "$address" test -e "$DONE_FILE"; do
        if failed=$(command_root "$address" cat "$FAILED_FILE" 2>/dev/null) && [[ -n $failed ]]; then
            fail "first start stopped: $failed"
        fi
        ((SECONDS < deadline)) || fail "first start was not done within $((FIRST_START_WAIT / 60)) minutes."
        sleep "$POLL"
    done
    ok "first start is done"
}

command_root() {
    (($# >= 2)) || usage
    local address=$1
    shift
    # -p '' keeps sudo's prompt out of the output. printf %q keeps each
    # argument whole on the far side.
    printf '%s\n' "$MEHO_ADMIN_NEW_PASSWORD" | ssh_admin "$address" "sudo -S -p '' $(printf '%q ' "$@")"
}

command_admin_network() {
    (($# == 2)) || usage
    local out
    # meho-host asks "Type yes" when the new range leaves out the SSH client,
    # and its warning names the address that SSH comes from: a lab address,
    # and the job log is public. So its output is kept, and shown only on a
    # failure, with every IPv4 address hidden.
    # shellcheck disable=SC2016 # $1 is the remote sh's argument
    if ! out=$(command_root "$1" sh -c 'echo yes | meho-host admin-network "$1"' sh "$2" 2>&1); then
        sed -E 's/[0-9]+(\.[0-9]+){3}/<address>/g' <<<"$out" >&2
        fail "meho-host admin-network failed; its output is above, with the addresses hidden."
    fi
    ok "meho-host changed the admin network"
}

command_ports() {
    (($# == 2)) || usage
    local address=$1 ssh=$2 want scan open methods
    case $ssh in
        open) want="22 80 443" ;;
        closed) want="80 443" ;;
        *) usage ;;
    esac
    # A connect scan of every TCP port: it needs no root. Ports the firewall
    # drops show as filtered and are left out by --open.
    scan=$(nmap -Pn -n -sT -p- --open -T4 --max-retries 1 -oG - "$address") ||
        fail "nmap could not scan $address."
    open=$({ grep -o '[0-9]*/open/tcp' <<<"$scan" || true; } | cut -d/ -f1 | sort -n | xargs)
    [[ $open == "$want" ]] ||
        fail "the open TCP ports of $address are '${open:-none}', not '$want'."
    ok "only the TCP ports $want answer"
    [[ $ssh == open ]] || return 0
    # Offer no key: the server's answer lists the ways it would let us in.
    methods=$(ssh -o PubkeyAuthentication=no -o BatchMode=yes -o ConnectTimeout=10 \
        -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
        "admin@$address" true 2>&1 | grep -o 'Permission denied ([^)]*)' || true)
    [[ -n $methods ]] || fail "SSH on $address gave no 'Permission denied' answer without a key."
    [[ $methods != *password* && $methods != *keyboard-interactive* ]] ||
        fail "SSH on $address offers a password login: $methods."
    ok "SSH takes keys only: $methods"
}

command_no_old_vms() {
    (($# == 0)) || usage
    local found
    found=$(govc find -type m -name 'meho-release-test-*') || fail "could not look for old test VMs in vCenter."
    # Names only: the full path names the lab's datacenter and folder.
    [[ -z $found ]] ||
        fail "VMs of an earlier test run are still there: $(awk -F/ '{ print $NF }' <<<"$found" | xargs). They hold the test addresses. Read their console if needed, delete them in vCenter, then run the test again."
    ok "no VMs of an earlier test run"
}

command_destroy() {
    local vm found rc=0
    for vm in "$@"; do
        if ! found=$(govc find -type m -name "$vm"); then
            printf '[FAIL] could not look up %s; check in vCenter that it is gone.\n' "$vm" >&2
            rc=1
        elif [[ -z $found ]]; then
            ok "$vm is not there"
        elif govc vm.destroy "$vm"; then
            ok "deleted $vm"
        else
            printf '[FAIL] could not delete %s; delete it by hand in vCenter.\n' "$vm" >&2
            rc=1
        fi
    done
    return "$rc"
}

main() {
    (($# >= 1)) || usage
    local command=$1
    shift
    case $command in
        import) command_import "$@" ;;
        first-login) command_first_login "$@" ;;
        root) command_root "$@" ;;
        admin-network) command_admin_network "$@" ;;
        no-old-vms) command_no_old_vms "$@" ;;
        ports) command_ports "$@" ;;
        destroy) command_destroy "$@" ;;
        *) usage ;;
    esac
}

main "$@"
