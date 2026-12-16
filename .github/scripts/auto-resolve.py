#!/usr/bin/env python3
# Solves the conflicts of a file written with diff3 markers (git checkout --conflict=diff3):
# - both sides identical, or one side matches the base
# - both sides added lines at the same place (empty base): upstream's lines, then the Venom ones
# - common leading/trailing lines inside a conflict are stripped first so split-base insertions reduce cleanly
# - one side kept the base as it was and only added lines around or between unchanged lines
# - fallback: per-hunk replay from .github/rerere (--rerere <dir>) when another hunk in the same file changed
# Anything else (both sides changed the same lines without a matching rerere hunk) leaves the file untouched.
# Usage: auto-resolve.py [--rerere <dir>] <file>...
# Exit 0 = every conflict of every file solved and written, 1 = some left.
# Prints one line per file to stdout: "<file>: <n> solved" or "<file>: <n> of <m> left".
from difflib import SequenceMatcher
from pathlib import Path
import re
import sys

START = re.compile(rb"^<<<<<<< ")
BASE = re.compile(rb"^\|\|\|\|\|\|\| ")
SPLIT = re.compile(rb"^=======\r?\n?$")
END = re.compile(rb"^>>>>>>> ")


def find(whole, part):
    """Positions where part is in whole, line by line"""
    return [i for i in range(len(whole) - len(part) + 1) if whole[i : i + len(part)] == part]


def strip_common_edges(ours, base, theirs):
    """Strip lines shared identically at the start and end of all three sides."""
    prefix_len = 0
    limit = min(len(ours), len(base), len(theirs))
    while prefix_len < limit and ours[prefix_len] == base[prefix_len] == theirs[prefix_len]:
        prefix_len += 1

    ours_r = ours[prefix_len:]
    base_r = base[prefix_len:]
    theirs_r = theirs[prefix_len:]

    suffix_len = 0
    limit_r = min(len(ours_r), len(base_r), len(theirs_r))
    while (
        suffix_len < limit_r
        and ours_r[-1 - suffix_len] == base_r[-1 - suffix_len] == theirs_r[-1 - suffix_len]
    ):
        suffix_len += 1

    prefix = ours[:prefix_len]
    suffix = ours_r[len(ours_r) - suffix_len :] if suffix_len else []
    end_o = len(ours_r) - suffix_len
    end_b = len(base_r) - suffix_len
    end_t = len(theirs_r) - suffix_len
    return prefix, ours_r[:end_o], base_r[:end_b], theirs_r[:end_t], suffix


def merge_insertions_into_changed(base, kept, changed):
    """Merge pure insertions from `kept` into `changed` when every insertion point in `base` is untouched."""
    kept_ops = SequenceMatcher(None, base, kept, autojunk=False).get_opcodes()
    if any(tag not in ("equal", "insert") for tag, *_ in kept_ops):
        return None

    insertions = {}
    for tag, i1, _i2, j1, j2 in kept_ops:
        if tag == "insert":
            insertions.setdefault(i1, []).extend(kept[j1:j2])

    if not insertions:
        return changed

    changed_ops = SequenceMatcher(None, base, changed, autojunk=False).get_opcodes()

    # Every base boundary where `kept` inserts must map unambiguously outside any edit in `changed`.
    boundary_to_changed = {}
    for tag, i1, i2, j1, j2 in changed_ops:
        if tag == "equal":
            for offset in range(i2 - i1 + 1):
                b_pos = i1 + offset
                c_pos = j1 + offset
                if b_pos in boundary_to_changed and boundary_to_changed[b_pos] != c_pos:
                    return None
                boundary_to_changed[b_pos] = c_pos
        elif tag == "insert":
            if i1 in insertions:
                return None

    if not all(b_pos in boundary_to_changed for b_pos in insertions):
        return None

    insert_at_changed = {}
    for b_pos, lines in insertions.items():
        insert_at_changed[boundary_to_changed[b_pos]] = lines

    merged = []
    for idx, line in enumerate(changed):
        if idx in insert_at_changed:
            merged.extend(insert_at_changed[idx])
        merged.append(line)
    if len(changed) in insert_at_changed:
        merged.extend(insert_at_changed[len(changed)])
    return merged


def norm_lines(lines):
    return tuple(line.rstrip(b"\r\n") for line in lines)


def detect_eol(lines):
    for line in lines:
        if line.endswith(b"\r\n"):
            return b"\r\n"
    return b"\n"


def apply_eol(norm_tuple, eol):
    return [line + eol for line in norm_tuple]


def load_rerere_hunks(rerere_dir):
    """Extract per-hunk resolutions from git rerere preimage/postimage pairs."""
    hunks = {}
    ambiguous = set()
    root = Path(rerere_dir)
    if not root.is_dir():
        return hunks

    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        for post_path in sorted(entry.glob("postimage*")):
            if not re.match(r"^postimage(\.\d+)?$", post_path.name):
                continue
            pre_path = entry / post_path.name.replace("post", "pre", 1)
            if not pre_path.is_file():
                continue
            extract_pair_hunks(pre_path.read_bytes(), post_path.read_bytes(), hunks, ambiguous)

    for key in ambiguous:
        hunks.pop(key, None)
    return hunks


