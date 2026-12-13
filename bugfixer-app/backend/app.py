# backend/app.py
"""Bug Fixer API: run trigger, status, run history, dashboard."""
import asyncio
import hmac
import os
import shutil
import subprocess
import uuid
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, SecretStr

import store
from grok_fixer import generate_fix_with_grok, preflight_gate
from pr_runner import failure_signature, fix_branch_name, gated_verify_patch, open_or_update_pr, pr_body
from remote_runner import normalize_repo, run_remote, valid_token
from triage.extract import triage_output
from triage.models import route_for

app = FastAPI(title="Bug Fixer App")
FRONTEND = Path(__file__).resolve().parent.parent / "frontend" / "index.html"
LANDING = Path(__file__).resolve().parent.parent / "landing" / "index.html"

store.init_db()


class FixRequest(BaseModel):
    repo: str = ""
    branch: str = ""
    issue_title: str = ""
    error_log: str = ""
    stack: str = ""
    snippet: str = ""
    local_path: str = ""       # self-hosted only: local git checkout used instead of cloning
    check_command: str = ""    # e.g. "python -m pytest -q tests/test_calc.py"
    # Customer's fine-grained PAT (Contents + Pull requests: read/write). Used for this run only;
    # never stored or logged. Falls back to the server's GITHUB_TOKEN env var.
    github_token: SecretStr = SecretStr("")


def require_key(x_access_key: str = Header(default="")) -> dict:
    """Access-key check for API endpoints (UI and /healthz stay open)."""
    key = store.lookup_key(x_access_key)
    if not key:
        raise HTTPException(status_code=401, detail="missing_or_invalid_access_key")
    return key


def _git_version() -> str:
    if shutil.which("git") is None:
        return ""
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.strip().replace("git version ", "")


GIT_VERSION = _git_version()


@app.get("/healthz")
async def healthz():
    return {
        "status": "ok",
        "has_xai_key": bool(os.getenv("XAI_API_KEY")),
        "git": GIT_VERSION or None,
        "has_server_github_token": bool(os.getenv("GITHUB_TOKEN")),
    }


def _summary(file_path: str, root_cause: str) -> str:
    root_cause = (root_cause or "").strip().replace("\n", " ")
    if len(root_cause) > 200:
        root_cause = root_cause[:200] + "..."
    return f"{file_path}: {root_cause}" if file_path else root_cause


def _error_text(req: FixRequest) -> str:
    return "\n".join(x for x in (req.stack.strip(), req.error_log.strip()) if x)


async def execute_run(run_id: str, req: FixRequest, signature: str, fix_branch: str) -> None:
    # --- triage: failure_class decides patch vs retry/quarantine before any model call
    triage = triage_output(_error_text(req))
    route = route_for(triage.failure_class)
    if route != "patch":
        store.update_run(run_id, status="skipped", confidence="low",
                         reason=f"triage_routed:{route}:{triage.failure_class.value}")
        return

    # --- diagnosing
    store.update_run(run_id, status="diagnosing")
    proposal = await generate_fix_with_grok(
        repo=req.repo,
        issue_title=req.issue_title,
        error_log=req.error_log,
        snippet=req.snippet,
        branch=req.branch,
        stack=req.stack,
    )
    store.update_run(
        run_id,
        reason=proposal.reason,
        root_cause=proposal.root_cause,
        file_path=proposal.file_path,
        confidence=proposal.confidence,
        patch_diff=proposal.patch_diff,
        patch_summary=_summary(proposal.file_path, proposal.root_cause),
    )
    if not proposal.actionable:
        status = "failed" if proposal.reason.startswith(("grok_http_", "grok_request_failed")) else "skipped"
        store.update_run(run_id, status=status)
        return

    # --- verifying
    store.update_run(run_id, status="verifying")
    if not req.local_path.strip():
        await execute_remote(run_id, req, proposal, signature, fix_branch)
        return
    # Batch verification gate (lease fence -> clean worktree -> tier 1/2 checks -> PASS) before any PR.
    gv = await asyncio.to_thread(
        gated_verify_patch,
        req.local_path.strip(),
        req.branch,
        proposal.patch_diff,
        fix_branch,
        req.check_command,
        repo=req.repo.strip(),
        run_id=run_id,
        error_text=_error_text(req),
    )
    v = gv.verify
    store.update_run(run_id, test_result=v.test_result, reason=v.reason)
    if not v.ok:
        store.update_run(run_id, status="failed")
        return

    # --- PR (one per failure signature)
    owner = (store.get_run(run_id) or {}).get("key_id", "")
    known = store.find_pr_for_signature(req.repo.strip(), signature, key_id=owner)
    pr = open_or_update_pr(
        repo=req.repo.strip(),
        base_branch=req.branch.strip(),
        fix_branch=fix_branch,
        local_path=req.local_path.strip(),
        title=f"Bug Fixer: {req.issue_title.strip() or proposal.file_path or 'automated fix'}",
        body=pr_body(proposal.root_cause, proposal.file_path, proposal.confidence, v.test_result, signature,
                     triage.failure_class.value),
        known_pr_url=known,
    )
    if pr.status in ("created", "updated"):
        store.update_run(run_id, status="pr_ready", reason=pr.reason, pr_url=pr.pr_url)
    elif pr.status == "skipped":
        # Verified locally; PR not opened because gh is unavailable / not logged in.
        store.update_run(run_id, status="verified", reason=f"verified;pr_skipped:{pr.reason}", pr_url=pr.pr_url)
    else:
        store.update_run(run_id, status="failed", reason=pr.reason, pr_url=pr.pr_url)


