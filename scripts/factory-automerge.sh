#!/usr/bin/env bash
#
# Factory auto-merge gate (issue #190).
#
# Called by .github/workflows/automerge.yml when any of the three required
# workflows (CI, Security, CodeQL) completes on a pull request, or when a
# pull request is labelled / synchronised / reviewed. A pull request is only
# merged when ALL of the following hold for its CURRENT head SHA:
#
#   * it is open, not a draft, and carries the `autonomous-pr` label;
#   * native auto-merge is not already enabled on it;
#   * the latest `pull_request` run of ci.yml, security.yml AND codeql.yml
#     each exists, is completed, and concluded `success`.
#
# Anything else -- a missing, queued, in-progress, cancelled, skipped, failed
# or timed-out run, a newer rerun that supersedes an older success, or a
# GitHub API error -- blocks the merge (fail closed). The merge itself always
# passes --match-head-commit with the verified head SHA so a race with a
# newer push cannot merge stale code.
#
# Requirements: bash, gh, jq. No pull-request code is ever checked out or
# evaluated by this script; it only reads GitHub API responses.
#
# Exit status: 0 when every candidate PR was evaluated and deliberately
# skipped or merged, 1 when an API error or a failing merge command prevented
# the gate from completing cleanly.

set -euo pipefail

REPO="${GH_REPO:-${GITHUB_REPOSITORY:-}}"
EVENT_NAME="${GITHUB_EVENT_NAME:-}"
EVENT_PATH="${GITHUB_EVENT_PATH:-}"
LABEL="autonomous-pr"
REQUIRED_WORKFLOWS=("ci.yml" "security.yml" "codeql.yml")

log() { printf 'factory-automerge: %s\n' "$*" >&2; }

die() { log "$*"; exit 1; }

# ---------------------------------------------------------------------------
# workflow_gate_passed <workflow-file> <head-sha>
#
# Returns 0 when the latest `pull_request` run of the named workflow for the
# head SHA is completed with conclusion `success`; 1 when the run is missing
# or in a blocking state; 2 when the API call itself fails. Every non-zero
# outcome blocks the merge.
# ---------------------------------------------------------------------------
workflow_gate_passed() {
  local wf="$1" head="$2" body latest status conclusion
  if ! body="$(gh api "repos/${REPO}/actions/workflows/${wf}/runs?head_sha=${head}&event=pull_request&per_page=20")"; then
    log "API error fetching ${wf} runs for head ${head}"
    return 2
  fi
  # Highest run_number wins: a newer queued/failed rerun of the same head
  # must override an older successful run.
  latest="$(jq -c '(.workflow_runs // []) | sort_by(.run_number) | last // empty' <<<"$body")"
  if [[ -z "$latest" ]]; then
    log "no ${wf} pull_request run found for head ${head}"
    return 1
  fi
  status="$(jq -r '.status // ""' <<<"$latest")"
  conclusion="$(jq -r '.conclusion // ""' <<<"$latest")"
  if [[ "$status" != "completed" || "$conclusion" != "success" ]]; then
    log "${wf} run for head ${head} is ${status:-unknown}/${conclusion:-none}"
    return 1
  fi
  return 0
}

# ---------------------------------------------------------------------------
# merge_pr <pr-number> <head-sha>
#
# Squash-merges the PR, pinning the merge to the verified head SHA. Native
# auto-merge is used when the repository allows it, the direct merge otherwise.
# ---------------------------------------------------------------------------
merge_pr() {
  local pr="$1" head="$2" body allow
  if ! body="$(gh api "repos/${REPO}")"; then
    log "API error fetching repository settings for PR #${pr}; not merging"
    return 1
  fi
  allow="$(jq -r '.allow_auto_merge // false' <<<"$body")"
  if [[ "$allow" == "true" ]]; then
    gh pr merge "$pr" --auto --squash --delete-branch --match-head-commit "$head"
  else
    gh pr merge "$pr" --squash --delete-branch --match-head-commit "$head"
  fi
}

