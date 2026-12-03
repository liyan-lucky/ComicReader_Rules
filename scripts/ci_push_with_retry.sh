#!/usr/bin/env bash
set -euo pipefail

# Several incremental jobs legitimately publish different generated files at
# the same time. A successful rebase can become stale milliseconds later, so
# retry the fetch/rebase/push transaction instead of reporting a false failure.
for attempt in 1 2 3 4 5; do
  if ! git pull --rebase origin main; then
    conflicts=$(git diff --name-only --diff-filter=U)
    if [ "$conflicts" != "generated/update_manifest.json" ] ||
       ! python3 scripts/merge_update_manifest.py ||
       ! git add generated/update_manifest.json ||
       ! GIT_EDITOR=true git rebase --continue; then
      git rebase --abort 2>/dev/null || true
      echo "Publication stopped without overwriting conflicting data." >&2
      exit 1
    fi
  fi
  if git push origin HEAD:main; then
    exit 0
  fi
  echo "Concurrent publisher won attempt ${attempt}; retrying."
  sleep $((attempt * 2))
done

echo "Unable to publish after five concurrency retries." >&2
exit 1
