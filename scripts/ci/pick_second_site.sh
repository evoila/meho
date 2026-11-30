#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Decides, in the `changes` job of ci.yml, which unit test shards run on the
# other runner sites: shards 5-6 on the second site, shard 4 on the third
# site. Writes `second_site=on` or `second_site=` (today's pool), then
# `third_site=on` or `third_site=`, and one notice per site that says why.
#
# A site that is picked can take one more shard: shard 3 for the second
# site, shard 2 for the third site. It takes it only when its queue also has
# room for it by the same rule: its first shards count as jobs that wait in
# front of the extra shard, so the waiting jobs plus its first shards must
# be at most max_waiting. Then it writes `second_site_more=on` (or
# `third_site_more=on`) right after `second_site=on`, else
# `second_site_more=`. So the second site takes its extra shard only when at
# most 1 job waits there, the third site when at most 2 wait.
#
# Every doubt means today's pool, and this script never fails the job. The
# two answers do not depend on each other: each site has its own switch,
# smoke check and queue.
#
# A merge-queue run can use a site too, by the same rules, but only when both
# switches of the site are `on`: the site's own switch and its switch for
# merge-queue runs (MEHO_CI_QUEUE_SECOND_SITE, MEHO_CI_QUEUE_THIRD_SITE).
# Switching off the site's own switch stops the site for every run at once. It sends at most QUEUE_SITE_SHARDS shards to each site, in the
# order of `queue_order` below. With 1, the second site runs shard 6
# alone: then the script writes `second_site_one=on` after
# `second_site=on`. The third site runs shard 4, its usual first shard.
#
# Inputs (environment):
#   MEHO_CI_SECOND_SITE  the repository variable; only `on` switches it on
#   MEHO_CI_THIRD_SITE   the same for the third site
#   MEHO_CI_QUEUE_SECOND_SITE, MEHO_CI_QUEUE_THIRD_SITE
#                        the switches of the sites for merge-queue runs;
#                        only `on` switches one on
#   QUEUE_SITE_SHARDS    how many unit shards a merge-queue run may send to
#                        each site: a whole number from 1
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
#
# How it knows a site is online: the job token cannot list self-hosted
# runners (GitHub answers 403), so it reads the run history of the site's
# smoke workflow, which runs on the site twice an hour. A smoke run that
# passed proves that a runner of the site really took a job, when its smoke
# job passed too (see below). GitHub writes that history itself, so the site
# has nothing to upload.
#
# run_started_at, not updated_at: a run can only look older than it is, never
# newer. A smoke run that waited long for a runner counts as old, and then
# the shards stay on today's pool.
#
# How it knows a site is full: it counts the jobs that already wait for a
# runner of the site, with the same reads as scripts/ci/second_site_watchdog.sh
# (the runs of the workflows that use the site, then their jobs). When more
# than max_waiting jobs wait, this run stays on today's pool for that site.
# GitHub does not hand out waiting jobs in the order they came in, so a long
# queue can mean a much longer wait than its length suggests. Of ci.yml it
# reads only the open pull request runs, and also the open merge-queue runs
# when a switch for merge-queue runs is on (no other ci.yml run uses a site).
# When both sites are still in the running, one job list gives the count of
# both, so each open run is read once.
#
# The reads have a fixed upper limit, so the picks do not use up the read
# limit of the job token (1,000 reads per hour per repository). When more
# than max_open_runs runs that can use a site are open, it reads the job
# lists of only the max_open_runs newest of them (by created_at). When both
# sites count, the order of the reads gives each a fair share: first the
# runs that both sites need (one read counts for both), then the runs of
# the site with the most waiting jobs so far (on the same count, the site
# with fewer runs left to read). A run list
# is read in at most run_pages pages of 100 for ci.yml and one page for a
# smoke workflow. A job list is read in pages of 100, and all job list pages
# of one pick together are at most max_open_runs. A list that goes on after
# that is a doubt. So one pick makes at most
# 2 + run_pages(ci.yml) + 1 + max_open_runs reads for the second site: 13
# with the values below. The third site adds its smoke pass, the jobs of that
# pass and its smoke runs: 16 in all when both sites are on. A switch for
# merge-queue runs that is on adds one page of the merge-queue runs of
# ci.yml: 17 in all.
set -uo pipefail

