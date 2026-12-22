#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Decides, in the `changes` job of ci.yml, which unit test shards run on the
# other runner sites: shards 5-6 on the second site, shard 4 on the third
# site. Writes `second_site=on` or `second_site=` (today's pool), then
# `third_site=on` or `third_site=`, and one notice per site that says why.
#
# A site gets shards only when it has free runners for them. It gets its
# first shards only when the jobs that run there, the jobs that wait for it
# and its first shards of this run are at most its number of runners. It
# also takes its extra shards (shard 3 for the second site, shards 2 and 3
# for the third site) only when the same sum with the extra shards is at
# most that number. Then it writes `second_site_more=on` (or
# `third_site_more=on`) right after `second_site=on`, else
# `second_site_more=`. When both sites have room, shard 3 goes to the third
# site, and `second_site_more` stays empty.
#
# The number of runners of a site is `<site>_runners` below. The repository
# variable of the site (`<site>_runners_variable`) replaces it when it is
# set. A value that is not a whole number keeps the site off.
#
# Every doubt means today's pool, and this script never fails the job. The
# two answers do not depend on each other: each site has its own switch,
# smoke check and queue.
#
# Inputs (environment):
#   MEHO_CI_SECOND_SITE  the repository variable; only `on` switches it on
#   MEHO_CI_THIRD_SITE   the same for the third site
#   MEHO_CI_SECOND_SITE_RUNNERS, MEHO_CI_THIRD_SITE_RUNNERS
#                        the number of runners of each site; empty means
#                        the number in this script
#   EVENT_NAME           github.event_name
#   HEAD_REPO            github.event.pull_request.head.repo.full_name
#   ACTOR                github.actor
#   COVERAGE_LABEL       `false` when the pull request does not have the label
#                        ci-coverage-validate; any other value keeps today's pool
#   RUN_ATTEMPT          github.run_attempt
#   DOCS_ONLY, BACKEND_PYTHON, SINGLE_CONNECTOR, TEST_MAP
#                        the outputs of the `changes` job; a site is used
#                        only when all six shards really run
#   GITHUB_REPOSITORY, GITHUB_OUTPUT, GH_TOKEN  set by the runner
#   HOSTED_WAITING_FILE  optional file path; when set, this script writes the
#                        count of jobs waiting for a GitHub-hosted runner
#                        from the same ci.yml job lists it already reads (zero
#                        extra API reads) so pick_pr_hosted.sh can reuse it.
#
# How it knows a site is online: the job token cannot list self-hosted
# runners (GitHub answers 403), so it reads the run history of the site's
# smoke workflow, which runs on the site twice an hour. Only the newest
# finished smoke run counts, passed or not: when it failed or was cancelled,
# the site is not used, also when an older run passed. A smoke run that
# passed proves that a runner of the site really took a job, when its smoke
# job passed too (see below). GitHub writes that history itself, so the site
# has nothing to upload.
#
# run_started_at, not updated_at: a run can only look older than it is, never
# newer. A smoke run that waited long for a runner counts as old, and then
# the shards stay on today's pool.
#
# How it knows a site is full: it counts the jobs that run at the site and
# the jobs that wait for a runner of the site, with the same reads as
# scripts/ci/second_site_watchdog.sh (the runs of the workflows that use the
# site, then their jobs). When these jobs and the first shards of this run
# are more than the runners of the site, this run stays on today's pool for
# that site. GitHub does not hand out waiting jobs in the order they came
# in, so a run that waits behind a full site can wait a whole shard time,
# about 20 minutes. Of ci.yml it
# reads only the open pull request runs (no other ci.yml run uses a site).
# When both sites are still in the running, one job list gives the count of
# both, so each open run is read once.
#
# The reads have a fixed upper limit, so the picks do not use up the read
# limit of the job token (1,000 reads per hour per repository). When more
# than max_open_runs runs that can use a site are open, it reads the job
# lists of only the max_open_runs newest of them (by created_at). When both
# sites count, the order of the reads gives each a fair share: first the
# runs that both sites need (one read counts for both), then the runs of
# the site with the most running and waiting jobs so far (on the same
# count, the site with fewer runs left to read). A run list
# is read in at most run_pages pages of 100 for ci.yml and one page for a
# smoke workflow. A job list is read in pages of 100, and all job list pages
# of one pick together are at most max_open_runs. A list that goes on after
# that is a doubt. So one pick makes at most
# 2 + run_pages(ci.yml) + 1 + max_open_runs reads for the second site: 13
# with the values below. The third site adds its list of finished smoke runs,
# the jobs of its newest run and its smoke runs: 16 in all when both sites
# are on.
set -uo pipefail

