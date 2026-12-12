# backend/grok_fixer.py
"""Grok diagnostic & patch engine with Phase 1 pre-flight gating."""
import os
import re
from dataclasses import dataclass

import httpx

XAI_URL = "https://api.x.ai/v1/chat/completions"

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.M)
LABEL_RE = re.compile(
    r"(?im)^[ \t>*#-]*\**(FILE|ROOT[ _-]?CAUSE|CONFIDENCE|UNIFIED[ _-]?DIFF)\**[ \t]*:[ \t]*\**[ \t]*"
)
FENCE = "```"
FENCE_RE = re.compile(FENCE + r"(?:diff|patch)?[ \t]*\n(.*?)" + FENCE, re.S)


@dataclass
class PatchProposal:
    actionable: bool
    reason: str
    root_cause: str
    file_path: str
    patch_diff: str
    confidence: str = "low"  # high | medium | low


# ---------------------------------------------------------------- Phase 1 gate


def preflight_gate(repo: str, branch: str, error_log: str, stack: str = "") -> list[str]:
    """Return skip reasons for incomplete / non-actionable payloads (empty list = OK)."""
    reasons: list[str] = []
    repo = (repo or "").strip()
    branch = (branch or "").strip()
    if not repo:
        reasons.append("missing_repo")
    elif not REPO_RE.match(repo):
        reasons.append("invalid_repo_expected_owner/name")
    if not branch:
        reasons.append("missing_branch")
    elif not BRANCH_RE.match(branch) or ".." in branch:
        reasons.append("invalid_branch")
    if not (error_log or "").strip() and not (stack or "").strip():
        reasons.append("missing_error_log_or_stack")
    return reasons


# ---------------------------------------------------------------- diff parsing


def _strip_fences(text: str) -> str:
    m = FENCE_RE.search(text)
    if m:
        return m.group(1)
    return text.replace(FENCE + "diff", "").replace(FENCE + "patch", "").replace(FENCE, "")


def _extract_diff_block(text: str) -> str:
    """Pull the unified diff out of free text (fenced or bare)."""
    for m in FENCE_RE.finditer(text):
        block = m.group(1)
        if HUNK_RE.search(block):
            return block
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.startswith("diff --git ") or line.startswith("--- "):
            start = i
            break
    if start is None:
        return ""
    block = []
    for line in lines[start:]:
        if line.strip() == FENCE:
            break
        block.append(line)
    return "\n".join(block)


def is_valid_unified_diff(diff: str) -> bool:
    if not diff or not diff.strip():
        return False
    has_hunk = bool(HUNK_RE.search(diff))
    has_old = bool(re.search(r"^--- \S+", diff, re.M))
    has_new = bool(re.search(r"^\+\+\+ \S+", diff, re.M))
    has_change = bool(re.search(r"^[+-](?![+-])", diff, re.M))
    return has_hunk and has_old and has_new and has_change


def diff_files(diff: str) -> list[str]:
    files: list[str] = []
    for pat in (r"^\+\+\+ (?:b/)?(\S+)", r"^--- (?:a/)?(\S+)"):
        for m in re.finditer(pat, diff, re.M):
            p = m.group(1)
            if p != "/dev/null" and p not in files:
                files.append(p)
        if files:
            break
    return files


def unsafe_diff_paths(diff: str) -> list[str]:
    bad = []
    for m in re.finditer(r"^(?:---|\+\+\+) (?:[ab]/)?(\S+)", diff, re.M):
        p = m.group(1)
        if p.startswith("/") or ".." in p.split("/"):
            bad.append(p)
    return bad


def parse_grok_reply(content: str) -> PatchProposal:
    """Parse FILE / ROOT_CAUSE / CONFIDENCE / UNIFIED_DIFF out of a Grok reply."""
    content = content or ""
    sections: dict[str, str] = {}
    matches = list(LABEL_RE.finditer(content))
    for i, m in enumerate(matches):
        key = re.sub(r"[ _-]", "", m.group(1).upper())
        end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        sections.setdefault(key, content[m.end():end].strip())

    if "UNIFIEDDIFF" in sections:
        diff = _strip_fences(sections["UNIFIEDDIFF"]).strip("\n")
        if not HUNK_RE.search(diff):
            diff = _extract_diff_block(sections["UNIFIEDDIFF"])
    else:
        diff = _extract_diff_block(content)
    diff = diff.strip("\n")
    if diff:
        diff += "\n"

    root_cause = sections.get("ROOTCAUSE", "").strip().strip("*").strip()
    file_sec = sections.get("FILE", "").strip().strip("`*").strip()
    file_path = file_sec.splitlines()[0].strip().strip("`") if file_sec else ""
    if not file_path and diff:
        files = diff_files(diff)
        file_path = files[0] if files else ""

    conf_raw = sections.get("CONFIDENCE", "").lower()
    m = re.search(r"\b(high|medium|low)\b", conf_raw)
    confidence = m.group(1) if m else ""

    if not is_valid_unified_diff(diff):
        return PatchProposal(False, "no_valid_unified_diff", root_cause, file_path, "", confidence or "low")
    if unsafe_diff_paths(diff):
        return PatchProposal(False, "unsafe_diff_path", root_cause, file_path, diff, "low")
    if not confidence:
        confidence = "medium" if root_cause and file_path else "low"
    return PatchProposal(True, "grok_proposal_ready", root_cause, file_path, diff, confidence)


# ---------------------------------------------------------------- Grok call


def build_prompt(repo: str, branch: str, issue_title: str, error_log: str, stack: str, snippet: str) -> str:
    return (
        f"Repo: {repo}\n"
        f"Branch: {branch}\n"
        f"Issue: {issue_title}\n"
        f"Error:\n{error_log[:3000]}\n\n"
        f"Stack:\n{stack[:3000]}\n\n"
        f"Code Context:\n{snippet[:4000]}\n\n"
        "Diagnose the root cause on the failing path only and return a minimal, scoped fix.\n"
        "Reply with exactly these labeled sections:\n"
        "FILE: <path of the file to change>\n"
        "ROOT_CAUSE: <one short paragraph>\n"
        "CONFIDENCE: <high|medium|low>\n"
        "UNIFIED_DIFF:\n"
        + FENCE + "diff\n<unified diff with --- a/path, +++ b/path and @@ hunks>\n" + FENCE
    )


async def generate_fix_with_grok(
    repo: str,
    issue_title: str,
    error_log: str,
    snippet: str,
    branch: str = "",
    stack: str = "",
) -> PatchProposal:
    api_key = os.getenv("XAI_API_KEY", "")
    model = os.getenv("GROK_MODEL", "grok-3")
    gate = preflight_gate(repo, branch, error_log, stack)
    if gate:
        return PatchProposal(False, ";".join(gate), "", "", "", "low")
    if not api_key:
        return PatchProposal(False, "missing_xai_api_key", "", "", "", "low")
    url = os.getenv("XAI_API_URL", XAI_URL)
    prompt = build_prompt(repo, branch, issue_title, error_log, stack, snippet)
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "temperature": 0.1,
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are a surgical bug-fixing engine. Produce minimal, safe patches without unrelated refactors.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                },
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
    except httpx.HTTPStatusError as e:
        return PatchProposal(False, f"grok_http_{e.response.status_code}", "", "", "", "low")
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
        return PatchProposal(False, f"grok_request_failed:{type(e).__name__}", "", "", "", "low")
    return parse_grok_reply(content)