# More waiting jobs at a site than this keep the run on today's pool.
max_waiting=3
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
  site2_queue_switch="MEHO_CI_QUEUE_SECOND_SITE"
  # The shards of the site in the order a merge-queue run sends them: the
  # first shards, then the extra shard. `one` is the output for one shard
  # only, when the site has more than one first shard.
  site2_queue_order="6 5 3"
  site2_one="second_site_one"
  site2_output="second_site"
  site2_title="Unit shards 5-6"
  site2_shards="shards 5-6 use"
  site2_first=2
  site2_more="shard 3"
  site2_name="second"
  site2_label="meho-runners-ci-heavy-site2"
  site2_smoke_workflow="second-site-smoke.yml"
  site2_smoke_job="Smoke check of the second runner site"
  site3_switch="MEHO_CI_THIRD_SITE"
  site3_queue_switch="MEHO_CI_QUEUE_THIRD_SITE"
  site3_queue_order="4 2"
  site3_one=""
  site3_output="third_site"
  site3_title="Unit shard 4"
  site3_shards="shard 4 uses"
  site3_first=1
  site3_more="shard 2"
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
  printf -v "${1}_one_answer" '%s' ""
}

# Cuts the answer `on` of site $1 down to QUEUE_SITE_SHARDS shards, for a
# merge-queue run (check_site has checked the number). The shards go in the
# order of `queue_order`. Fewer shards than its first shards means one shard
# (the only smaller step there is): then its output `one` says `on`.
queue_cut() {
  local site="$1" first count shards=""
  local -a order
  read -ra order <<<"$(value "${site}" queue_order)"
  first="$(value "${site}" first)"
  count="${first}"
  [[ "$(value "${site}" more_answer)" != "on" ]] || count=$(( first + 1 ))
  if (( QUEUE_SITE_SHARDS < first )); then
    printf -v "${site}_more_answer" '%s' ""
    printf -v "${site}_one_answer" '%s' "on"
    count=1
  elif (( QUEUE_SITE_SHARDS < count )); then
    printf -v "${site}_more_answer" '%s' ""
    count="${first}"
  fi
  shards="${order[*]:0:count}"
  printf -v "${site}_reason" '%s' "merge queue: shard(s) ${shards// /, } of this run use the $(value "${site}" name) runner site, at most ${QUEUE_SITE_SHARDS} per site: $(value "${site}" why)"
}