# The job lists of at most this many open runs are read: the newest ones.
max_open_runs=8

max_age_seconds=$((45 * 60))
# Only runs created in the last 3 hours are read. A run of ci.yml uses a
# site only on its first attempt, a few hours after it was created at most
# (see second_site_watchdog.sh), and the smoke checks run twice an hour.
lookback_hours=3
# A run list is read in at most this many pages of 100 for ci.yml (only its
# pull request runs), and in one page for a smoke workflow.
run_pages=2

# The values of each site. The labels and smoke workflows are the same as in
# second_site_watchdog.sh (a test checks this). `smoke_job` is the `name:` of
# the smoke job in the smoke workflow. value() reads them by name.
# shellcheck disable=SC2034
{
  sites=(site2 site3)
  site2_switch="MEHO_CI_SECOND_SITE"
  site2_output="second_site"
  site2_title="Unit shards 5-6"
  site2_shards="shards 5-6 use"
  # The runners of the site, and the variable that may replace the number.
  site2_runners=9
  site2_runners_variable="MEHO_CI_SECOND_SITE_RUNNERS"
  # The first shards of this run (5 and 6) and the extra shards (3).
  site2_first=2
  site2_extra=1
  site2_more_goes="Shard 3 goes"
  site2_more_stays="Shard 3 stays where it runs today"
  site2_name="second"
  site2_label="meho-runners-ci-heavy-site2"
  site2_smoke_workflow="second-site-smoke.yml"
  site2_smoke_job="Smoke check of the second runner site"
  site3_switch="MEHO_CI_THIRD_SITE"
  site3_output="third_site"
  site3_title="Unit shard 4"
  site3_shards="shard 4 uses"
  site3_runners=6
  site3_runners_variable="MEHO_CI_THIRD_SITE_RUNNERS"
  # The first shard of this run (4) and the extra shards (2 and 3).
  site3_first=1
  site3_extra=2
  site3_more_goes="Shards 2 and 3 go"
  site3_more_stays="Shards 2 and 3 stay where they run today"
  site3_name="third"
  site3_label="meho-runners-ci-heavy-site3"
  site3_smoke_workflow="third-site-smoke.yml"
  site3_smoke_job="Smoke check of the third runner site"
}

# Prints the value $2 of site $1, for example `value site2 label`.
value() {
  local key="${1}_${2}"
  printf '%s' "${!key}"
}

# Gives site $1 the answer $2 (`on` or empty) with the reason $3. $4 is the
# answer for its extra shard (`on` or empty), only with the answer `on`.
answer() {
  printf -v "${1}_answer" '%s' "${2}"
  printf -v "${1}_reason" '%s' "${3}"
  printf -v "${1}_more_answer" '%s' "${4:-}"
}