# ---------------------------------------------------------------------------
# process_pr <pr-number>
#
# Returns 0 when the PR was evaluated and deliberately skipped (ineligible,
# blocked by check state, or already auto-merge enabled) or merged; 1 when an
# API error or a failing merge command prevented a clean evaluation.
# ---------------------------------------------------------------------------
process_pr() {
  local pr="$1" body state draft labelled auto head_sha wf gate_rc=0
  if ! body="$(gh api "repos/${REPO}/pulls/${pr}")"; then
    log "API error fetching PR #${pr}; not merging"
    return 1
  fi
  state="$(jq -r '.state // ""' <<<"$body")"
  draft="$(jq -r '.draft // false' <<<"$body")"
  labelled="$(jq -r --arg label "$LABEL" '[.labels[]?.name] | index($label) != null' <<<"$body")"
  auto="$(jq -r '.auto_merge == null' <<<"$body")"
  if [[ "$state" != "open" || "$draft" != "false" || "$labelled" != "true" ]]; then
    log "PR #${pr} not eligible (state=${state} draft=${draft} labelled=${labelled}); leaving untouched"
    return 0
  fi
  if [[ "$auto" != "true" ]]; then
    log "PR #${pr} already has auto-merge enabled; nothing to do"
    return 0
  fi
  head_sha="$(jq -r '.head.sha // ""' <<<"$body")"
  if [[ ! "$head_sha" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
    log "PR #${pr} has no usable head SHA; not merging"
    return 1
  fi
  for wf in "${REQUIRED_WORKFLOWS[@]}"; do
    gate_rc=0
    workflow_gate_passed "$wf" "$head_sha" || gate_rc=$?
    if [[ "$gate_rc" == "2" ]]; then
      log "PR #${pr}: API error while checking ${wf}; not merging"
      return 1
    fi
    if [[ "$gate_rc" != "0" ]]; then
      log "PR #${pr} blocked: ${wf} has not succeeded at head ${head_sha}"
      return 0
    fi
  done
  log "PR #${pr}: CI, Security and CodeQL all succeeded at ${head_sha}; merging"
  merge_pr "$pr" "$head_sha"
}

main() {
  command -v gh >/dev/null 2>&1 || die "gh is not installed"
  command -v jq >/dev/null 2>&1 || die "jq is not installed"
  [[ -n "$REPO" ]] || die "GH_REPO/GITHUB_REPOSITORY is not set"
  [[ -n "$EVENT_NAME" ]] || die "GITHUB_EVENT_NAME is not set"
  [[ -n "$EVENT_PATH" && -f "$EVENT_PATH" ]] || die "GITHUB_EVENT_PATH does not point at an event payload"

  local pr body head_sha pr_numbers=()
  if [[ "$EVENT_NAME" == "workflow_run" ]]; then
    head_sha="$(jq -r '.workflow_run.head_sha // ""' "$EVENT_PATH")"
    [[ "$head_sha" =~ ^[0-9a-fA-F]{7,40}$ ]] || die "workflow_run event carries no valid head_sha"
    body="$(gh api "repos/${REPO}/pulls?state=open&per_page=100")" || die "API error listing open pull requests"
    while IFS= read -r pr; do
      [[ -n "$pr" ]] && pr_numbers+=("$pr")
    done < <(jq -r --arg sha "$head_sha" '.[]? | select(.head.sha == $sha) | .number' <<<"$body")
  else
    pr="$(jq -r '.pull_request.number // ""' "$EVENT_PATH")"
    if [[ "$pr" =~ ^[0-9]+$ ]]; then
      pr_numbers+=("$pr")
    else
      log "event '${EVENT_NAME}' carries no pull_request number; nothing to do"
    fi
  fi

  if [[ "${#pr_numbers[@]}" -eq 0 ]]; then
    log "no candidate pull requests for event '${EVENT_NAME}'"
    return 0
  fi

  local failed=0
  for pr in "${pr_numbers[@]}"; do
    process_pr "$pr" || failed=1
  done
  return "$failed"
}

main "$@"
