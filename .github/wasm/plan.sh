#!/usr/bin/env bash
set -euo pipefail

registry=lnbits/lnbits-extensions-wasm
ref=$(git ls-remote --exit-code "https://github.com/$registry.git" refs/heads/main | cut -f1)
[[ $ref =~ ^[0-9a-f]{40}$ ]]
echo "ref=$ref" >> "$GITHUB_OUTPUT"

if [[ $GITHUB_EVENT_NAME == pull_request ]]; then
  echo 'shards=[0,1,2,3,4]' >> "$GITHUB_OUTPUT"
else
  echo 'shards=[0]' >> "$GITHUB_OUTPUT"
fi

# Tags and manual runs always exercise the full suite. Only dev runs
# participate in the nightly history. A new ISO week forces a fresh run.
run=true
if [[ $GITHUB_REF == refs/heads/dev && $GITHUB_EVENT_NAME != pull_request ]]; then
  curl -fsSL --retry 3 "https://raw.githubusercontent.com/$registry/$ref/extensions-dev.json" |
    sha256sum > registry.sha256
  marker="wasm-$(date -u +%G-W%V)-$GITHUB_SHA-$(cut -d' ' -f1 registry.sha256)"
  echo "marker=$marker" >> "$GITHUB_OUTPUT"
  if [[ $GITHUB_EVENT_NAME == schedule ]]; then
    api="repos/$GITHUB_REPOSITORY/actions"
    previous=$(gh api "$api/workflows/wasm-releases.yml/runs?branch=dev" \
      --jq '[.workflow_runs[] | select(.event == "schedule" or .event == "workflow_dispatch")]' |
      jq -r --argjson number "$GITHUB_RUN_NUMBER" '
        map(select(.run_number < $number)) | max_by(.run_number) |
        select(.conclusion == "success") | .id')
    if [[ -n $previous ]]; then
      names=$(gh api "$api/runs/$previous/artifacts" --jq '.artifacts[] | select(.expired == false) | .name')
      if grep -Fxq "$marker" <<< "$names"; then
        run=false
        echo "Unchanged dev and registry since successful run $previous this week." >> "$GITHUB_STEP_SUMMARY"
      fi
    fi
  fi
fi
echo "run=$run" >> "$GITHUB_OUTPUT"
