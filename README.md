# Frevana Agent App Runner

Paste the following into Codex or Claude Code and replace `<AGENT_APP_URL>` with a Frevana Agent App share link. Append a task or input if you already know what you want the App to do. Otherwise, the agent first reads the App's tasks and suggests what you can do.

```text
Help me install this Agent App:
<AGENT_APP_URL>

Follow the instructions at https://frevana.com/SKILL.md
```

## Installation and browser authorization

Before the first `frevana-runner prepare "<share URL>"` for new work in each chat, the agent runs `python -m pip install --upgrade frevana-agent-app-runner` in `~/.frevana/agent-app-runner/venv` with Python 3.10+. This selects the latest compatible stable release on PyPI. The agent reuses that executable throughout the chat and skips upgrades during active tasks and recovery, including in a new chat. Keep older versioned environments available for unfinished tasks. Authorization and App caches survive the switch to the shared environment. See the [installation guide](https://frevana.com/SKILL.md) for platform-specific commands.

The share URL selects dev or production automatically; an explicit `--environment` must match it. On first use, open the printed authorization URL in a browser on this computer, sign in and choose Allow. The Runner receives the callback, stores credentials in the system credential store and renews them automatically. Preparing downloads the App snapshot and makes its jobs and scripts available locally. The agent uses `frevana-runner exec` when you choose a task.

Complete the browser authorization within 10 minutes. If the page says authorization could not be completed, run `prepare` again to open a fresh link; refreshing an expired page does not restart authorization.

Each environment has its own registration, credentials and cached results. Existing legacy Runner credentials are not imported. Copies from the same grant reuse saved results; a new grant starts a separate cache without deleting old files.

`frevana-runner logout` clears local production credentials. For dev use `frevana-runner --environment development logout`. To revoke the server authorization too, open the Authorized apps URL printed by logout and locate its grant ID.

## Deployment prerequisites

Enable the `agent_app_external_run` scenario and assign the following operations through the existing OAuth scenario admin page in both dev and production, along with the business operations required by the package:

- `POST /agent-app-shares/:share_code/download` — download the shared package.
- `GET /subscriptions/user` — check the authorized account's balance.
- `GET /users/me` — identify the account for persistent App instances (new in 0.1.2).
- `PUT /ai-team/:team_id` — register an App instance with `type: "skillpack"` (new in 0.1.2).
- `GET /credits/usage-by-run` — query attributed run consumption (new in 0.1.2).

The Runner calls these routes beneath the environment's OAuth resource path, `/agent-app-external-run`, using its current access token. Before asking the user to authorize, it checks that the public resource metadata advertises the `agent_app_external_run` scope. The server checks current permissions on each request; adding an operation does not require new consent. Existing credentials, including older route-hash scopes, are reused and renewed without changing their grant or package cache. A preparation request rejected with HTTP 403 leaves the authorization intact so it can be reused after access is restored. Enable required permissions before publishing a release that uses them. Set `NEXT_PUBLIC_AGENT_APP_RUNNER_ENABLED=true` independently for each Web environment.

## Frevana API requests from skills

Each `exec` starts a relay at `http://127.0.0.1:<port>` and sets both `FREVANA_API_BASE_URL` and `FREVANA_API_BASE` to that address. Append the business path (for example, `/socialcrawl/tasks`) and send `FREVANA_TOKEN` as a Bearer token only to this relay. Read these values from the environment on every execution, including when resuming with `--run-id`. The token is unique to this execution and expires when the relay closes.

The relay adds `/agent-app-external-run` unless the request already starts with that exact path segment. It replaces the local token with the current OAuth access token before forwarding. Skills that hardcode the public API address cannot use the local token there.

## App instances and run credit usage

`prepare` returns `app_instance_id` and `auth_id` in addition to the existing package metadata. It identifies the current account through `/users/me` and associates an instance UUID with the download descriptor's `share_id` (not the URL's share code). Instance records are saved at `~/.frevana/agent-app/ids/<environment>/<sha256(auth_id)>/<sha256(share_id)>.json`. Each record contains the account, share and App IDs, `app_instance_id`, and a `registered` flag, without credentials. A file lock and atomic writes protect concurrent preparation. The UUID is saved before the first registration request, so retrying a lost response uses the same ID with the existing create-or-update endpoint. Once confirmed, registration is skipped. Reauthorization by the same account, snapshot updates and Runner upgrades reuse this cache; clearing it or using another computer creates a new instance. A legacy prepared package is registered on its first execution without another download.

```bash
# A new logical task gets a fresh UUID.
frevana-runner exec "<share URL>" -- <program> <args...>

# Subsequent steps, status checks and recovery keep the same RUN_ID.
frevana-runner exec --run-id "<RUN_ID>" "<share URL>" -- <program> <args...>

# Read the matching record array without executing a task.
frevana-runner usage "<share URL>" "<RUN_ID>"
```

