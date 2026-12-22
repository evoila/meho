#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Decides, in the `changes` job of ci.yml, whether unit test shards 1-3 of a
# pull request run on GitHub-hosted runners (the job python-unit-shard-hosted).
# Writes `pr_hosted=on` to $GITHUB_OUTPUT, or `pr_hosted=` for today's pool,
# and one notice that says why.
#
# With the switch on, hosted runners are used only when at most
# `max_hosted_waiting` jobs wait for a GitHub-hosted runner in the job lists
# that `scripts/ci/pick_second_site.sh` already read. This script makes no
# GitHub API reads of its own; if the site pick did not run or read nothing,
# the answer is today's pool.
#
# Every doubt means today's pool, and this script never fails the job.
#
# Inputs (environment):
#   MEHO_CI_PR_HOSTED    the repository variable; only `on` switches it on
#   EVENT_NAME           github.event_name
#   HEAD_REPO            github.event.pull_request.head.repo.full_name
#   RUN_ATTEMPT          github.run_attempt
#   DOCS_ONLY, BACKEND_PYTHON, SINGLE_CONNECTOR, TEST_MAP
#                        the outputs of the `changes` job; the hosted runners
#                        are used only when all six shards really run
#   HOSTED_WAITING_FILE  file written by `pick_second_site.sh` with the waiting
#                        GitHub-hosted job count from the job lists it read
#   GITHUB_REPOSITORY, GITHUB_OUTPUT  set by the runner
set -uo pipefail

# At most this many jobs may wait for a GitHub-hosted runner in the job lists
# that pick_second_site.sh read.
max_hosted_waiting=3

decide() {
  # $1 = `on` or empty. $2 = why, for the log.
  echo "pr_hosted=${1}" >> "${GITHUB_OUTPUT}"
  echo "::notice title=Unit shards 1-3::${2}"
  exit 0
}

if [[ "${MEHO_CI_PR_HOSTED:-}" != "on" ]]; then
  decide "" "today's pool: GitHub-hosted runners for pull requests are not switched on"
fi
if [[ "${EVENT_NAME:-}" != "pull_request" ]]; then
  decide "" "today's pool: only a pull request run may use GitHub-hosted runners for the unit shards (this is ${EVENT_NAME:-an unknown event})"
fi
if [[ -z "${HEAD_REPO:-}" || "${HEAD_REPO}" != "${GITHUB_REPOSITORY:-}" ]]; then
  decide "" "today's pool: a pull request from a fork keeps today's rule"
fi
if [[ "${RUN_ATTEMPT:-}" != "1" ]]; then
  decide "" "today's pool: a re-run always uses today's pool"
fi
if [[ "${DOCS_ONLY:-}" != "false" || "${BACKEND_PYTHON:-}" != "true" \
  || -n "${SINGLE_CONNECTOR:-}" || "${TEST_MAP:-}" == "true" ]]; then
  decide "" "today's pool: this run does not run all six unit shards"
fi

if [[ -z "${HOSTED_WAITING_FILE:-}" || ! -r "${HOSTED_WAITING_FILE}" ]]; then
  decide "" "today's pool: waiting GitHub-hosted jobs were not counted (the runner-site pick did not run or read nothing)"
fi

line=""
IFS= read -r line < "${HOSTED_WAITING_FILE}" || true
if [[ -z "${line}" ]]; then
  decide "" "today's pool: could not count the jobs that wait for a GitHub-hosted runner"
fi

read -r status field1 field2 field3 field4 extra <<<"${line}"
if [[ "${status}" == "fail" ]]; then
  why=""
  if [[ "${field1}" == "2" ]]; then
    why=" (the reads of one pick ran out before every list was read)"
  fi
  decide "" "today's pool: could not count the jobs that wait for a GitHub-hosted runner${why}"
fi

if [[ "${status}" != "ok" || -n "${extra:-}" \
  || ! "${field1:-}" =~ ^[0-9]+$ || ! "${field2:-}" =~ ^[0-9]+$ \
  || ! "${field3:-}" =~ ^[0-9]+$ || ! "${field4:-}" =~ ^[01]$ ]]; then
  decide "" "today's pool: could not count the jobs that wait for a GitHub-hosted runner"
fi

waiting="$(( 10#${field1} ))"
read_runs="$(( 10#${field2} ))"
listed_runs="$(( 10#${field3} ))"
complete="${field4}"

if (( read_runs == 0 )); then
  decide "" "today's pool: the runner-site pick read no open runs, so waiting GitHub-hosted jobs are not known"
fi
if (( waiting > max_hosted_waiting )); then
  decide "" "today's pool: ${waiting} jobs wait for a GitHub-hosted runner (limit ${max_hosted_waiting})"
fi
if (( complete != 1 )); then
  decide "" "today's pool: could not finish counting the jobs that wait for a GitHub-hosted runner (read ${read_runs} of ${listed_runs} open runs)"
fi

decide "on" "shards 1-3 use GitHub-hosted runners (ubuntu-latest): ${waiting} jobs wait for a GitHub-hosted runner (limit ${max_hosted_waiting}, read ${read_runs} open run(s))"
