#!/usr/bin/env python3
"""Format active Venom patch commits for automatic nightly release notes.

Reads commit lines (`<sha>\x1f<short>\x1f<subject>`) in chronological order from stdin,
drops reverted commit pairs and legacy removal/drop commits (such as Extra dlls or
BaBa Neural Sharpen removals), and prints Markdown bullet items.

Usage:
  git log --reverse --format="%H%x1f%h%x1f%s" "$base..venom-patch" | python3 format-venom-changes.py [--keep-unmatched-reverts] <patch_repo>
"""
import re
import sys

REVERT_RE = re.compile(r'^Revert\s+"(.+)"\s*$')
DROP_PATTERNS = (
    re.compile(r"\bextra\s+dlls?\b", re.IGNORECASE),
    re.compile(r"\b(remove|drop|dropped|removed|left\s+to\s+upstream)\b.*\b(baba|neural)\b", re.IGNORECASE),
    re.compile(r"\b(baba|neural)\b.*\b(remove|drop|dropped|removed|left\s+to\s+upstream)\b", re.IGNORECASE),
)


def main() -> int:
    args = sys.argv[1:]
    keep_unmatched_reverts = False
    if args and args[0] == "--keep-unmatched-reverts":
        keep_unmatched_reverts = True
        args = args[1:]
    if len(args) != 1:
        print("usage: format-venom-changes.py [--keep-unmatched-reverts] <patch_repo>", file=sys.stderr)
        return 2

    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    patch_repo = args[0]
    entries = []
    for raw in sys.stdin:
        line = raw.rstrip("\r\n")
        if not line:
            continue
        parts = line.split("\x1f", 2)
        if len(parts) != 3:
            continue
        entries.append(tuple(parts))

    # Drop Revert commits together with the matching earlier commit they undo
    kept = []
    for sha, short, subject in entries:
        m = REVERT_RE.match(subject)
        if m:
            target = m.group(1)
            matched = False
            for idx in range(len(kept) - 1, -1, -1):
                if kept[idx][2] == target:
                    kept.pop(idx)
                    matched = True
                    break
            if not matched and keep_unmatched_reverts:
                kept.append((sha, short, subject))
            continue
        kept.append((sha, short, subject))

    # Drop legacy removal/transition commits that should not appear in automatic nightly notes
    for sha, short, subject in kept:
        if any(pat.search(subject) for pat in DROP_PATTERNS):
            continue
        print(f"- [`{short}`](https://github.com/{patch_repo}/commit/{sha}) {subject}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
