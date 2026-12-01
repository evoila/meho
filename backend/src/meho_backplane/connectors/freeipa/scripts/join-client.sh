#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Join this machine to a FreeIPA domain with a one-time password.
#
# Run it on the new machine with linux.script.run and use_sudo, after
# freeipa.host.create added the host. secret_env brings the one-time
# password from Vault. The arguments are the IPA server, the domain, the
# realm and this machine's host name. docs/cross-repo/freeipa-onboarding.md
# shows the whole call.
#
# The script never prints the password. It keeps the installer's output,
# hides the password in it, and only then prints it. The exit code is the
# installer's: 0 joined, 3 already joined, another number for an error.
# The script itself ends with 2 when an argument or the password is missing.

set -u

if [ "$#" -ne 4 ]; then
  echo "Usage: join-client.sh <IPA server> <domain> <realm> <host name>" >&2
  exit 2
fi

if [ -z "${IPA_OTP:-}" ]; then
  echo "The one-time password is empty. Give it with secret_env, as the FreeIPA onboarding page shows." >&2
  exit 2
fi

rc=0
out=$(ipa-client-install --unattended --server "$1" --domain "$2" --realm "$3" --hostname "$4" --password "$IPA_OTP" </dev/null 2>&1) || rc=$?
out=${out//"$IPA_OTP"/<hidden>}
printf '%s\n' "$out"
exit "$rc"
