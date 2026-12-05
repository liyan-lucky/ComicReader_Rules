#!/usr/bin/env bash
set -euo pipefail

for workflow in "$@"; do
  if ! state=$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/$workflow" --jq '.state'); then
    echo "::warning::Could not check $workflow. This workflow's output was kept."
    continue
  fi
  if [[ "$state" != active ]]; then
    echo "Skipping $workflow (state: $state)."
    continue
  fi
  if ! gh workflow run "$workflow" --repo "$GITHUB_REPOSITORY" --ref main; then
    echo "::warning::Could not trigger $workflow. It can be run separately."
  fi
done
