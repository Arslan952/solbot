#!/usr/bin/env bash
# Keeps the bot's state files on a git branch (default: bot-data) so a crashed GitHub runner loses
# at most ~10 minutes of history. Used by .github/workflows/run.yml when STATE_BRANCH_SYNC=1.
#
#   scripts/sync_state.sh restore   copy the files from the branch into the working folder (if it exists)
#   scripts/sync_state.sh once      push the current files to the branch as ONE commit (history is replaced)
#   scripts/sync_state.sh loop      run "once" every SYNC_INTERVAL seconds (default 600) until killed
#
# Needs GITHUB_TOKEN and GITHUB_REPOSITORY (both exist inside GitHub Actions). Use a PRIVATE repo:
# the branch contains your trade history.
set -uo pipefail

BRANCH="${STATE_BRANCH:-bot-data}"
INTERVAL="${SYNC_INTERVAL:-600}"
FILES=(btc_market_state.json btc_market_state.json.bak btc_trade_log.csv btc_signal_log.jsonl)

: "${GITHUB_REPOSITORY:=}"
: "${GITHUB_TOKEN:=}"

if [ -z "$GITHUB_REPOSITORY" ] || [ -z "$GITHUB_TOKEN" ]; then
  echo "sync_state: GITHUB_REPOSITORY / GITHUB_TOKEN not set - nothing to do"
  exit 0
fi
REMOTE="https://x-access-token:${GITHUB_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
# never print the token, even if git echoes the URL in an error
scrub() { sed "s#${GITHUB_TOKEN}#***#g"; }

restore() {
  local tmp; tmp="$(mktemp -d)"
  if ! git -C "$tmp" init -q 2>&1 | scrub >/dev/null; then echo "sync_state: git init failed"; rm -rf "$tmp"; return 0; fi
  if git -C "$tmp" fetch -q --depth=1 "$REMOTE" "$BRANCH" 2>&1 | scrub | grep -qi "fatal\|error"; then
    echo "sync_state: branch '$BRANCH' not found yet - starting from the cache (first run is normal)"
    rm -rf "$tmp"; return 0
  fi
  local n=0 f
  for f in "${FILES[@]}"; do
    if git -C "$tmp" cat-file -e "FETCH_HEAD:$f" 2>/dev/null; then
      git -C "$tmp" show "FETCH_HEAD:$f" > "$f" && n=$((n + 1))
    fi
  done
  echo "sync_state: restored $n file(s) from branch '$BRANCH'"
  rm -rf "$tmp"
}

push_once() {
  local tmp n=0 f; tmp="$(mktemp -d)"
  for f in "${FILES[@]}"; do
    if [ -s "$f" ]; then cp "$f" "$tmp/$f" && n=$((n + 1)); fi
  done
  if [ "$n" -eq 0 ]; then echo "sync_state: no state files yet"; rm -rf "$tmp"; return 0; fi
  (
    cd "$tmp" || exit 1
    git init -q
    git checkout -q -b "$BRANCH"
    git add -A
    git -c user.name="bot-state" -c user.email="bot-state@users.noreply.github.com" \
        commit -q -m "bot state $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    git push -q --force "$REMOTE" "$BRANCH" 2>&1 | scrub
    exit "${PIPESTATUS[0]}"
  )
  local rc=$?
  rm -rf "$tmp"
  if [ $rc -eq 0 ]; then echo "sync_state: pushed $n file(s) to '$BRANCH'"; else echo "sync_state: push failed (rc=$rc)"; fi
  return 0
}

case "${1:-once}" in
  restore) restore ;;
  once)    push_once ;;
  loop)    while true; do sleep "$INTERVAL"; push_once; done ;;
  *)       echo "usage: $0 restore|once|loop"; exit 2 ;;
esac
