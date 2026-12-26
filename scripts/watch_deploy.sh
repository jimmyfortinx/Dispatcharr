#!/usr/bin/env bash
# Wait until a commit pushed to dev is live, then exit once with the result.
#
#   scripts/watch_deploy.sh [commit]     (default: HEAD)
#
# Run it in the background: it prints a line only when the state changes.
# The live URL comes from DISPATCHARR_URL, or from the untracked git setting:
#   git config dispatcharr.url https://dispatcharr.example.com
#
# Exit codes: 0 live, 1 pipeline failed, 2 not live in time, 3 bad usage or no run.
set -euo pipefail

WORKFLOW="ci.yml"
RUN_APPEARS_TIMEOUT=120
PIPELINE_TIMEOUT=1800
ROLLOUT_TIMEOUT=1200
POLL_SECONDS=15

say() { echo "[$(TZ=America/Toronto date '+%H:%M:%S %Z')] $*"; }
die() { local code=$1; shift; say "$*"; exit "$code"; }

for tool in gh jq curl; do
  command -v "$tool" >/dev/null || die 3 "Missing tool: $tool"
done

SHA=$(git rev-parse --verify --quiet "${1:-HEAD}^{commit}") || die 3 "Unknown commit: ${1:-HEAD}"
REPO=$(git remote get-url origin | sed -E 's#^(git@|https://)github\.com[:/]##; s#\.git$##')
URL=${DISPATCHARR_URL:-$(git config --get dispatcharr.url || true)}
[ -n "$URL" ] || die 3 "Set DISPATCHARR_URL or run: git config dispatcharr.url <url>"
URL=${URL%/}

# Print the newest dev push run for a commit, or for any commit when it is empty.
newest_run() {
  gh run list -R "$REPO" --workflow "$WORKFLOW" --branch dev --event push --limit 1 \
    ${1:+--commit "$1"} --json databaseId,headSha,createdAt,url --jq '.[0] // empty'
}

# Recent gh versions refuse to print colored logs without the flag, older ones
# do not know it.
job_log() {
  local path="repos/$REPO/actions/jobs/$1/logs"
  gh api --allow-escape-sequences "$path" 2>/dev/null || gh api "$path" 2>/dev/null
}

print_failed_tests() {
  local job_id job_name
  while IFS=$'\t' read -r job_id job_name; do
    say "Failed job: $job_name"
    job_log "$job_id" \
      | sed -E 's/^[^ ]+Z //; s/\x1b\[[0-9;]*m//g' \
      | grep -aE '^(FAIL|ERROR): |^ *FAIL |##\[error\]' | sort -u | head -20 || true
  done < <(jq -r '.jobs[] | select(.conclusion == "failure") | [.databaseId, .name] | @tsv' <<<"$1")
}

say "Commit ${SHA:0:12}: waiting for its pipeline"
deadline=$((SECONDS + RUN_APPEARS_TIMEOUT))
until run=$(newest_run "$SHA") && [ -n "$run" ]; do
  [ $SECONDS -lt $deadline ] || die 3 "No dev pipeline for ${SHA:0:12}. Is it the pushed commit? A push that only changes .md files has none."
  sleep 5
done
say "Pipeline: $(jq -r .url <<<"$run")"

deadline=$((SECONDS + PIPELINE_TIMEOUT))
while :; do
  run_id=$(jq -r .databaseId <<<"$run")
  # A failed request is retried at the next poll.
  state=$(gh run view -R "$REPO" "$run_id" --json status,conclusion,jobs 2>/dev/null) || state='{"jobs":[]}'

  # The image is live-ready once publish-app ends, or fail at the first failed job.
  if jq -e '.jobs[] | select(.name == "publish-app" and .conclusion == "success")' <<<"$state" >/dev/null; then
    break
  fi
  if jq -e '.jobs[] | select(.conclusion == "failure")' <<<"$state" >/dev/null; then
    print_failed_tests "$state"
    die 1 "PIPELINE FAILED for ${SHA:0:12}: $(jq -r .url <<<"$run")"
  fi
  if [ "$(jq -r '.status // ""' <<<"$state")" = "completed" ]; then
    latest=$(newest_run "") || latest=""
    if [ -n "$latest" ] && [ "$(jq -r .databaseId <<<"$latest")" -gt "$run_id" ]; then
      run=$latest
      say "Replaced by a newer push, now following $(jq -r '.headSha[0:12]' <<<"$run"): $(jq -r .url <<<"$run")"
      continue
    fi
    die 1 "PIPELINE ENDED without an image ($(jq -r .conclusion <<<"$state")): $(jq -r .url <<<"$run")"
  fi
  [ $SECONDS -lt $deadline ] || die 2 "TIMEOUT: the pipeline still runs after $((PIPELINE_TIMEOUT / 60)) min"
  sleep "$POLL_SECONDS"
done

# The pipeline stamps its image with a UTC build time taken after the run was
# created, so a live build at least that recent contains this commit.
wanted=$(jq -r '.createdAt | fromdate | strftime("%Y%m%d%H%M%S")' <<<"$run")
say "Image published, waiting for the rollout"

deadline=$((SECONDS + ROLLOUT_TIMEOUT))
live=""
while :; do
  # The app is down for about a minute while its pod is replaced.
  live=$(curl -fsS -m 10 "$URL/api/core/version/" 2>/dev/null | jq -r '.timestamp // ""' 2>/dev/null) || live=""
  if [[ "$live" =~ ^[0-9]{14}$ ]] && [[ ! "$live" < "$wanted" ]]; then
    die 0 "LIVE: $(jq -r '.headSha[0:12]' <<<"$run") runs as build $live"
  fi
  [ $SECONDS -lt $deadline ] || die 2 "NOT LIVE after $((ROLLOUT_TIMEOUT / 60)) min: live build is '${live:-no answer}', expected $wanted or later. Check Argo CD and the pod."
  sleep "$POLL_SECONDS"
done