# Prints why a run may not use any site, or nothing when it may. $1 is the
# name of the site, for the text.
shared_rule() {
  local name="$1"
  if [[ "${EVENT_NAME:-}" != "pull_request" ]]; then
    echo "only a pull request run may use the ${name} site (this is ${EVENT_NAME:-an unknown event})"
  elif [[ -z "${HEAD_REPO:-}" || "${HEAD_REPO}" != "${GITHUB_REPOSITORY:-}" ]]; then
    echo "a pull request from a fork never uses the ${name} site"
  # The coverage job joins the coverage files of all shards and works in the
  # checked-out code, so with this label every shard stays on today's pool.
  elif [[ "${COVERAGE_LABEL:-}" != "false" ]]; then
    echo "a pull request with the label ci-coverage-validate keeps all unit shards on today's pool"
  # The token of a Dependabot run cannot cancel a run, so the watchdog could
  # not stop shards that wait on a dead site.
  elif [[ "${ACTOR:-}" == "dependabot[bot]" ]]; then
    echo "a Dependabot run stays on today's pool"
  elif [[ "${RUN_ATTEMPT:-}" != "1" ]]; then
    echo "a re-run always uses today's pool"
  elif [[ "${DOCS_ONLY:-}" != "false" || "${BACKEND_PYTHON:-}" != "true" \
    || -n "${SINGLE_CONNECTOR:-}" || "${TEST_MAP:-}" == "true" ]]; then
    echo "this run does not run all six unit shards"
  fi
}

# Checks the switch, the shared rules and the smoke check of site $1. Returns
# 0 when the site may be used if it is not full, and sets ${1}_age. Else it
# gives the site its answer and returns 1.
check_site() {
  local site="$1" name switch rule variable runners workflow runs newest run_id run_attempt age
  local conclusion jobs
  name="$(value "${site}" name)"
  switch="$(value "${site}" switch)"
  if [[ "${!switch:-}" != "on" ]]; then
    answer "${site}" "" "today's pool: the ${name} runner site is not switched on"
    return 1
  fi
  rule="$(shared_rule "${name}")"
  if [[ -n "${rule}" ]]; then
    answer "${site}" "" "today's pool: ${rule}"
    return 1
  fi
  variable="$(value "${site}" runners_variable)"
  runners="${!variable:-}"
  if [[ -z "${runners}" ]]; then
    runners="$(value "${site}" runners)"
  elif [[ ! "${runners}" =~ ^[0-9]{1,4}$ ]]; then
    answer "${site}" "" "today's pool: the repository variable ${variable} is not a whole number from 0 to 9999, so the number of runners of the ${name} site is not known"
    return 1
  fi
  printf -v "${site}_runner_count" '%s' "$(( 10#${runners} ))"

  workflow="$(value "${site}" smoke_workflow)"
  if ! runs="$(gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/runs?branch=main&status=completed&per_page=10" 2>/dev/null)"; then
    answer "${site}" "" "today's pool: could not read the smoke runs"
    return 1
  fi

  # Prints the id, the attempt, the age in seconds and the conclusion of the
  # newest finished smoke run on main of this repository, passed or not. A
  # newer failed run must win over an older pass. jq's `max_by` so the order
  # of the answer does not matter; two runs that started in the same second
  # are told apart by the run number. Both names must be this repository: two
  # missing names are equal in jq, so comparing them only to each other
  # proves nothing.
  newest="$(jq -er --arg repo "${GITHUB_REPOSITORY:-}" '
    [.workflow_runs[]
     | select(.status == "completed" and .head_branch == "main"
              and $repo != ""
              and .head_repository.full_name == $repo
              and .repository.full_name == $repo)
     | {id, attempt: .run_attempt, conclusion: (.conclusion // "unknown"),
        started: (.run_started_at | fromdateiso8601), run_number: .run_number}]
    | max_by([.started, .run_number]) // empty
    | "\(.id) \(.attempt) \(now - .started | floor) \(.conclusion)"' <<<"${runs}" 2>/dev/null)"
  read -r run_id run_attempt age conclusion <<<"${newest}"

  # Also catches an unreadable answer, no run at all and a time in the future.
  if [[ ! "${run_id:-}" =~ ^[0-9]+$ || ! "${run_attempt:-}" =~ ^[0-9]+$ \
    || ! "${age:-}" =~ ^[0-9]+$ ]]; then
    answer "${site}" "" "today's pool: no finished smoke run that this job can use"
    return 1
  fi
  if [[ "${conclusion}" != "success" ]]; then
    answer "${site}" "" "today's pool: the newest finished smoke run did not pass (it ended as ${conclusion:0:20})"
    return 1
  fi
  if (( age > max_age_seconds )); then
    answer "${site}" "" "today's pool: the newest finished run is ${age} s old (limit ${max_age_seconds} s)"
    return 1
  fi

  # A run can count as passed on GitHub while its smoke job did not run (an
  # older version of the smoke workflow skipped it while the site was off).
  # Only a passed smoke job in that same attempt proves that a runner of the
  # site took a job.
  if ! jobs="$(gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${run_id}/attempts/${run_attempt}/jobs?per_page=100" 2>/dev/null)"; then
    answer "${site}" "" "today's pool: could not read the jobs of the newest finished run"
    return 1
  fi
  if ! jq -e --arg name "$(value "${site}" smoke_job)" \
    'any(.jobs[]; .name == $name and .conclusion == "success")' \
    <<<"${jobs}" >/dev/null 2>&1; then
    answer "${site}" "" "today's pool: the smoke job did not pass in the newest finished run"
    return 1
  fi
  printf -v "${site}_age" '%s' "${age}"
  return 0
}