async def execute_remote(run_id: str, req: FixRequest, proposal, signature: str, fix_branch: str) -> None:
    """Hosted path: clone with the customer's token, verify, push, open/update the PR via REST."""
    token = req.github_token.get_secret_value().strip() or os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        store.update_run(run_id, status="skipped", reason="verification_skipped:missing_github_token")
        return
    if not valid_token(token):
        store.update_run(run_id, status="skipped", reason="verification_skipped:invalid_github_token_format")
        return
    title = f"Bug Fixer: {req.issue_title.strip() or proposal.file_path or 'automated fix'}"

    failure_class = triage_output(_error_text(req)).failure_class.value

    def make_body(test_result: str) -> str:
        return pr_body(proposal.root_cause, proposal.file_path, proposal.confidence, test_result, signature,
                       failure_class)

    res = await asyncio.to_thread(
        run_remote, req.repo.strip(), req.branch.strip(), proposal.patch_diff, fix_branch,
        token, req.check_command, title, make_body, run_id=run_id, error_text=_error_text(req),
    )
    store.update_run(run_id, status=res.status, reason=res.reason, test_result=res.test_result, pr_url=res.pr_url)


@app.post("/api/runs")
async def create_run(req: FixRequest, background: BackgroundTasks, key: dict = Depends(require_key)):
    if store.count_runs_this_month(key["key_id"]) >= key["monthly_limit"]:
        raise HTTPException(status_code=429, detail="monthly_run_limit_reached")
    run_id = str(uuid.uuid4())[:8]
    req.repo = normalize_repo(req.repo)
    signature = failure_signature(req.error_log, req.stack)
    fix_branch = fix_branch_name(req.repo, signature)
    store.create_run(
        run_id, req.repo.strip(), req.branch.strip(), req.issue_title.strip(),
        status="queued", signature=signature, fix_branch=fix_branch, key_id=key["key_id"],
    )
    gate = preflight_gate(req.repo, req.branch, req.error_log, req.stack)
    if gate:
        return store.update_run(run_id, status="skipped", reason=";".join(gate), confidence="low")
    background.add_task(execute_run, run_id, req, signature, fix_branch)
    return store.get_run(run_id)


@app.get("/api/runs")
async def list_runs(limit: int = 100, key: dict = Depends(require_key)):
    return {"runs": store.list_runs(limit=max(1, min(limit, 500)), key_id=key["key_id"])}


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str, key: dict = Depends(require_key)):
    run = store.get_run(run_id)
    # A customer can only see their own runs; other customers' runs look like they don't exist.
    if run is None or run.get("key_id", "") != key["key_id"]:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


@app.get("/api/account")
async def account(key: dict = Depends(require_key)):
    used = store.count_runs_this_month(key["key_id"])
    return {"tier": key["tier"], "monthly_limit": key["monthly_limit"], "used_this_month": used}


class MintKeyRequest(BaseModel):
    tier: str
    label: str = ""
    monthly_limit: int | None = None


@app.post("/api/admin/keys")
async def admin_mint_key(req: MintKeyRequest, x_admin_token: str = Header(default="")):
    """Mint a paid access key without a shell (Render free plan has none).

    Disabled (404) unless BUGFIXER_ADMIN_TOKEN is set. Requires header X-Admin-Token.
    The new key is returned once; only its hash is stored.
    """
    expected = os.getenv("BUGFIXER_ADMIN_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=404, detail="Not Found")
    if not x_admin_token or not hmac.compare_digest(x_admin_token.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="invalid_admin_token")
    try:
        raw = store.mint_key(req.tier, req.label.strip()[:100], req.monthly_limit)
    except ValueError:
        raise HTTPException(status_code=400, detail="unknown_tier")
    return {"access_key": raw, "tier": str(req.tier).lstrip("$")}


@app.get("/", response_class=HTMLResponse)
async def ui():
    if FRONTEND.exists():
        return FRONTEND.read_text(encoding="utf-8")
    return "<h1>Bug Fixer</h1><p>frontend/index.html not found</p>"


@app.get("/landing", response_class=HTMLResponse)
async def landing():
    """Public marketing landing page (static, no build step)."""
    if LANDING.exists():
        return LANDING.read_text(encoding="utf-8")
    raise HTTPException(status_code=404, detail="landing/index.html not found")
