#!/usr/bin/env bash
# Exercise the real decision script without contacting GitHub.
set -euo pipefail

script=$(realpath "$(dirname "$0")/plan.sh")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
export GITHUB_OUTPUT="$tmp/output" GITHUB_STEP_SUMMARY="$tmp/summary"
export GITHUB_EVENT_NAME=schedule GITHUB_REF=refs/heads/dev GITHUB_SHA=core
export GITHUB_REPOSITORY=lnbits/lnbits GITHUB_RUN_NUMBER=5
export result=success registry_data=original baseline=''

git() { printf '%040d\trefs/heads/main\n' 1; }
curl() { echo "$registry_data"; }
gh() {
  case "$2" in
    */runs\?*) echo "[{\"id\":5,\"run_number\":5},{\"id\":4,\"run_number\":4,\"conclusion\":\"$result\"}]" ;;
    */runs/4/artifacts) echo "$baseline" ;;
    *) exit 1 ;;
  esac
}
export -f git curl gh

check() {
  : > "$GITHUB_OUTPUT"
  bash "$script"
  grep -Fxq "run=$1" "$GITHUB_OUTPUT"
}

check true
baseline=$(sed -n 's/^marker=//p' "$GITHUB_OUTPUT")
check false
GITHUB_SHA=changed check true
registry_data=changed check true
result=failure check true
result=cancelled check true
baseline="previous-week-$baseline" check true
GITHUB_EVENT_NAME=workflow_dispatch check true
GITHUB_EVENT_NAME=pull_request check true
grep -Fxq 'shards=[0,1,2,3,4]' "$GITHUB_OUTPUT"
GITHUB_EVENT_NAME=push GITHUB_REF=refs/tags/v1.8.0 check true
grep -Fxq 'shards=[0]' "$GITHUB_OUTPUT"