def extract_pair_hunks(pre_bytes, post_bytes, hunks, ambiguous):
    pre_lines = norm_lines(pre_bytes.splitlines(keepends=True))
    post_lines = norm_lines(post_bytes.splitlines(keepends=True))

    segments = []
    conflicts = []
    cur_seg = []
    i = 0
    while i < len(pre_lines):
        if pre_lines[i].startswith(b"<<<<<<<"):
            segments.append(tuple(cur_seg))
            cur_seg = []
            side_a, side_b = [], []
            side = "a"
            i += 1
            while i < len(pre_lines) and not pre_lines[i].startswith(b">>>>>>>"):
                if pre_lines[i] == b"=======" and side == "a":
                    side = "b"
                elif side == "a":
                    side_a.append(pre_lines[i])
                else:
                    side_b.append(pre_lines[i])
                i += 1
            if i == len(pre_lines) or side != "b":
                return
            conflicts.append((tuple(side_a), tuple(side_b)))
            i += 1
        else:
            cur_seg.append(pre_lines[i])
            i += 1
    segments.append(tuple(cur_seg))

    if not conflicts:
        return

    head = segments[0]
    tail = segments[-1]
    if head and post_lines[: len(head)] != head:
        return
    if tail and post_lines[len(post_lines) - len(tail) :] != tail:
        return

    pos = len(head)
    end_limit = len(post_lines) - len(tail)
    if pos > end_limit:
        return

    seg_bounds = [(0, pos)]
    for seg in segments[1:-1]:
        if not seg:
            return
        matches = find(post_lines[pos:end_limit], seg)
        if len(matches) != 1:
            return
        m_start = pos + matches[0]
        m_end = m_start + len(seg)
        seg_bounds.append((m_start, m_end))
        pos = m_end
    seg_bounds.append((end_limit, len(post_lines)))

    for idx, (side_a, side_b) in enumerate(conflicts):
        resolved = post_lines[seg_bounds[idx][1] : seg_bounds[idx + 1][0]]
        key = (side_a, side_b) if side_a <= side_b else (side_b, side_a)
        if key in ambiguous:
            continue
        if key in hunks and hunks[key] != resolved:
            ambiguous.add(key)
        else:
            hunks[key] = resolved


def solve(ours, base, theirs, rerere_hunks=None, eol=b"\n"):
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs

    prefix, ours_m, base_m, theirs_m, suffix = strip_common_edges(ours, base, theirs)
    if ours_m == theirs_m or theirs_m == base_m:
        return prefix + ours_m + suffix
    if ours_m == base_m:
        return prefix + theirs_m + suffix

    if not base_m:
        # The same lines added on both sides, and more on one: the longer one
        if find(theirs_m, ours_m):
            return prefix + theirs_m + suffix
        if find(ours_m, theirs_m):
            return prefix + ours_m + suffix
        return prefix + ours_m + theirs_m + suffix

    # Blank lines alone can't tell where the base is
    if any(line.strip() for line in base_m):
        for kept, changed in ((theirs_m, ours_m), (ours_m, theirs_m)):
            at = find(kept, base_m)
            if len(at) == 1:
                return prefix + kept[: at[0]] + changed + kept[at[0] + len(base_m) :] + suffix

        for kept, changed in ((theirs_m, ours_m), (ours_m, theirs_m)):
            merged = merge_insertions_into_changed(base_m, kept, changed)
            if merged is not None:
                return prefix + merged + suffix

    if rerere_hunks:
        n_ours = norm_lines(ours)
        n_theirs = norm_lines(theirs)
        key = (n_ours, n_theirs) if n_ours <= n_theirs else (n_theirs, n_ours)
        if key in rerere_hunks:
            return apply_eol(rerere_hunks[key], eol)

    return None


def resolve(path, rerere_hunks=None):
    lines = open(path, "rb").read().splitlines(keepends=True)
    eol = detect_eol(lines)
    out, solved, total, i = [], 0, 0, 0
    while i < len(lines):
        if not START.match(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        start, parts, side = i, {"ours": [], "base": [], "theirs": []}, "ours"
        i += 1
        while i < len(lines) and not END.match(lines[i]):
            if BASE.match(lines[i]) and side == "ours":
                side = "base"
            elif SPLIT.match(lines[i]) and side in ("ours", "base"):
                side = "theirs"
            else:
                parts[side].append(lines[i])
            i += 1
        if i == len(lines) or side != "theirs":
            raise SystemExit(f"{path}: a conflict without diff3 markers")
        total += 1
        result = solve(parts["ours"], parts["base"], parts["theirs"], rerere_hunks=rerere_hunks, eol=eol)
        if result is None:
            out.extend(lines[start : i + 1])
        else:
            out.extend(result)
            solved += 1
        i += 1
    if solved == total:
        open(path, "wb").write(b"".join(out))
        print(f"{path}: {solved} solved")
        return True
    print(f"{path}: {total - solved} of {total} left")
    return False


def main(argv):
    rerere_hunks = {}
    paths = []
    i = 0
    while i < len(argv):
        if argv[i] == "--rerere":
            if i + 1 >= len(argv):
                raise SystemExit("missing directory after --rerere")
            rerere_hunks = load_rerere_hunks(argv[i + 1])
            i += 2
        else:
            paths.append(argv[i])
            i += 1

    ok = True
    for path in paths:
        ok = resolve(path, rerere_hunks=rerere_hunks) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
