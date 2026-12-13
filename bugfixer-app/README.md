# Bug Fixer (starter)

One loop: ingest an error/issue -> Grok diagnosis + minimal patch -> shallow-clone the repo and verify the patch in a temp git worktree -> push one fix branch per failure signature and open or update its PR -> log the run in SQLite.

```
bugfixer-app/
├── backend/
│   ├── app.py            # API + health check + run trigger endpoints + access-key check
│   ├── grok_fixer.py     # Builds Grok prompt, parses FILE/ROOT_CAUSE/CONFIDENCE/UNIFIED_DIFF, gates bad input/output
│   ├── pr_runner.py      # Applies patch in temp worktree, runs check command; gh-CLI PRs for self-hosted local checkouts
│   ├── remote_runner.py  # Hosted path: clone with the customer's token, verify, git push over HTTPS, PR via GitHub REST API
│   ├── store.py          # SQLite: runs, status, diffs, PR URLs, hashed access keys
│   ├── triage/           # Failure fingerprint payload + lease fence + pre-PR verification gate
│   ├── mint_key.py       # CLI to mint an access key
│   └── tests/
└── frontend/
    └── index.html        # Dashboard: submit runs, watch status, inspect diffs and PRs
```

## Setup

```bash
cd bugfixer-app
python3 -m venv .venv && . .venv/bin/activate
pip install -r backend/requirements.txt
```

## How to run it

