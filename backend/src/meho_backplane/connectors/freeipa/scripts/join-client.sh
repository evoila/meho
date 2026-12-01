#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Join this machine to a FreeIPA domain with a one-time password.
#
# Run it on the new machine with linux.script.run and use_sudo, after
# freeipa.host.create added the host. env gives the IPA server, the domain,
# the realm and this machine's host name: the approval card shows these
# values, so the approver sees where the password goes. secret_env brings
# the one-time password from Vault. docs/cross-repo/freeipa-onboarding.md
# shows the whole call.
#
# The script never prints the password. It keeps the installer's output,
# hides the password in it, and only then prints it. The exit code is the
# installer's: 0 joined, 3 already joined, another number for an error.
# The script itself ends with 2 when a value or the password is missing.

set -u

if [ -z "${IPA_SERVER:-}" ] || [ -z "${IPA_DOMAIN:-}" ] || [ -z "${IPA_REALM:-}" ] || [ -z "${IPA_HOSTNAME:-}" ]; then
  echo "Give IPA_SERVER, IPA_DOMAIN, IPA_REALM and IPA_HOSTNAME in env, as the FreeIPA onboarding page shows." >&2
  exit 2
fi

if [ -z "${IPA_OTP:-}" ]; then
  echo "The one-time password is empty. Give it with secret_env, as the FreeIPA onboarding page shows." >&2
  exit 2
fi

rc=0
out=$(ipa-client-install --unattended --server "$IPA_SERVER" --domain "$IPA_DOMAIN" --realm "$IPA_REALM" --hostname "$IPA_HOSTNAME" --password "$IPA_OTP" </dev/null 2>&1) || rc=$?
out=${out//"$IPA_OTP"/<hidden>}
printf '%s\n' "$out"
exit "$rc"