# Prints the pages of the list at $1 (a URL with per_page=100), one answer
# per page, like `gh api --paginate`, but reads at most $2 pages. $3 is the
# key of the list in each answer. Returns 1 when a read fails or an answer is
# odd, and 2 when the last page it may read is full, so the list may go on.
read_pages() {
  local url="$1" max_pages="$2" key="$3" page answer size
  for (( page = 1; page <= max_pages; page++ )); do
    answer="$(gh api "${url}&page=${page}" 2>/dev/null)" || return 1
    size="$(jq -er --arg key "${key}" \
      '.[$key] | if type == "array" then length else error("not a list") end' \
      <<<"${answer}" 2>/dev/null)" || return 1
    printf '%s\n' "${answer}"
    if (( size < 100 )); then
      return 0
    fi
  done
  return 2
}

# Prints the open runs of a workflow from the pages of its run list ($1), as
# a JSON list of {id, created}. $2 is the event to keep, or empty for all.
# Fails on an answer that is odd, and on an open run whose id is not a
# number: such a run could never be read, so it must not count as read.
open_runs() {
  jq -sec --arg event "$2" '
    if length == 0 then error("no answer") else . end
    | if all(.[]; (.workflow_runs | type) == "array") then . else error("not a list") end
    | [.[].workflow_runs[] | select(.status != "completed")
       | if $event == "" or ((.event | type) == "string" and .event != "") then .
         else error("no event") end
       | select($event == "" or .event == $event)
       | {id: (.id | if type == "number" and . > 0 and . == floor then tostring
                     else error("no id") end),
          created: .created_at}]' <<<"$1" 2>/dev/null
}

