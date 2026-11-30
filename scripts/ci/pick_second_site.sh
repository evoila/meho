#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Decides, in the `changes` job of ci.yml, whether unit test shards 5-6 run
# on the second runner site. Writes `second_site=on` to $GITHUB_OUTPUT, or
# `second_site=` for today's pool, and one notice that says why.
#
# Every doubt means today's pool, and this script never fails the job.
#
# Inputs (environment):
#   MEHO_CI_SECOND_SITE  the repository variable; only `on` switches it on
#   EVENT_NAME           github.event_name
#   HEAD_REPO            github.event.pull_request.head.repo.full_name
#   ACTOR                github.actor
#   COVERAGE_LABEL       `false` when the pull request does not have the label
#                        ci-coverage-validate; any other value keeps today's pool
#   RUN_ATTEMPT          github.run_attempt
#   DOCS_ONLY, BACKEND_PYTHON, SINGLE_CONNECTOR, TEST_MAP
#                        the outputs of the `changes` job; the site is used
#                        only when all six shards really run
#   GITHUB_REPOSITORY, GITHUB_OUTPUT, GH_TOKEN  set by the runner
#
# How it knows the site is online: the job token cannot list self-hosted
# runners (GitHub answers 403), so it reads the run history of the smoke
# workflow, which runs on the site twice an hour. A smoke run that passed
# proves that a runner of the site really took a job, when its smoke job
# passed too (see below). GitHub writes that history itself, so the site has
# nothing to upload.
#
# run_started_at, not updated_at: a run can only look older than it is, never
# newer. A smoke run that waited long for a runner counts as old, and then
# the shards stay on today's pool.
#
# How it knows the site is full: it counts the jobs that already wait for a
# runner of the site, with the same reads as scripts/ci/second_site_watchdog.sh
# (the runs of the workflows that use the site, then their jobs). When more
# than max_waiting jobs wait, this run stays on today's pool. GitHub does not
# hand out waiting jobs in the order they came in, so a long queue can mean a
# much longer wait than its length suggests. It reads only the open
# pull request runs of ci.yml (no other ci.yml run uses the site), and when
# more than max_open_runs of them are open it reads no job list and stays on
# today's pool, so the picks do not use up the read limit of the job token.
set -uo pipefail

# More waiting jobs at the site than this keep the run on today's pool.
max_waiting=3
# More open pull request runs of ci.yml than this keep the run on today's pool.
max_open_runs=8

smoke_workflow="second-site-smoke.yml"
# The `name:` of the smoke job in that workflow.
smoke_job="Smoke check of the second runner site"
max_age_seconds=$((45 * 60))
# The runner label of the second site, and the workflows that name it: the
# same values as in second_site_watchdog.sh (a test checks this).
site_label="meho-runners-ci-heavy-site2"
site_workflows=(ci.yml second-site-smoke.yml)
# Only runs created in the last 3 hours are read. A run of ci.yml uses the
# site only on its first attempt, a few hours after it was created at most
# (see second_site_watchdog.sh), and the smoke check runs twice an hour.
lookback_hours=3

decide() {
  # $1 = `on` or empty. $2 = why, for the log.
  echo "second_site=${1}" >> "${GITHUB_OUTPUT}"
  echo "::notice title=Unit shards 5-6::${2}"
  exit 0
}

if [[ "${MEHO_CI_SECOND_SITE:-}" != "on" ]]; then
  decide "" "today's pool: the second runner site is not switched on"
fi
if [[ "${EVENT_NAME:-}" != "pull_request" ]]; then
  decide "" "today's pool: only a pull request run may use the second site (this is ${EVENT_NAME:-an unknown event})"
fi
if [[ -z "${HEAD_REPO:-}" || "${HEAD_REPO}" != "${GITHUB_REPOSITORY:-}" ]]; then
  decide "" "today's pool: a pull request from a fork never uses the second site"
fi
# The coverage job joins the coverage files of all shards and works in the
# checked-out code, so with this label every shard stays on today's pool.
if [[ "${COVERAGE_LABEL:-}" != "false" ]]; then
  decide "" "today's pool: a pull request with the label ci-coverage-validate keeps all unit shards on today's pool"
fi
# The token of a Dependabot run cannot cancel a run, so the second-site
# watchdog could not stop shards that wait on a dead site.
if [[ "${ACTOR:-}" == "dependabot[bot]" ]]; then
  decide "" "today's pool: a Dependabot run stays on today's pool"
fi
if [[ "${RUN_ATTEMPT:-}" != "1" ]]; then
  decide "" "today's pool: a re-run always uses today's pool"
fi
if [[ "${DOCS_ONLY:-}" != "false" || "${BACKEND_PYTHON:-}" != "true" \
  || -n "${SINGLE_CONNECTOR:-}" || "${TEST_MAP:-}" == "true" ]]; then
  decide "" "today's pool: this run does not run all six unit shards"
fi

if ! runs="$(gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/${smoke_workflow}/runs?branch=main&status=success&per_page=10" 2>/dev/null)"; then
  decide "" "today's pool: could not read the smoke runs"
fi

