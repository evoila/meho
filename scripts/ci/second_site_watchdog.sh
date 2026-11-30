#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Stops a CI run when unit test shards on another runner site cannot get a
# runner because the site is down. The site can die after its last good smoke
# check. A job with no runner is not stopped by `timeout-minutes`, GitHub gives
# up on it only after 24 hours, and the required check would wait with it.
#
# After the limit, a shard that still waits stops the whole run only when the
# site also started no job at all in the last limit minutes, in any run of the
# workflows that use it. Then it is down. When it did start a job, it is busy:
# the watchdog keeps waiting, at most for the time limit of the shard job. A
# cancelled run must run again in full, which costs more than the wait. When
# the jobs of the other runs cannot be read, the run is stopped after the
# limit, as before. A shard of this run that started on the site also shows
# that the site is up, so it never leads to a "site is down" stop.
#
# A watchdog that cannot read this run's jobs, or cannot decide, stops the
# run too: then the run does not wait on the site, and its re-run uses
# today's runners. Only when the cancel fails every time does the job end
# red, and then it asks for a cancel by hand.
#
# A stopped run goes red instead of hanging. A re-run uses today's pool (see
# `runs-on` of python-unit-shard-second-site and python-unit-shard-third-site).
# GitHub has no way to stop one job in a run, only the run.
#
# Usage: second_site_watchdog.sh [site2|site3] [on|one]
#   The site to watch. No value means site2. Any other value is a mistake:
#   then the watchdog cannot know the shards, and it stops the run after the
#   limit, as when it cannot read the jobs of the other runs.
#   `on` as the second value: the site runs its extra shard in this run too
#   (the `changes` output second_site_more or third_site_more).
#   `one` as the second value: the site runs one shard only, `one` below
#   (the `changes` output second_site_one, on a merge-queue run).
#
# On a merge-queue run (GITHUB_EVENT_NAME, set by the runner) the switch it
# names is the site's switch for merge-queue runs, and a stopped run takes
# the pull request out of the queue.
set -uo pipefail

interval_seconds=60
retry_seconds=15
last_tries=3
limit_minutes=30
polls_left=$(( limit_minutes * 60 / interval_seconds ))
# The time limit of python-unit-shard-second-site and
# python-unit-shard-third-site. A shard on a busy site waits at most this
# much longer.
busy_minutes=35
busy_polls_left=$(( busy_minutes * 60 / interval_seconds ))

# The values of each site. `shards`: the unit shards that run there, the
# matrix of its job in ci.yml (the count and the job names come from it).
# `more`: the extra shard it runs too when its queue was short.
# `one`: the one shard it runs when a merge-queue run sends it one shard.
# `label`: its runner label. `workflows`: the only workflows that name that
# label. `switch`: the repository variable that switches it on.
site2_shards=(5 6)
site2_more=(3)
site2_one=(6)
site2_label="meho-runners-ci-heavy-site2"
site2_workflows=(ci.yml second-site-smoke.yml)
site2_switch="MEHO_CI_SECOND_SITE"
site2_queue_switch="MEHO_CI_QUEUE_SECOND_SITE"
site2_title="Second runner site"
site2_name="second"
site3_shards=(4)
site3_more=(2)
site3_one=(4)
site3_label="meho-runners-ci-heavy-site3"
site3_workflows=(ci.yml third-site-smoke.yml)
site3_switch="MEHO_CI_THIRD_SITE"
site3_queue_switch="MEHO_CI_QUEUE_THIRD_SITE"
site3_title="Third runner site"
site3_name="third"