# Prints why a run may not use any site, or nothing when it may. $1 is the
# name of the site, for the text.
shared_rule() {
  local name="$1"
  if [[ "${EVENT_NAME:-}" != "pull_request" && "${EVENT_NAME:-}" != "merge_group" ]]; then
    echo "only a pull request run or a merge-queue run may use the ${name} site (this is ${EVENT_NAME:-an unknown event})"
  # A merge-queue run is always a run of this repository.
  elif [[ "${EVENT_NAME}" == "pull_request" \
    && ( -z "${HEAD_REPO:-}" || "${HEAD_REPO}" != "${GITHUB_REPOSITORY:-}" ) ]]; then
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
  local site="$1" name switch rule workflow runs newest run_id run_attempt age jobs
  name="$(value "${site}" name)"
  # The site's own switch counts for every run, also a merge-queue run.
  switch="$(value "${site}" switch)"
  if [[ "${!switch:-}" != "on" ]]; then
    answer "${site}" "" "today's pool: the ${name} runner site is not switched on"
    return 1
  fi
  if [[ "${EVENT_NAME:-}" == "merge_group" ]]; then
    switch="$(value "${site}" queue_switch)"
    if [[ "${!switch:-}" != "on" ]]; then
      answer "${site}" "" "today's pool: the ${name} runner site is not switched on for merge-queue runs"
      return 1
    fi
    if [[ ! "${QUEUE_SITE_SHARDS:-}" =~ ^[1-9][0-9]{0,2}$ ]]; then
      answer "${site}" "" "today's pool: the number of unit shards a merge-queue run may send to a site is not a whole number from 1 ('${QUEUE_SITE_SHARDS:-}')"
      return 1
    fi
  fi
  rule="$(shared_rule "${name}")"
  if [[ -n "${rule}" ]]; then
    answer "${site}" "" "today's pool: ${rule}"
    return 1
  fi

  workflow="$(value "${site}" smoke_workflow)"
  if ! runs="$(gh api "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/runs?branch=main&status=success&per_page=10" 2>/dev/null)"; then
    answer "${site}" "" "today's pool: could not read the smoke runs"
    return 1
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
    answer "${site}" "" "today's pool: no smoke run passed that this job can use"
    return 1
  fi
  if (( age > max_age_seconds )); then
    answer "${site}" "" "today's pool: the newest smoke pass is ${age} s old (limit ${max_age_seconds} s)"
    return 1
  fi

  # A run also counts as passed when its smoke job was skipped (the switch job
  # found the variable not exactly `on`). Only a passed smoke job in that same
  # attempt proves that a runner of the site took a job.
  if ! jobs="$(gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${run_id}/attempts/${run_attempt}/jobs?per_page=100" 2>/dev/null)"; then
    answer "${site}" "" "today's pool: could not read the jobs of the newest smoke pass"
    return 1
  fi
  if ! jq -e --arg name "$(value "${site}" smoke_job)" \
    'any(.jobs[]; .name == $name and .conclusion == "success")' \
    <<<"${jobs}" >/dev/null 2>&1; then
    answer "${site}" "" "today's pool: the smoke job did not pass in the newest smoke pass"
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
# run of the site with the most waiting jobs so far, so a site that is
# nearly full gets the reads it needs to say so. When the sites have the same
# count, the site with fewer runs left to read goes first, so that at least
# one site can finish its count. Each site's runs are read in the order of
# its list.
next_run() {
  local run site best="" best_total=-1 best_left=0 count
  local -A first=() left=()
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
  for site in "${counted[@]}"; do
    [[ -n "${first[${site}]:-}" ]] || continue
    if (( total[${site}] > best_total \
      || (total[${site}] == best_total && left[${site}] < best_left) )); then
      best="${site}"; best_total="${total[${site}]}"; best_left="${left[${site}]}"
    fi
  done
  [[ -z "${best}" ]] || printf '%s' "${first[${best}]}"
}

