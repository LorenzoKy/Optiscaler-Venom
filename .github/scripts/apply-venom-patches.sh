#!/usr/bin/env bash
# Applies the Venom patches (the commits of <range>) on the checked out upstream commit, the same way for the nightly
# and for the look-ahead on upstream master at every check.
# Conflicts already solved once are solved again from .github/rerere (git rerere's cache, recorded with
# Tools\dev\export-rerere-cache.ps1 on the repo where the conflict was solved), so a conflict needs a hand only the
# first time, and the patch branch doesn't have to be rebased (rebasing it would drop the latest release's commit
# the nightly checks for).
# Commit + Revert pairs within <range> are dropped before cherry-picking so reverted patches never cause phantom
# conflicts. Conflicts rerere doesn't know go to auto-resolve.py (deterministic rules + per-hunk rerere replay),
# and anything still left tries ai-resolve.py (GitHub Models API fallback when a token is available). The rest
# stops the cherry-pick, with the conflicts left for a human in <out dir>/conflicts.diff.
# Usage, inside the upstream clone: apply-venom-patches.sh <range> <rerere dir> <out dir>
# Writes <out dir>/pick.log, <out dir>/resolved.txt (commits solved from the cache or automatically) and, on a
# conflict, <out dir>/conflicts.txt and conflicts.diff. Exit 0 = applied, 2 = conflict (cherry-pick aborted), anything
# else = error.
set -uo pipefail

range=$1
cache=$2
out=$3
here=$(cd "$(dirname "$0")" && pwd)
# The first Python that runs: on Windows python3 can be the Store's stub
python=
for c in python3 python py; do
  "$c" -c "" >/dev/null 2>&1 && { python=$c; break; }
done

# rerere tells conflicts apart by their text, line endings included: conflicted files are written with CRLF as on
# Windows, where the resolutions are recorded, also on the Linux runner
git config core.autocrlf false
git config core.eol crlf
git config rerere.enabled true
git config rerere.autoUpdate true
gitdir=$(git rev-parse --git-common-dir)
mkdir -p "$gitdir/rr-cache"
[ -d "$cache" ] && cp -r "$cache"/. "$gitdir/rr-cache/"

: > "$out/resolved.txt"
: > "$out/pick.log"
rm -f "$out/conflicts.txt" "$out/conflicts.diff" "$out/stopped.txt" "$out/fallback_resolved.txt"
: > "$out/fallback_resolved.txt"

# Filter out commit + Revert "<subject>" pairs inside <range> so dead patches are never replayed
active_commits=()
if [ -n "$python" ]; then
  mapfile -t active_commits < <(
    git log --reverse --format="%H%x1f%s" "$range" | "$python" -c '
import re, sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(newline="\n")
REVERT_RE = re.compile(r"^Revert\s+\"(.+)\"\s*$")
kept = []
for raw in sys.stdin:
    line = raw.rstrip("\r\n")
    if not line:
        continue
    sha, subject = line.split("\x1f", 1)
    m = REVERT_RE.match(subject)
    if m:
        target = m.group(1)
        matched = False
        for idx in range(len(kept) - 1, -1, -1):
            if kept[idx][1] == target:
                kept.pop(idx)
                matched = True
                break
        if matched:
            continue
    kept.append((sha, subject))
for sha, _ in kept:
    print(sha)
' | tr -d '\r'
  )
  total_count=$(git rev-list --count "$range")
  if [ "${#active_commits[@]}" -lt "$total_count" ]; then
    echo "Skipped $((total_count - ${#active_commits[@]})) commit(s) from reverted pairs (${#active_commits[@]} active of $total_count)" >> "$out/pick.log"
  fi
fi

if [ "${#active_commits[@]}" -eq 0 ] && [ "$(git rev-list --count "$range")" -eq 0 ]; then
  exit 0
fi

if [ "${#active_commits[@]}" -gt 0 ]; then
  if git cherry-pick "${active_commits[@]}" >> "$out/pick.log" 2>&1; then
    exit 0
  fi
  max_stops=${#active_commits[@]}
else
  if [ -n "$python" ]; then
    echo "All commits in $range cancelled out by reverts; nothing to apply" >> "$out/pick.log"
    exit 0
  fi
  if git cherry-pick "$range" >> "$out/pick.log" 2>&1; then
    exit 0
  fi
  max_stops=$(git rev-list --count "$range")
fi

# Every stop leaves one commit to go on with: at most one stop per active commit
for _ in $(seq "$max_stops"); do
  git rev-parse -q --verify CHERRY_PICK_HEAD >/dev/null || break
  commit=$(git log -1 --format="%h %s" CHERRY_PICK_HEAD)
  commit_msg=$(git log -1 --format="%B" CHERRY_PICK_HEAD)
  mapfile -t left < <(git diff --name-only --diff-filter=U)
  if [ ${#left[@]} -gt 0 ]; then
    # Not in the cache: written again with the base between the sides, for the automatic rules
    git checkout --conflict=diff3 -- "${left[@]}"
    solved_files=()
    fallback_files=()
    all_solved=true
    for f in "${left[@]}"; do
      if [ -n "$python" ] && "$python" "$here/auto-resolve.py" --rerere "$cache" "$f" >> "$out/pick.log" 2>&1; then
        git add -- "$f"
        solved_files+=("$f")
      elif [ -n "$python" ] && [ -f "$here/ai-resolve.py" ] && "$python" "$here/ai-resolve.py" --commit-msg "$commit_msg" "$f" >> "$out/pick.log" 2>&1; then
        git add -- "$f"
        solved_files+=("$f")
        fallback_files+=("$f")
      else
        all_solved=false
      fi
    done
    [ "$all_solved" = true ] || break
    if [ ${#fallback_files[@]} -gt 0 ]; then
      echo "$commit (fallback: ${fallback_files[*]})" >> "$out/resolved.txt"
      echo "$commit (${fallback_files[*]})" >> "$out/fallback_resolved.txt"
    else
      echo "$commit (automatically: ${solved_files[*]})" >> "$out/resolved.txt"
    fi
  else
    echo "$commit" >> "$out/resolved.txt"
  fi
  # A patch upstream has meanwhile taken in is empty once solved: --continue refuses it, so it is skipped
  step=--continue
  git diff --cached --quiet && step=--skip
  if GIT_EDITOR=true git cherry-pick "$step" >> "$out/pick.log" 2>&1; then
    exit 0
  fi
done

git diff --name-only --diff-filter=U > "$out/conflicts.txt"
git diff > "$out/conflicts.diff" 2>/dev/null || true
[ -s "$out/conflicts.txt" ] || echo "(no conflicting file: see the log)" > "$out/conflicts.txt"
git log -1 --format="%h %s" CHERRY_PICK_HEAD > "$out/stopped.txt" 2>/dev/null || true
git cherry-pick --abort >/dev/null 2>&1 || true
exit 2