# Prints the run whose job list site_waiting reads next, or nothing when no
# site that still counts needs one more. Uses the lists of site_waiting.
# First a run that two sites still need: one read counts for both. Then a
# run of the site with the most running and waiting jobs so far, so a site
# that is nearly full gets the reads it needs to say so. When the sites have
# the same count, the site with fewer runs left to read goes first, so that at least
# one site can finish its count. On a full tie the run number decides: an
# odd number tries the sites from the end of the list, an even number from
# the start, so both sites get a turn across picks. Each site's runs are
# read in the order of its list.
next_run() {
  local run site best="" best_total=-1 best_left=0 count number index
  local -A first=() left=()
  local -a sites_in_turn=("${counted[@]}")
  number="${GITHUB_RUN_NUMBER:-}"
  [[ "${number}" =~ ^[0-9]+$ ]] || number=0
  if (( ${number: -1} % 2 == 1 )); then
    sites_in_turn=()
    for (( index = ${#counted[@]} - 1; index >= 0; index-- )); do
      sites_in_turn+=("${counted[index]}")
    done
  fi
  for run in "${order[@]}"; do
    [[ -z "${taken[${run}]:-}" ]] || continue
    count=0
    for site in ${wanted[${run}]}; do
      if [[ -z "${stopped[${site}]:-}" && -z "${failed[${site}]:-}" ]]; then
        count=$(( count + 1 ))
        left[${site}]=$(( ${left[${site}]:-0} + 1 ))
        [[ -n "${first[${site}]:-}" ]] || first[${site}]="${run}"
      fi
    done
    if (( count > 1 )); then
      printf '%s' "${run}"
      return 0
    fi
  done
  for site in "${sites_in_turn[@]}"; do
    [[ -n "${first[${site}]:-}" ]] || continue
    if (( total[${site}] > best_total \
      || (total[${site}] == best_total && left[${site}] < best_left) )); then
      best="${site}"; best_total="${total[${site}]}"; best_left="${left[${site}]}"
    fi
  done
  [[ -z "${best}" ]] || printf '%s' "${first[${best}]}"
}

# Counts the jobs that run at each site in the list `counting`, and the jobs
# that wait for a runner of it.
# The runs of a site are the open pull request runs of ci.yml and the open
# runs of the site's own smoke workflow; it reads the job lists of only the
# max_open_runs newest of them. A job list that more sites need is read once.
# The order of the reads (see next_run) gives each site a fair share of them.
# Prints a line "<site> <waiting> <running> <read> <open> <listed>" per
# site: the waiting jobs, the running jobs, the runs whose job list it read
# for that site, the open runs of that site and the runs among them whose job
# lists it may read. It stops counting for a site once its running and
# waiting jobs leave no room for the first shards of this run, so then the
# real numbers can be higher. A site it cannot count gets the line "<site> - 1"
# when a read fails or its answer is odd, and "<site> - 2" when a list it
# needs has more pages than the reads that are left. Such a doubt is only
# for the sites that need that list. Returns 1 or 2 the same way when the
# run list of ci.yml, which every site needs, cannot be read.
site_waiting() {
  local since site workflow runs ci_runs picked open listed ids run jobs counts code read_code
  local pages_left="${max_open_runs}" max_pages used labels="" index
  local hosted_waiting=0 ci_read=0 ci_listed=0 hosted_failed="" hosted_count="" ci_ids=""
  local -a numbers=() counted=() order=() needing=()
  local -A total=() waiting_jobs=() running_jobs=() limit=() read_runs=() stopped=() \
    failed=() wanted=() position=() site_open=() site_listed=() taken=() is_ci_run=()
  since="$(jq -nr --argjson h "${lookback_hours}" \
    'now - $h * 3600 | floor | strftime("%Y-%m-%dT%H:%M:%SZ")')" || return 1

  runs="$(read_pages \
    "repos/${GITHUB_REPOSITORY}/actions/workflows/ci.yml/runs?per_page=100&event=pull_request&created=%3E%3D${since}" \
    "${run_pages}" workflow_runs)" || return $?
  ci_runs="$(open_runs "${runs}" pull_request)" || return 1
  if ci_ids="$(jq -er 'map(.id) | join(" ")' <<<"${ci_runs}" 2>/dev/null)"; then
    for run in ${ci_ids}; do
      is_ci_run[${run}]=1
    done
  else
    return 1
  fi
  for site in "${counting[@]}"; do
    workflow="$(value "${site}" smoke_workflow)"
    code=0
    runs="$(read_pages \
      "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/runs?per_page=100&created=%3E%3D${since}" \
      1 workflow_runs)" || code=$?
    if (( code != 0 )); then
      echo "${site} - ${code}"
      continue
    fi
    if ! runs="$(open_runs "${runs}" "")"; then
      echo "${site} - 1"
      continue
    fi
    # The open runs of the site, each once (a run can show on two pages when
    # the list changes between the reads), and the ids of the newest
    # max_open_runs. Above the limit every open run needs a readable created_at.
    if ! picked="$(jq -ser --argjson max "${max_open_runs}" '
      add | reduce .[] as $run ([]; if any(.[]; .id == $run.id) then . else . + [$run] end)
      | length as $open
      | if $open > $max then
          [.[] | .created |= (if type == "string" then fromdateiso8601
                              else error("no time") end)]
          | sort_by(-.created) | .[:$max]
        else . end
      | "\($open) \(length) \(map(.id) | join(" "))"' \
      <<<"${ci_runs}"$'\n'"${runs}" 2>/dev/null)"; then
      echo "${site} - 1"
      continue
    fi
    read -r open listed ids <<<"${picked}"
    if [[ ! "${open}" =~ ^[0-9]+$ || ! "${listed}" =~ ^[0-9]+$ \
      || ! "${ids}" =~ ^[0-9\ ]*$ ]]; then
      echo "${site} - 1"
      continue
    fi
    position[${site}]="${#counted[@]}"
    counted+=("${site}")
    total[${site}]=0
    waiting_jobs[${site}]=0
    running_jobs[${site}]=0
    # The running and waiting jobs that still leave room for the first shards.
    limit[${site}]=$(( $(value "${site}" runner_count) - $(value "${site}" first) ))
    read_runs[${site}]=0
    site_open[${site}]="${open}"
    site_listed[${site}]="${listed}"
    labels+="$(value "${site}" label) "
    for run in ${ids}; do
      if [[ -z "${wanted[${run}]:-}" ]]; then
        order+=("${run}")
        if [[ -n "${is_ci_run[${run}]:-}" ]]; then
          ci_listed=$(( ci_listed + 1 ))
        fi
      fi
      wanted[${run}]+="${site} "
    done
  done
  (( ${#counted[@]} > 0 )) || return 0

  while run="$(next_run)" && [[ -n "${run}" ]]; do
    taken[${run}]=1
    # The sites that still count and need this run.
    needing=()
    for site in ${wanted[${run}]}; do
      if [[ -z "${stopped[${site}]:-}" && -z "${failed[${site}]:-}" ]]; then
        needing+=("${site}")
      fi
    done
    # A job list of 100 or more jobs goes on to a second page. All pages of
    # all job lists together stay within max_open_runs reads.
    if (( pages_left <= 0 )); then
      for site in "${needing[@]}"; do failed[${site}]=2; done
      if [[ -n "${is_ci_run[${run}]:-}" && -z "${hosted_failed}" ]]; then
        hosted_failed=2
      fi
      continue
    fi
    max_pages=$(( pages_left < 2 ? pages_left : 2 ))
    code=0
    jobs="$(read_pages \
      "repos/${GITHUB_REPOSITORY}/actions/runs/${run}/jobs?per_page=100&filter=all" \
      "${max_pages}" jobs)" || code=$?
    read_code="${code}"
    used="$(jq -s length <<<"${jobs}" 2>/dev/null)" || used="${max_pages}"
    (( code == 1 )) && used=$(( used + 1 ))
    pages_left=$(( pages_left - used ))
    # Count waiting GitHub-hosted jobs from the same ci.yml job lists we
    # already fetched (zero extra API reads), isolated so an odd hosted job
    # never breaks the runner-site counts and vice versa.
    if [[ -n "${is_ci_run[${run}]:-}" ]]; then
      if (( read_code != 0 )); then
        [[ -n "${hosted_failed}" ]] || hosted_failed="${read_code}"
      elif [[ -z "${hosted_failed}" ]]; then
        if hosted_count="$(jq -ser '
          if length == 0 then error("no answer") else . end
          | if all(.[]; (.jobs | type) == "array") then . else error("not a list") end
          | [.[].jobs[]
             | if (.status | IN("queued", "waiting", "requested", "pending", "in_progress"))
                  and (if (.labels | type) == "array"
                       then any(.labels[]; type != "string") else true end)
               then error("no labels") else . end
             | select((.labels // [])
                      | (any(. == "self-hosted") | not)
                        and any(test("^(ubuntu|windows|macos)-")))
             | if (.status | IN("queued", "in_progress", "completed", "waiting",
                                "requested", "pending")) then . else error("unknown status") end
             | select(.status | IN("queued", "waiting", "requested", "pending"))]
          | length' <<<"${jobs}" 2>/dev/null)" && [[ "${hosted_count}" =~ ^[0-9]+$ ]]; then
          hosted_waiting=$(( hosted_waiting + 10#${hosted_count} ))
          ci_read=$(( ci_read + 1 ))
        else
          hosted_failed=1
        fi
      fi
    fi
    # A job that waits or runs must have a list of labels, each a text:
    # without one, it could be at any site.
    if (( code == 0 )) && ! counts="$(jq -ser --arg labels "${labels}" '
      ($labels | split(" ") | map(select(. != ""))) as $labels
      | if length == 0 then error("no answer") else . end
      | if all(.[]; (.jobs | type) == "array") then . else error("not a list") end
      | [.[].jobs[]
         | if (.status | IN("queued", "waiting", "requested", "pending", "in_progress"))
              and (if (.labels | type) == "array"
                   then any(.labels[]; type != "string") else true end)
           then error("no labels") else . end] as $jobs
      | [$labels[] as $label
         | [$jobs[]
            | select((.labels // []) | any(. == $label))
            | if (.status | IN("queued", "in_progress", "completed", "waiting",
                               "requested", "pending")) then . else error("unknown status") end]
         | ([.[] | select(.status | IN("queued", "waiting", "requested", "pending"))] | length),
           ([.[] | select(.status == "in_progress")] | length)]
      | join(" ")' <<<"${jobs}" 2>/dev/null)"; then
      code=1
    fi
    if (( code == 0 )); then
      read -ra numbers <<<"${counts}"
      (( ${#numbers[@]} == 2 * ${#counted[@]} )) || code=1
    fi
    for site in "${needing[@]}"; do
      index=$(( 2 * position[${site}] ))
      if (( code != 0 )) || [[ ! "${numbers[index]:-}" =~ ^[0-9]+$ \
        || ! "${numbers[index + 1]:-}" =~ ^[0-9]+$ ]]; then
        failed[${site}]="${code/#0/1}"
        continue
      fi
      waiting_jobs[${site}]=$(( waiting_jobs[${site}] + numbers[index] ))
      running_jobs[${site}]=$(( running_jobs[${site}] + numbers[index + 1] ))
      total[${site}]=$(( waiting_jobs[${site}] + running_jobs[${site}] ))
      read_runs[${site}]=$(( read_runs[${site}] + 1 ))
      if (( total[${site}] > limit[${site}] )); then
        stopped[${site}]=1
      fi
    done
  done
  for site in "${counted[@]}"; do
    if [[ -n "${failed[${site}]:-}" ]]; then
      echo "${site} - ${failed[${site}]}"
    else
      echo "${site} ${waiting_jobs[${site}]} ${running_jobs[${site}]} ${read_runs[${site}]} ${site_open[${site}]} ${site_listed[${site}]}"
    fi
  done
  if [[ -n "${hosted_failed}" ]]; then
    echo "hosted - ${hosted_failed}"
  else
    echo "hosted ${hosted_waiting} ${ci_read} ${ci_listed} $(( ci_read == ci_listed ? 1 : 0 ))"
  fi
}

if [[ -n "${HOSTED_WAITING_FILE:-}" ]]; then
  rm -f -- "${HOSTED_WAITING_FILE}"
fi

counting=()
for site in "${sites[@]}"; do
  printf -v "${site}_answer" '%s' ""
  printf -v "${site}_more_answer" '%s' ""
  if check_site "${site}"; then
    counting+=("${site}")
  fi
done

if (( ${#counting[@]} > 0 )); then
  code=0
  lines="$(site_waiting)" || code=$?
  declare -A waiting=() running=() read_runs=() open_runs=() listed_runs=()
  hosted_a="" hosted_b="" hosted_c="" hosted_d=""
  while read -r key w run r o l; do
    case "${key}" in
      site2|site3)
        waiting[${key}]="${w:-}"; running[${key}]="${run:-}"; read_runs[${key}]="${r:-}"
        open_runs[${key}]="${o:-}"; listed_runs[${key}]="${l:-}" ;;
      hosted)
        hosted_a="${w:-}"; hosted_b="${run:-}"; hosted_c="${r:-}"; hosted_d="${o:-}" ;;
    esac
  done <<<"${lines}"
  if [[ -n "${HOSTED_WAITING_FILE:-}" ]]; then
    if (( code != 0 )); then
      printf 'fail %s\n' "${code}" > "${HOSTED_WAITING_FILE}"
    elif [[ "${hosted_a}" == "-" ]]; then
      printf 'fail %s\n' "${hosted_b:-1}" > "${HOSTED_WAITING_FILE}"
    elif [[ "${hosted_a}" =~ ^[0-9]+$ && "${hosted_b}" =~ ^[0-9]+$ \
      && "${hosted_c}" =~ ^[0-9]+$ && "${hosted_d}" =~ ^[01]$ ]]; then
      printf 'ok %s %s %s %s\n' "${hosted_a}" "${hosted_b}" "${hosted_c}" "${hosted_d}" > "${HOSTED_WAITING_FILE}"
    fi
  fi
  for site in "${counting[@]}"; do
    name="$(value "${site}" name)"
    w="${waiting[${site}]:-}"
    run="${running[${site}]:-}"
    r="${read_runs[${site}]:-}"
    open="${open_runs[${site}]:-}"
    listed="${listed_runs[${site}]:-}"
    failure="${code}"
    if [[ "${w}" == "-" ]]; then
      failure="${run:-1}"
    fi
    if [[ "${failure}" != "0" || ! "${w}" =~ ^[0-9]+$ || ! "${run}" =~ ^[0-9]+$ \
      || ! "${r}" =~ ^[0-9]+$ || ! "${open}" =~ ^[0-9]+$ || ! "${listed}" =~ ^[0-9]+$ ]]; then
      why=""
      if [[ "${failure}" == "2" ]]; then
        why=" (the reads of one pick ran out before every list was read)"
      fi
      answer "${site}" "" "today's pool: could not count the jobs that wait for the ${name} runner site${why}"
      continue
    fi
    if (( r < listed )); then
      seen="${open} runs that can use the site are open (pull request runs of ci.yml and smoke runs); the count stopped early: read ${r} of ${open} open runs"
    else
      seen="${open} runs that can use the site are open (pull request runs of ci.yml and smoke runs), the jobs of the newest ${r} were read"
    fi
    runners="$(value "${site}" runner_count)"
    first="$(value "${site}" first)"
    extra="$(value "${site}" extra)"
    counts="${w} jobs wait there, ${run} jobs run there, and the site has ${runners} runners"
    if (( run + w + first > runners )); then
      answer "${site}" "" "today's pool: the ${name} runner site has no free runner for this run: ${counts}, so with the ${first} first shard(s) of this run more jobs than runners; ${seen}"
      continue
    fi
    age="$(value "${site}" age)"
    reason="$(value "${site}" shards) the ${name} runner site: a smoke check passed there ${age} s ago, and ${counts}; ${seen}"
    if (( run + w + first + extra <= runners )); then
      answer "${site}" "on" "${reason}. $(value "${site}" more_goes) there too: ${run} running, ${w} waiting, ${first} first and ${extra} extra shard(s) of this run fit on ${runners} runners" "on"
    else
      answer "${site}" "on" "${reason}. $(value "${site}" more_stays): ${run} running, ${w} waiting, ${first} first and ${extra} extra shard(s) of this run do not fit on ${runners} runners"
    fi
  done
fi

# Shard 3 goes to the third site first: it has the most room.
if [[ "$(value site2 more_answer)" == "on" && "$(value site3 more_answer)" == "on" ]]; then
  answer site2 "on" "$(value site2 reason). But shard 3 runs on the third site, which takes it first"
fi

for site in "${sites[@]}"; do
  # The extra shard comes after the answer of the site, so a cut-off
  # output never holds `_more=on` without `on` for the site.
  echo "$(value "${site}" output)=$(value "${site}" answer)" >> "${GITHUB_OUTPUT}"
  echo "$(value "${site}" output)_more=$(value "${site}" more_answer)" >> "${GITHUB_OUTPUT}"
  echo "::notice title=$(value "${site}" title)::$(value "${site}" reason)"
done
exit 0
