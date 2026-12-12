# Bug Fixer (starter)

One loop: ingest an error/issue -> Grok diagnosis + minimal patch -> verify in a temp git worktree -> open or update one PR per failure signature -> log the run in SQLite.

```
bugfixer-app/
├── backend/
│   ├── app.py            # API + health check + run trigger endpoints + access-key check
│   ├── grok_fixer.py     # Builds Grok prompt, parses FILE/ROOT_CAUSE/CONFIDENCE/UNIFIED_DIFF, gates bad input/output
│   ├── pr_runner.py      # Applies patch in temp worktree, runs check command, updates/opens one PR per signature
│   ├── store.py          # SQLite: runs, status, diffs, PR URLs, hashed access keys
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

Run statuses: queued, diagnosing, verifying, pr_ready, verified (verified locally, PR skipped), skipped, failed.

## Configuration

| Env var | Default | Purpose |
|---|---|---|
| XAI_API_KEY | unset | Grok API key; runs are skipped with `missing_xai_api_key` if absent |
| GROK_MODEL | grok-3 | model name |
| BUGFIXER_DB | ../data/runs.db | SQLite path |
| BUGFIXER_CHECK_COMMAND | python -m pytest -q | check command run in the verification worktree |
| BUGFIXER_CHECK_TIMEOUT | 600 | seconds |

Verification needs a local git checkout of the target repo (`local_path` in the request or the dashboard field).

## GitHub PRs

- One fix branch per failure signature: `bugfixer/<hash(repo + error signature)>`, so re-runs update the same branch/PR.
- PR calls use the `gh` CLI. If `gh` is missing or not logged in, the run stops at `verified` with reason `pr_skipped:gh_not_logged_in`.
- Pushing the fix branch is off by default. Set `BUGFIXER_ALLOW_PUSH=1` to allow the runner to push and open or update the PR.

## Tests

```bash
cd backend && python -m pytest -q tests
```
Grok is mocked in tests; no API key needed.
