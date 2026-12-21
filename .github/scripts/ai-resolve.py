#!/usr/bin/env python3
# Resolves remaining diff3 conflict hunks in a file using the GitHub Models API
# (or an OpenAI-compatible endpoint when configured via environment variables).
# Only the conflict hunks (with small surrounding context) are sent and replaced;
# the rest of the file is never rewritten.
#
# Environment variables:
#   VENOM_MODELS_TOKEN / GITHUB_TOKEN  Bearer token (needs `models: read` for GitHub Models)
#   VENOM_MODELS_ENDPOINT              Default: https://models.github.ai/inference/chat/completions
#   VENOM_MODELS_MODEL                 Default: openai/gpt-4.1
#   VENOM_AUTO_FALLBACK                Set to "0" or "false" to disable
#
# Usage: ai-resolve.py [--context <lines>] [--commit-msg <text>] <file>
# Exit 0 = every conflict solved and written, 1 = skipped or failed (file left untouched).
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

START = re.compile(rb"^<<<<<<< ")
BASE = re.compile(rb"^\|\|\|\|\|\|\| ")
SPLIT = re.compile(rb"^=======\r?\n?$")
END = re.compile(rb"^>>>>>>> ")
MARKER_LINE = re.compile(r"^(<<<<<<< |\|\|\|\|\|\|\| |=======\s*$|>>>>>>> )", re.MULTILINE)

DEFAULT_ENDPOINT = "https://models.github.ai/inference/chat/completions"
DEFAULT_MODEL = "openai/gpt-4.1"


def detect_eol(lines):
    for line in lines:
        if line.endswith(b"\r\n"):
            return b"\r\n"
    return b"\n"


def parse_conflicts(lines):
    """Return list of dicts with byte ranges and diff3 sides."""
    conflicts = []
    i = 0
    while i < len(lines):
        if not START.match(lines[i]):
            i += 1
            continue
        start = i
        parts = {"ours": [], "base": [], "theirs": []}
        side = "ours"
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
            raise SystemExit("conflict without diff3 markers")
        end = i + 1
        conflicts.append({"start": start, "end": end, "parts": parts})
        i = end
    return conflicts


def decode_lines(byte_lines):
    return "".join(b.decode("utf-8", errors="replace") for b in byte_lines)


def build_prompt(path, lines, conflicts, context_lines, commit_msg):
    sections = []
    for idx, c in enumerate(conflicts):
        pre = decode_lines(lines[max(0, c["start"] - context_lines) : c["start"]])
        post = decode_lines(lines[c["end"] : min(len(lines), c["end"] + context_lines)])
        ours = decode_lines(c["parts"]["ours"])
        base = decode_lines(c["parts"]["base"])
        theirs = decode_lines(c["parts"]["theirs"])
        sections.append(
            f"--- HUNK {idx} ---\n"
            f"[CONTEXT BEFORE]\n{pre}"
            f"[BASE]\n{base}"
            f"[OURS (upstream)]\n{ours}"
            f"[THEIRS (Venom patch)]\n{theirs}"
            f"[CONTEXT AFTER]\n{post}"
        )

    commit_block = f"\nCommit being applied:\n{commit_msg.strip()}\n" if commit_msg.strip() else ""
    system_prompt = (
        "You resolve C++/HLSL/config git merge conflicts between upstream OptiScaler (OURS) and "
        "the OptiScaler Venom fork patch (THEIRS), given their common ancestor (BASE). "
        "Preserve upstream changes and refactorings while keeping the Venom patch intent intact. "
        "Output ONLY valid JSON: {\"resolutions\": [\"...\", ...]} with exactly one string per hunk "
        "in the same order (0..N-1). Each string is the exact replacement text for that hunk only "
        "(do NOT include context before/after, do NOT include git conflict markers, preserve indentation)."
    )
    user_prompt = (
        f"File: {path}\n"
        f"{commit_block}\n"
        f"Number of hunks: {len(conflicts)}\n\n"
        + "\n\n".join(sections)
    )
    return system_prompt, user_prompt


def call_models_api(endpoint, token, model, system_prompt, user_prompt):
    payload = json.dumps(
        {
            "model": model,
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Optiscaler-Venom-Nightly",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    return json.loads(content)


def normalize_replacement(text, eol):
    if not isinstance(text, str):
        raise ValueError("resolution item is not a string")
    if MARKER_LINE.search(text):
        raise ValueError("resolution still contains conflict markers")
    if not text:
        return []
    raw_lines = text.splitlines(keepends=False)
    # Preserve trailing newline consistently for every line in the hunk
    return [line.encode("utf-8") + eol for line in raw_lines]


def main(argv):
    enabled = os.environ.get("VENOM_AUTO_FALLBACK", "1").strip().lower()
    if enabled in ("0", "false", "no", "off"):
        print("fallback resolver disabled via VENOM_AUTO_FALLBACK")
        return 1

    token = os.environ.get("VENOM_MODELS_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        print("fallback resolver skipped: no VENOM_MODELS_TOKEN or GITHUB_TOKEN")
        return 1

    endpoint = os.environ.get("VENOM_MODELS_ENDPOINT", DEFAULT_ENDPOINT).strip() or DEFAULT_ENDPOINT
    model = os.environ.get("VENOM_MODELS_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL

    context_lines = 15
    commit_msg = ""
    paths = []
    i = 0
    while i < len(argv):
        if argv[i] == "--context" and i + 1 < len(argv):
            context_lines = max(0, int(argv[i + 1]))
            i += 2
        elif argv[i] == "--commit-msg" and i + 1 < len(argv):
            commit_msg = argv[i + 1]
            i += 2
        else:
            paths.append(argv[i])
            i += 1

    if len(paths) != 1:
        print("usage: ai-resolve.py [--context <lines>] [--commit-msg <text>] <file>", file=sys.stderr)
        return 1

    path = Path(paths[0])
    if not path.is_file():
        print(f"{path}: file not found")
        return 1

    lines = path.read_bytes().splitlines(keepends=True)
    eol = detect_eol(lines)
    try:
        conflicts = parse_conflicts(lines)
    except SystemExit as exc:
        print(f"{path}: {exc}")
        return 1

    if not conflicts:
        print(f"{path}: no conflicts")
        return 0

    system_prompt, user_prompt = build_prompt(str(path), lines, conflicts, context_lines, commit_msg)
    try:
        result = call_models_api(endpoint, token, model, system_prompt, user_prompt)
        resolutions = result.get("resolutions")
        if not isinstance(resolutions, list) or len(resolutions) != len(conflicts):
            raise ValueError(f"expected {len(conflicts)} resolutions, got {type(resolutions).__name__}")
        replacements = [normalize_replacement(r, eol) for r in resolutions]
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        print(f"{path}: GitHub Models API HTTP {exc.code}: {err_body}")
        return 1
    except Exception as exc:
        print(f"{path}: fallback resolver failed: {exc}")
        return 1

    out = []
    pos = 0
    for c, rep in zip(conflicts, replacements):
        out.extend(lines[pos : c["start"]])
        out.extend(rep)
        pos = c["end"]
    out.extend(lines[pos:])

    # Final safety check: zero leftover conflict markers
    for out_line in out:
        if START.match(out_line) or END.match(out_line) or BASE.match(out_line):
            print(f"{path}: leftover conflict marker after splice, aborting")
            return 1

    path.write_bytes(b"".join(out))
    print(f"{path}: {len(conflicts)} solved via GitHub Models ({model})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