```bash
cd backend
export XAI_API_KEY="your_xai_api_key"
uvicorn app:app --reload --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 for the dashboard. `GET /healthz` is open and reports `has_xai_key`.

## Access keys (tiers $79 / $349 / $899)

All `/api/*` endpoints need an `X-Access-Key` header. Keys are stored only as SHA-256 hashes.

```bash
cd backend
python mint_key.py --tier 79            # or 349, 899; optional --label NAME --limit N
```

The key is printed once; paste it into the dashboard's Access key field.

Default monthly run limits (change in `store.TIERS`): $79 = 50, $349 = 300, $899 = 2000. Over the limit returns HTTP 429.

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | /healthz | none | health |
| GET | / | none | dashboard |
| POST | /api/runs | X-Access-Key | start a run |
| GET | /api/runs | X-Access-Key | run history |
| GET | /api/runs/{run_id} | X-Access-Key | one run incl. diff and test output |
| GET | /api/account | X-Access-Key | tier, monthly limit, runs used this month |
| GET | /landing | none | marketing landing page (landing/index.html) |

Run statuses: queued, diagnosing, verifying, pr_ready, verified (verified, PR skipped), skipped, failed.

### Starting a run (`POST /api/runs`)

```json
{
  "repo": "owner/name or https://github.com/owner/name",
  "branch": "main",
  "issue_title": "add() returns wrong result",
  "error_log": "<paste the failing test output / stack trace>",
  "github_token": "<fine-grained PAT>",
  "check_command": "python -m pytest -q"
}
```

`github_token` is a fine-grained personal access token limited to the target repo with
**Contents: Read and write** and **Pull requests: Read and write**. It is used only for that run:
it is never written to the database or logs, is passed to git through a `GIT_ASKPASS` helper
(not in the URL, argv or `.git/config`), is not visible to the check command, and is redacted
from any output. If omitted, the server's `GITHUB_TOKEN` env var is used when set.

## Configuration

| Env var | Default | Purpose |
|---|---|---|
| XAI_API_KEY | unset | Grok API key; runs are skipped with `missing_xai_api_key` if absent |
| GROK_MODEL | grok-3 | model name |
| BUGFIXER_DB | ../data/runs.db | SQLite path |
| BUGFIXER_CHECK_COMMAND | python -m pytest -q | check command run in the verification worktree |
| BUGFIXER_CHECK_TIMEOUT | 600 | seconds |
| GITHUB_TOKEN | unset | optional fallback token when a run doesn't send `github_token` |
| BUGFIXER_ALLOW_PUSH | 1 | hosted path pushes + opens PRs by default; set `0` to stop at `verified` |
| BUGFIXER_CLONE_TIMEOUT / BUGFIXER_PUSH_TIMEOUT / BUGFIXER_INSTALL_TIMEOUT | 180 / 120 / 300 | seconds |
| GITHUB_API_URL / BUGFIXER_GIT_BASE | https://api.github.com / https://github.com | for GitHub Enterprise or tests |
| XAI_API_URL | https://api.x.ai/v1/chat/completions | Grok endpoint override (tests) |

## How a hosted run verifies and ships a fix (no shell, no gh CLI)

1. `git clone --depth 1 --branch <branch>` over HTTPS into a temp dir.
2. Apply the diff in a detached worktree; if `requirements.txt` exists, best-effort
   `pip install --target <tmp> -r requirements.txt` (timeout; failures are noted and the check still runs).
3. Run the check command (default `python -m pytest -q`) with a minimal environment
   (no tokens or server secrets).
4. If it passes: commit, `git push --force` to `bugfixer/<hash(repo + signature)>`, then open a PR
   via the GitHub REST API, or update the body of the open PR for that branch.
5. The temp dir is always deleted.

Skip/fail reasons include `verification_skipped:missing_github_token`,
`verification_skipped:invalid_github_token_format`, `clone_failed:auth`,
`clone_failed:branch_not_found`, `clone_failed:repo_not_found_or_no_access`, `patch_does_not_apply`,
`check_failed`, `push_failed:no_write_access`, `pushed:<branch>;pr_create_failed:http_<code>`.

Security note: the check command runs the customer's repo code on the server. It gets no secrets,
but it shares the instance with the app.

Self-hosted alternative: send `local_path` (a git checkout on the server) instead of a token; that
path uses the `gh` CLI and needs `BUGFIXER_ALLOW_PUSH=1` to push.

## GitHub PRs

- One fix branch per failure signature: `bugfixer/<hash(repo + error signature)>`, so re-runs update the same branch/PR.
- Hosted runs (token) push with git over HTTPS and use the GitHub REST API; no `gh` CLI needed.
- Local-checkout runs use the `gh` CLI. If `gh` is missing or not logged in, the run stops at `verified` with reason `pr_skipped:gh_not_logged_in`; pushing there needs `BUGFIXER_ALLOW_PUSH=1`.

## Tests

```bash
cd backend && python -m pytest -q tests
```
Grok is mocked in tests; no API key needed.

## Diagnostic triage and the pre-PR gate (backend/triage/)

Every failure becomes one `DiagnosticTriagePayload` (pydantic models + `diagnostic_triage_payload.schema.json`,
JSON Schema draft 2020-12): run/lease/idempotency ids, base commit, a 16-hex `signature_hash`, a `failure_class`,
the failing target, location, a short signal summary, up to 8 app frames and a retry policy.

- **failure_class routing:** `logic_defect` and `spec_or_config_mismatch` get a patch attempt.
  `test_harness_or_flaky` and `env_or_dependency` are not sent to the model; the run is skipped with
  `triage_routed:retry:<class>`.
- **Signature:** ANSI codes, timestamps, UUIDs, hex tokens, run_/lease_/idem_ ids, temp paths and line numbers are
  normalized away, so the same root cause hashes the same across runs. File paths drop only a literal `./` prefix
  (`.github/...` is kept intact).
- **Gate (runs before any push/PR):** lease + idempotency fence (no-op if the lease expired or the base branch
  moved) -> clean worktree at the base commit -> apply the patch -> tier 1 (optional `BUGFIXER_LINT_CMD`,
  `BUGFIXER_TYPECHECK_CMD`, and the failing pytest node) -> tier 2 (the check command). If the old signature still
  shows up the item is quarantined; other failures are retried until `max_patch_attempts`. Only `PASS` opens a PR.
- **Lease store:** SQLite next to the runs DB by default. Redis is used only if `REDIS_URL` is set and reachable;
  it is never required.