site="${1:-site2}"
more="${2:-}"
case "${site}" in
  site2)
    site_shards=("${site2_shards[@]}")
    [[ "${more}" != "on" ]] || site_shards+=("${site2_more[@]}")
    [[ "${more}" != "one" ]] || site_shards=("${site2_one[@]}")
    site_label="${site2_label}"
    site_workflows=("${site2_workflows[@]}")
    site_switch="${site2_switch}"
    [[ "${GITHUB_EVENT_NAME:-}" != "merge_group" ]] || site_switch="${site2_queue_switch}"
    site_title="${site2_title}"
    site_name="${site2_name}"
    ;;
  site3)
    site_shards=("${site3_shards[@]}")
    [[ "${more}" != "on" ]] || site_shards+=("${site3_more[@]}")
    [[ "${more}" != "one" ]] || site_shards=("${site3_one[@]}")
    site_label="${site3_label}"
    site_workflows=("${site3_workflows[@]}")
    site_switch="${site3_switch}"
    [[ "${GITHUB_EVENT_NAME:-}" != "merge_group" ]] || site_switch="${site3_queue_switch}"
    site_title="${site3_title}"
    site_name="${site3_name}"
    ;;
  *)
    # No shard, label or workflow: every read of this run fails (see
    # read_shards), so the run is stopped after the limit.
    echo "::error title=Runner site watchdog::'${site}' is not a runner site this watchdog knows (site2 or site3). It stops this run after ${limit_minutes} minutes."
    site_shards=()
    site_label=""
    site_workflows=()
    site_switch="MEHO_CI_SECOND_SITE or MEHO_CI_THIRD_SITE"
    site_title="Runner site watchdog"
    site_name="other"
    ;;
esac
expected=${#site_shards[@]}
# What a person does after a stop.
again="Re-run it: a re-run uses today's runners."
if [[ "${GITHUB_EVENT_NAME:-}" == "merge_group" ]]; then
  again="This takes the pull request out of the merge queue: put it in the queue again."
fi
shard_names="^Python unit shard ($(IFS='|'; printf '%s' "${site_shards[*]}"))/6$"
# How long ago a run of a workflow can have been created and still hold a job
# that a runner of the site started in the last limit minutes. GitHub lets a
# person re-run a run up to 30 days after it was created, and a re-run of the
# smoke check uses the site again. A re-run of ci.yml uses today's pool (see
# `runs-on` of the site jobs in ci.yml), so its first attempt is the
# only one on the site, and that started a few hours after the run at most.
lookback_hours() {
  case "$1" in
    ci.yml) echo 3 ;;
    *) echo $(( 30 * 24 )) ;;
  esac
}

# Prints the `created` filters that together cover the look-back time of a
# workflow, newest first. GitHub returns at most 1,000 runs for a search with
# `created`, also page by page. So a long look-back is read in parts of at
# most 5 days: the smoke check runs twice an hour, so a part holds about 240
# runs. The parts do not overlap and leave no gap.
part_hours=120
created_filters() {
  local hours parts
  hours="$(lookback_hours "$1")"
  parts=$(( (hours + part_hours - 1) / part_hours ))
  jq -nr --argjson span "$(( hours * 3600 ))" --argjson parts "${parts}" '
    def t: strftime("%Y-%m-%dT%H:%M:%SZ");
    (now | floor) as $now
    | range(0; $parts) as $k
    | ($now - ($k + 1) * $span / $parts | floor) as $start
    | if $k == 0 then "%3E%3D" + ($start | t)
      else ($start | t) + ".." + ($now - ($k * $span / $parts | floor) - 1 | t)
      end'
}

api="repos/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}/attempts/${GITHUB_RUN_ATTEMPT}/jobs?per_page=100"

# Prints "<found> <waiting> <started>" for the shards of the site (its job
# names them like the other shards, so the other shards are left out by their
# number). A job that
# is in_progress or completed has started on a runner. A job that is queued,
# waiting, requested or pending still waits for one. Any other status, or
# none, counts as neither: an incomplete answer proves nothing.
read_shards() {
  local jobs
  (( expected > 0 )) || return 1
  jobs="$(gh api "${api}" 2>/dev/null)" || return 1
  jq -er --arg names "${shard_names}" '
    [.jobs[] | select(.name | test($names))]
    | [length,
       (map(select(.status == "queued" or .status == "waiting"
                   or .status == "requested" or .status == "pending")) | length),
       (map(select(.status == "in_progress" or .status == "completed")) | length)]
    | map(tostring) | join(" ")
  ' <<<"${jobs}" 2>/dev/null
}