# Prints the id, the attempt and the age in seconds of the newest smoke run
# that passed on main of this repository. jq's `max_by` so the order of the
# answer does not matter. Both names must be this repository: two missing
# names are equal in jq, so comparing them only to each other proves nothing.
newest="$(jq -er --arg repo "${GITHUB_REPOSITORY:-}" '
  [.workflow_runs[]
   | select(.conclusion == "success" and .head_branch == "main"
            and $repo != ""
            and .head_repository.full_name == $repo
            and .repository.full_name == $repo)
   | {id, attempt: .run_attempt, started: (.run_started_at | fromdateiso8601)}]
  | max_by(.started) // empty
  | "\(.id) \(.attempt) \(now - .started | floor)"' <<<"${runs}" 2>/dev/null)"
read -r run_id run_attempt age <<<"${newest}"

# Also catches an unreadable answer, no run at all and a time in the future.
if [[ ! "${run_id:-}" =~ ^[0-9]+$ || ! "${run_attempt:-}" =~ ^[0-9]+$ \
  || ! "${age:-}" =~ ^[0-9]+$ ]]; then
  decide "" "today's pool: no smoke run passed that this job can use"
fi
if (( age > max_age_seconds )); then
  decide "" "today's pool: the newest smoke pass is ${age} s old (limit ${max_age_seconds} s)"
fi

# A run also counts as passed when its smoke job was skipped (the switch job
# found the variable not exactly `on`). Only a passed smoke job in that same
# attempt proves that a runner of the site took a job.
if ! jobs="$(gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${run_id}/attempts/${run_attempt}/jobs?per_page=100" 2>/dev/null)"; then
  decide "" "today's pool: could not read the jobs of the newest smoke pass"
fi
if ! jq -e --arg name "${smoke_job}" \
  'any(.jobs[]; .name == $name and .conclusion == "success")' \
  <<<"${jobs}" >/dev/null 2>&1; then
  decide "" "today's pool: the smoke job did not pass in the newest smoke pass"
fi

# Prints the number of jobs that wait for a runner of the site, in the runs
# that are not completed of the workflows that use it. Stops counting once
# the count is above max_waiting, so then the real number can be higher.
# Returns 1 when a read fails or its answer is odd. Returns 2, and prints
# the number of open pull request runs of ci.yml, when it is above
# max_open_runs.
site_waiting() {
  local since workflow event runs ids open run jobs count total=0
  since="$(jq -nr --argjson h "${lookback_hours}" \
    'now - $h * 3600 | floor | strftime("%Y-%m-%dT%H:%M:%SZ")')" || return 1
  for workflow in "${site_workflows[@]}"; do
    runs="$(gh api --paginate \
      "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/runs?per_page=100&created=%3E%3D${since}" \
      2>/dev/null)" || return 1
    event=""
    [[ "${workflow}" == "ci.yml" ]] && event="pull_request"
    ids="$(jq -ser --arg event "${event}" '
      if length == 0 then error("no answer") else . end
      | if all(.[]; (.workflow_runs | type) == "array") then . else error("not a list") end
      | [.[].workflow_runs[] | select(.status != "completed")
         | if $event == "" or ((.event | type) == "string" and .event != "") then .
           else error("no event") end
         | select($event == "" or .event == $event) | .id | tostring] | join(" ")' \
      <<<"${runs}" 2>/dev/null)" || return 1
    if [[ -n "${event}" ]]; then
      open="$(wc -w <<<"${ids}")"
      if (( open > max_open_runs )); then
        printf '%d\n' "${open}"
        return 2
      fi
    fi
    for run in ${ids}; do
      [[ "${run}" =~ ^[0-9]+$ ]] || return 1
      jobs="$(gh api --paginate \
        "repos/${GITHUB_REPOSITORY}/actions/runs/${run}/jobs?per_page=100&filter=all" \
        2>/dev/null)" || return 1
      count="$(jq -ser --arg label "${site_label}" '
        if length == 0 then error("no answer") else . end
        | if all(.[]; (.jobs | type) == "array") then . else error("not a list") end
        | [.[].jobs[]
         | select((.labels // []) | any(. == $label))
         | if (.status | IN("queued", "in_progress", "completed", "waiting",
                            "requested", "pending")) then . else error("unknown status") end
         | select(.status == "queued" or .status == "waiting"
                  or .status == "requested" or .status == "pending")]
        | length' <<<"${jobs}" 2>/dev/null)" || return 1
      [[ "${count}" =~ ^[0-9]+$ ]] || return 1
      total=$(( total + count ))
      if (( total > max_waiting )); then
        break 2
      fi
    done
  done
  printf '%s\n' "${total}"
}

waiting="$(site_waiting)"
counted=$?
if (( counted == 2 )) && [[ "${waiting}" =~ ^[0-9]+$ ]]; then
  decide "" "today's pool: the second site is not used because ${waiting} pull request runs of ci.yml are open (limit ${max_open_runs})"
fi
if (( counted != 0 )) || [[ ! "${waiting}" =~ ^[0-9]+$ ]]; then
  decide "" "today's pool: could not count the jobs that wait for the second runner site"
fi
if (( waiting > max_waiting )); then
  decide "" "today's pool: at least ${waiting} jobs already wait for a runner of the second site (limit ${max_waiting})"
fi
decide "on" "shards 5-6 use the second runner site: a smoke check passed there ${age} s ago, and ${waiting} jobs wait there"