`--run-id` must precede the share URL because everything after the share belongs to the child command. Before execution, the Runner saves the run's environment, account, share, App and instance IDs at `~/.frevana/agent-app/runs/<environment>/<sha256(auth_id)>/<sha256(share_id)>/<run_id>.json`. Recovery validates this binding, including after reauthorization to the same account. It never guesses the latest run. Package outputs still use the existing grant-scoped cache, so keep the original work directory when recovering work.

A `frevana_run_started` event on stderr contains `run_id` and `app_instance_id`. The child and its descendants receive `FREVANA_AGENT_RUN_ID` and `FREVANA_AGENT_APP_INSTANCE_ID`, overriding inherited values without changing the parent shell. Skills forward attribution themselves; the relay does not inject headers for old skills. Reusing an ID groups attribution and does not make paid submissions idempotent.

After a script exits, the Runner reads `/credits/usage-by-run?run_id=...` with the current token, verifies that the authorization has not changed, and selects the row matching both the run and instance. A matching row emits `frevana_run_usage` on stderr with `run_id`, `team_id`, and `credits_consumed`. Values are cumulative, including earlier steps and recovery; do not add successive totals together. Async work may settle later, so query again when it completes. Recorded zero is valid. No matching record produces no consumption event or user-facing hint, including for old skills that omit attribution. Automatic query errors are also silent and preserve the script's stdout and exit code; the usage request has a 10-second network timeout. Explicit `usage` returns the matching array or `[]`, and reports lookup errors with exit code 1. It never registers an instance, starts a task or infers consumption from balance changes.

## Credit shortfalls and continuing work

`frevana-runner credits "<share URL>"` reads the current authorization's balance through `GET /subscriptions/user`. JSON output contains `balance_status` (`known` or `unknown`), `available_credits` (a number or `null`), `top_up_url`, and `upgrade_url`. Exit code 1 and an `error` mean the balance could not be confirmed, not that it is zero. This command does not need to download or execute the App and does not calculate task consumption.

During `exec`, an observed Frevana credit refusal produces at most one JSON event on stderr with `event: "frevana_credit_required"`, `code: "insufficient_credits"`, and the same billing links. The child process keeps its stdout, stderr and exit code; responses are forwarded unchanged and no request is retried. Observation covers bounded JSON error responses, failed task envelopes and SSE error events, including gzip/deflate. Each JSON body or SSE event is limited to 64 KiB for inspection; larger payloads, binary data and unsupported content encodings pass through without inspection. Scripts using a hardcoded API origin bypass the relay, so their explicit errors must still be handled using the guide.

The agent checks which results actually exist, explains the unfinished steps and offers the existing recharge and upgrade pages. The chat tells the user to use the authorized Frevana account and return with "continue" after purchasing. On return, the agent checks the balance and existing job status, then uses the App's existing resume support. The Runner does not terminate scripts, perform automatic payment or introduce a generic task-resume engine.

## Publish the Runner

Routine releases only require a PyPI upload. Keep the CLI compatible with the live guide so users can upgrade without a Web deployment.

Run these commands from the Runner checkout. The release script uses `uv` and keeps the publishing token in macOS Keychain. On first use or after rotation, create a [PyPI token](https://pypi.org/manage/account/#api-tokens) scoped to `frevana-agent-app-runner` and paste it at the hidden terminal prompt.

```bash
uv run --script scripts/release.py configure-keychain
```

1. Set the new version in `pyproject.toml`. Run `uv run --script scripts/release.py build`. It runs the tests, builds a wheel and source distribution in a fresh directory under `dist/`, checks the metadata and smoke-tests a fresh installation of the wheel.
2. Run `uv run --script scripts/release.py publish <artifact-directory>` with the directory printed by the build. The script uploads the two files, compares their SHA-256 hashes with PyPI and verifies a fresh installation of the exact published version. Keep the same directory for any upload retry. Before rolling out a release with new OAuth operations, verify the deployment prerequisites above and prepare a test share.

## Update the website guide

Edit this repository's `SKILL.md` only when installation or task instructions change. If the guide relies on new Runner behavior, publish and verify the stable release before deploying the guide. Documentation-only changes can ship independently.

1. With `frevana-web` checked out next to this repo, run `uv run --script scripts/release.py sync-guide`. This copies the local guide to `frevana-web/public/SKILL.md` without contacting PyPI.
2. Include the guide in the Web change. After it lands in `master`, run the Web repository's **Deploy Production** workflow from `master` and wait for it to succeed. Run `uv run --script scripts/release.py verify-guide` to compare the production response with the local Markdown. When introducing a new prompt link, switch the Web copy prompt after its destination is live.