while (( polls_left > 0 )); do
  polls_left=$(( polls_left - 1 ))
  if result="$(read_shards)"; then
    read -r found waiting_now started <<<"${result}"
    if [[ "${found}" -eq "${expected}" && "${started}" -eq "${expected}" ]]; then
      echo "Every unit shard on the ${site_name} site has a runner. Nothing left to watch."
      exit 0
    fi
    echo "shards found: ${found}/${expected}, started: ${started}, still waiting for a runner: ${waiting_now}"
  else
    echo "could not read this run's jobs; looking again next time"
  fi
  sleep "${interval_seconds}"
done

# Times from the API are like 2026-11-28T09:11:09Z, maybe with a fraction.
jq_defs='def epoch: sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601;'

# Prints the start time (seconds since 1970) of a job that a runner of the
# site started in the last limit minutes, in a run of one workflow
# that was created in one `created` filter. Prints nothing when there is
# none. Returns 1 when a read fails or its answer is odd. Stops at the first
# run with such a job, so a busy site costs few API calls.
site_start_in() {
  local workflow="$1" filter="$2" window=$(( limit_minutes * 60 )) runs ids run jobs newest
  runs="$(gh api --paginate \
    "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/runs?per_page=100&created=${filter}" \
    2>/dev/null)" || return 1
  # A run that ended before the window cannot hold a job that started in it.
  # A re-run moves `updated_at` of an old run.
  ids="$(jq -sr --argjson w "${window}" "${jq_defs}"'
    .[].workflow_runs[]
    | select(.status != "completed" or (.updated_at | epoch) >= now - $w)
    | .id' <<<"${runs}" 2>/dev/null)" || return 1
  for run in ${ids}; do
    # `filter=all` reads every attempt: a site job of the first attempt
    # counts also when a later attempt ran on today's pool.
    jobs="$(gh api --paginate \
      "repos/${GITHUB_REPOSITORY}/actions/runs/${run}/jobs?per_page=100&filter=all" \
      2>/dev/null)" || return 1
    # A queued job has a start time too, but no runner name yet.
    newest="$(jq -sr --arg label "${site_label}" --argjson w "${window}" "${jq_defs}"'
      [.[].jobs[]
       | select((.labels // []) | any(. == $label))
       | select(.status == "in_progress" or .status == "completed")
       | select((.runner_name // "") != "")
       | .started_at | epoch | select(. >= now - $w)]
      | max // empty | floor' <<<"${jobs}" 2>/dev/null)" || return 1
    if [[ -n "${newest}" ]]; then
      printf '%s\n' "${newest}"
      return 0
    fi
  done
}

# Like site_start_in, for every workflow that uses the site and its whole
# look-back time.
site_last_start() {
  local workflow filters filter newest
  for workflow in "${site_workflows[@]}"; do
    filters="$(created_filters "${workflow}")" || return 1
    for filter in ${filters}; do
      newest="$(site_start_in "${workflow}" "${filter}")" || return 1
      if [[ -n "${newest}" ]]; then
        printf '%s\n' "${newest}"
        return 0
      fi
    done
  done
}

# Prints the reason to stop the run in $reason and returns 0, or returns 1
# when the shards should wait more because the site is busy. Sets
# $site_down to 1 when the reason is that the site looks down (or its jobs
# cannot be read): a shard of this run that started on the site disproves
# that reason, but not the end of the busy wait.
busy_until=0
site_down=0
decide() {
  local now newest
  now="$(date +%s)"
  site_down=0
  if (( busy_polls_left <= 0 )); then
    reason="${waiting_now} unit shard(s) waited $(( limit_minutes + busy_minutes )) minutes for a runner of the ${site_name} site. The site is busy, not down, but this is longer than the time limit of the shard, so this run is stopped."
    return 0
  fi
  if (( now < busy_until )); then
    echo "${waiting_now} unit shard(s) still wait; the ${site_name} site is busy, so waiting more"
    return 1
  fi
  site_down=1
  if ! newest="$(site_last_start)"; then
    reason="${waiting_now} unit shard(s) waited ${limit_minutes} minutes for a runner of the ${site_name} site, and the jobs of the other runs could not be read, so this run is stopped."
    return 0
  fi
  if [[ -z "${newest}" ]]; then
    reason="${waiting_now} unit shard(s) waited ${limit_minutes} minutes for a runner of the ${site_name} site, and the site started no job in that time, so it looks down and this run is stopped."
    return 0
  fi
  busy_until=$(( newest + limit_minutes * 60 ))
  echo "::notice title=${site_title}::${waiting_now} unit shard(s) waited ${limit_minutes} minutes or more for a runner of the ${site_name} site, but the site started a job $(( (now - newest) / 60 )) minutes ago. It is busy, not down, so the watchdog keeps waiting, at most ${busy_minutes} minutes more."
  return 1
}

# Asks GitHub to cancel this run, and ends the script when it accepts. After
# the third failed request in this run, it asks for a cancel by hand and ends
# the script, so no path makes a fourth request.
cancel_failures=0
cancel_run() {
  if gh run cancel "${GITHUB_RUN_ID}" --repo "${GITHUB_REPOSITORY}" >/dev/null 2>&1; then
    echo "Cancel request accepted."
    exit 0
  fi
  cancel_failures=$(( cancel_failures + 1 ))
  echo "the cancel request failed"
  if (( cancel_failures >= last_tries )); then
    echo "::error title=${site_title}::Could not cancel this run. It may wait on the ${site_name} site until GitHub ends it after 24 hours, so cancel it by hand."
    exit 1
  fi
}

# What the loop saw is at least a minute old, and a shard may have started
# since. The reads of the site take time too. So once the site looks down (or
# its jobs cannot be read, or the busy wait is over), this run is read once
# more, and the cancel comes right after that read, only when it shows at
# least one shard that still waits. When the site looks down, that read must
# also show that no shard has started: a started shard shows the site is up,
# and the watchdog waits more. A read of this run that fails, or that shows
# no waiting shard but not every shard started, is read again. When it still
# cannot decide after the last try, it cancels the run anyway (see the end).
# A read that shows a waiting shard sets the count of failed reads back to
# zero, and a cancel request does not change it.
failed_reads=0
stop_reason=""
while (( failed_reads < last_tries )); do
  if ! result="$(read_shards)"; then
    echo "could not read this run's jobs before stopping it"
    failed_reads=$(( failed_reads + 1 ))
  else
    read -r found waiting_now started <<<"${result}"
    if [[ "${waiting_now}" -gt 0 ]]; then
      failed_reads=0
      if [[ -n "${stop_reason}" && "${site_down}" -eq 1 && "${started}" -gt 0 ]]; then
        echo "::notice title=${site_title}::${started} unit shard(s) of this run started on the ${site_name} site, so the site is up, not down. The watchdog keeps waiting for the other ${waiting_now} shard(s)."
        stop_reason=""
        busy_until=$(( $(date +%s) + limit_minutes * 60 ))
      fi
      if [[ -z "${stop_reason}" ]]; then
        if ! decide; then
          busy_polls_left=$(( busy_polls_left - 1 ))
          sleep "${interval_seconds}"
          continue
        fi
        stop_reason="${reason}"
        continue
      fi
      echo "::error title=${site_title}::${stop_reason} ${again} If this repeats, set the repository variable ${site_switch} to off."
      cancel_run
    elif [[ "${found}" -eq "${expected}" && "${started}" -eq "${expected}" ]]; then
      echo "Every unit shard on the ${site_name} site has a runner now. Nothing to stop."
      exit 0
    else
      echo "shards found: ${found}/${expected}, started: ${started}, none known to wait; reading again"
      failed_reads=$(( failed_reads + 1 ))
    fi
  fi
  if (( failed_reads < last_tries )); then
    sleep "${retry_seconds}"
  fi
done

# The watchdog cannot tell if shards still wait. A run that waits on a site
# that is down would wait until GitHub ends it after 24 hours, as a shard's
# time limit counts only after it started. So it cancels the run anyway,
# unless every cancel so far failed.
if (( cancel_failures < last_tries )); then
  echo "::error title=${site_title}::Could not read this run's jobs in full, so the watchdog cannot tell if unit shards still wait for a runner of the ${site_name} site. It stops this run, so that the run does not wait on the site. ${again}"
  while (( cancel_failures < last_tries )); do
    cancel_run
    if (( cancel_failures < last_tries )); then
      sleep "${retry_seconds}"
    fi
  done
fi
echo "::error title=${site_title}::Could not cancel this run. It may wait on the ${site_name} site until GitHub ends it after 24 hours, so cancel it by hand."
exit 1