# Counts the jobs that wait for a runner of each site in the list `counting`.
# The runs of a site are the open pull request runs of ci.yml and the open
# runs of the site's own smoke workflow; it reads the job lists of only the
# max_open_runs newest of them. A job list that more sites need is read once.
# The order of the reads (see next_run) gives each site a fair share of them.
# Prints a line "<site> <waiting> <read> <open> <listed>" per site: the
# waiting jobs, the runs whose job list it read for that site, the open runs
# of that site and the runs among them whose job lists it may read. It stops
# counting for a site once its count is above max_waiting, so then the real
# number can be higher. A site it cannot count gets the line "<site> - 1"
# when a read fails or its answer is odd, and "<site> - 2" when a list is
# longer than the reads allow. Such a doubt is only for the sites that need
# that list. Returns 1 or 2 the same way when the run list of ci.yml, which
# every site needs, cannot be read.
site_waiting() {
  local since site workflow runs ci_runs picked open listed ids run jobs counts code
  local pages_left="${max_open_runs}" max_pages used labels="" index
  local -a numbers=() counted=() order=() needing=()
  local -A total=() read_runs=() stopped=() failed=() wanted=() position=() \
    site_open=() site_listed=() taken=()
  since="$(jq -nr --argjson h "${lookback_hours}" \
    'now - $h * 3600 | floor | strftime("%Y-%m-%dT%H:%M:%SZ")')" || return 1

  runs="$(read_pages \
    "repos/${GITHUB_REPOSITORY}/actions/workflows/ci.yml/runs?per_page=100&event=pull_request&created=%3E%3D${since}" \
    "${run_pages}" workflow_runs)" || return $?
  ci_runs="$(open_runs "${runs}" pull_request)" || return 1
  # Merge-queue runs use the sites too while a switch for them is on. There
  # are only a few of them, so one page is enough; a full page is a doubt.
  if [[ "${MEHO_CI_QUEUE_SECOND_SITE:-}" == "on" || "${MEHO_CI_QUEUE_THIRD_SITE:-}" == "on" ]]; then
    runs="$(read_pages \
      "repos/${GITHUB_REPOSITORY}/actions/workflows/ci.yml/runs?per_page=100&event=merge_group&created=%3E%3D${since}" \
      1 workflow_runs)" || return $?
    runs="$(open_runs "${runs}" merge_group)" || return 1
    ci_runs="$(jq -ec -s 'add' <<<"${ci_runs}"$'\n'"${runs}" 2>/dev/null)" || return 1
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
    read_runs[${site}]=0
    site_open[${site}]="${open}"
    site_listed[${site}]="${listed}"
    labels+="$(value "${site}" label) "
    for run in ${ids}; do
      [[ -n "${wanted[${run}]:-}" ]] || order+=("${run}")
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
      continue
    fi
    max_pages=$(( pages_left < 2 ? pages_left : 2 ))
    code=0
    jobs="$(read_pages \
      "repos/${GITHUB_REPOSITORY}/actions/runs/${run}/jobs?per_page=100&filter=all" \
      "${max_pages}" jobs)" || code=$?
    used="$(jq -s length <<<"${jobs}" 2>/dev/null)" || used="${max_pages}"
    (( code == 1 )) && used=$(( used + 1 ))
    pages_left=$(( pages_left - used ))
    # A job that waits must have a list of labels, each a text: without one,
    # it could be waiting for any site.
    if (( code == 0 )) && ! counts="$(jq -ser --arg labels "${labels}" '
      ($labels | split(" ") | map(select(. != ""))) as $labels
      | if length == 0 then error("no answer") else . end
      | if all(.[]; (.jobs | type) == "array") then . else error("not a list") end
      | [.[].jobs[]
         | if (.status | IN("queued", "waiting", "requested", "pending"))
              and (if (.labels | type) == "array"
                   then any(.labels[]; type != "string") else true end)
           then error("no labels") else . end] as $jobs
      | [$labels[] as $label
         | [$jobs[]
            | select((.labels // []) | any(. == $label))
            | if (.status | IN("queued", "in_progress", "completed", "waiting",
                               "requested", "pending")) then . else error("unknown status") end
            | select(.status == "queued" or .status == "waiting"
                     or .status == "requested" or .status == "pending")]
         | length]
      | join(" ")' <<<"${jobs}" 2>/dev/null)"; then
      code=1
    fi
    if (( code == 0 )); then
      read -ra numbers <<<"${counts}"
      (( ${#numbers[@]} == ${#counted[@]} )) || code=1
    fi
    for site in "${needing[@]}"; do
      index="${position[${site}]}"
      if (( code != 0 )) || [[ ! "${numbers[index]:-}" =~ ^[0-9]+$ ]]; then
        failed[${site}]="${code/#0/1}"
        continue
      fi
      total[${site}]=$(( total[${site}] + numbers[index] ))
      read_runs[${site}]=$(( read_runs[${site}] + 1 ))
      if (( total[${site}] > max_waiting )); then
        stopped[${site}]=1
      fi
    done
  done
  for site in "${counted[@]}"; do
    if [[ -n "${failed[${site}]:-}" ]]; then
      echo "${site} - ${failed[${site}]}"
    else
      echo "${site} ${total[${site}]} ${read_runs[${site}]} ${site_open[${site}]} ${site_listed[${site}]}"
    fi
  done
}

counting=()
for site in "${sites[@]}"; do
  printf -v "${site}_answer" '%s' ""
  printf -v "${site}_more_answer" '%s' ""
  printf -v "${site}_one_answer" '%s' ""
  if check_site "${site}"; then
    counting+=("${site}")
  fi
done

if (( ${#counting[@]} > 0 )); then
  code=0
  lines="$(site_waiting)" || code=$?
  declare -A waiting=() read_runs=() open_runs=() listed_runs=()
  while read -r key w r o l; do
    case "${key}" in
      site2|site3)
        waiting[${key}]="${w:-}"; read_runs[${key}]="${r:-}"
        open_runs[${key}]="${o:-}"; listed_runs[${key}]="${l:-}" ;;
    esac
  done <<<"${lines}"
  for site in "${counting[@]}"; do
    name="$(value "${site}" name)"
    w="${waiting[${site}]:-}"
    r="${read_runs[${site}]:-}"
    open="${open_runs[${site}]:-}"
    listed="${listed_runs[${site}]:-}"
    failure="${code}"
    if [[ "${w}" == "-" ]]; then
      failure="${r:-1}"
    fi
    if [[ "${failure}" != "0" || ! "${w}" =~ ^[0-9]+$ || ! "${r}" =~ ^[0-9]+$ \
      || ! "${open}" =~ ^[0-9]+$ || ! "${listed}" =~ ^[0-9]+$ ]]; then
      why=""
      if [[ "${failure}" == "2" ]]; then
        why=" (the reads of one pick ran out before every list was read)"
      fi
      answer "${site}" "" "today's pool: could not count the jobs that wait for the ${name} runner site${why}"
      continue
    fi
    kinds="pull request runs of ci.yml and smoke runs"
    if [[ "${MEHO_CI_QUEUE_SECOND_SITE:-}" == "on" || "${MEHO_CI_QUEUE_THIRD_SITE:-}" == "on" ]]; then
      kinds="pull request and merge-queue runs of ci.yml, and smoke runs"
    fi
    if (( r < listed )); then
      seen="${open} runs that can use the site are open (${kinds}); the count stopped early: read ${r} of ${open} open runs"
    else
      seen="${open} runs that can use the site are open (${kinds}), the jobs of the newest ${r} were read"
    fi
    if (( w > max_waiting )); then
      answer "${site}" "" "today's pool: at least ${w} jobs already wait for a runner of the ${name} site (limit ${max_waiting}); ${seen}"
      continue
    fi
    age="$(value "${site}" age)"
    printf -v "${site}_why" '%s' "a smoke check passed there ${age} s ago, and ${w} jobs wait there; ${seen}"
    first="$(value "${site}" first)"
    more="$(value "${site}" more)"
    # The first shards of the site wait in front of its extra shard.
    if (( w + first <= max_waiting )); then
      answer "${site}" "on" "$(value "${site}" shards) the ${name} runner site: a smoke check passed there ${age} s ago, and ${w} jobs wait there; ${seen}. ${more^} goes there too: ${w} waiting jobs and the first ${first} shard(s) leave room for it (limit ${max_waiting})" "on"
    else
      answer "${site}" "on" "$(value "${site}" shards) the ${name} runner site: a smoke check passed there ${age} s ago, and ${w} jobs wait there; ${seen}. ${more^} stays where it runs today: ${w} waiting jobs and the first ${first} shard(s) leave no room for it (limit ${max_waiting})"
    fi
    if [[ "${EVENT_NAME}" == "merge_group" ]]; then
      queue_cut "${site}"
    fi
  done
fi

for site in "${sites[@]}"; do
  # The extra shard comes after the answer of the site, so a cut-off
  # output never holds `_more=on` without `on` for the site.
  echo "$(value "${site}" output)=$(value "${site}" answer)" >> "${GITHUB_OUTPUT}"
  echo "$(value "${site}" output)_more=$(value "${site}" more_answer)" >> "${GITHUB_OUTPUT}"
  if [[ -n "$(value "${site}" one)" ]]; then
    echo "$(value "${site}" one)=$(value "${site}" one_answer)" >> "${GITHUB_OUTPUT}"
  fi
  echo "::notice title=$(value "${site}" title)::$(value "${site}" reason)"
done
exit 0
