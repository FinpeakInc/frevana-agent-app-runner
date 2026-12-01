# Frevana Agent App Runner

Paste the following into Codex or Claude Code and replace `<AGENT_APP_URL>` with a Frevana Agent App share link. Append a task or input if you already know what you want the App to do. Otherwise, the agent first reads the App's tasks and suggests what you can do.

```text
Help me install this Agent App:
<AGENT_APP_URL>

Follow the instructions at https://frevana.com/SKILL.md
```

## Browser authorization

The agent uses Python 3.10+ to install the pinned PyPI package in a user-owned virtual environment, then runs `frevana-runner prepare "<share URL>"`. Platform-specific commands and task instructions are in the [installation guide](https://frevana.com/SKILL.md).

The share URL selects dev or production automatically; an explicit `--environment` must match it. On first use, open the printed authorization URL in a browser on this computer, sign in and choose Allow. The Runner receives the callback, stores credentials in the system credential store and renews them automatically. Preparing downloads the App snapshot and makes its jobs and scripts available locally. The agent uses `frevana-runner exec` when you choose a task.

Complete the browser authorization within 10 minutes. If the page says authorization could not be completed, run `prepare` again to open a fresh link; refreshing an expired page does not restart authorization.

Each environment has its own registration, credentials and cached results. Existing legacy Runner credentials are not imported. Copies from the same grant reuse saved results; a new grant starts a separate cache without deleting old files.

`frevana-runner logout` clears local production credentials. For dev use `frevana-runner --environment development logout`. To revoke the server authorization too, open the Authorized apps URL printed by logout and locate its grant ID.

## Deployment prerequisites

Enable the `agent_app_external_run` scenario and assign `POST /agent-app-shares/:share_code/download` and `GET /subscriptions/user` through the existing OAuth scenario admin page, along with the business operations required by the package. Before asking the user to authorize, the Runner checks that the public resource metadata advertises the `agent_app_external_run` scope. The server checks current download and business permissions on each request; adding an operation does not require new consent. Existing credentials, including older route-hash scopes, are reused and renewed without changing their grant or cache. A download rejected with HTTP 403 leaves the authorization intact so it can be reused after access is restored. Publish this Runner version before enabling `NEXT_PUBLIC_AGENT_APP_RUNNER_ENABLED=true` in the Web build, independently for each environment.

## Credit shortfalls and continuing work

`frevana-runner credits "<share URL>"` reads the current authorization's balance through `GET /subscriptions/user`. JSON output contains `balance_status` (`known` or `unknown`), `available_credits` (a number or `null`), `top_up_url`, and `upgrade_url`. Exit code 1 and an `error` mean the balance could not be confirmed, not that it is zero. This command does not need to download or execute the App and does not calculate task consumption.

During `exec`, an observed Frevana credit refusal produces at most one JSON event on stderr with `event: "frevana_credit_required"`, `code: "insufficient_credits"`, and the same billing links. The child process keeps its stdout, stderr and exit code; responses are forwarded unchanged and no request is retried. Observation covers bounded JSON error responses, failed task envelopes and SSE error events, including gzip/deflate. Each JSON body or SSE event is limited to 64 KiB for inspection; larger payloads, binary data and unsupported content encodings pass through without inspection. Scripts using a hardcoded API origin bypass the relay, so their explicit errors must still be handled using the guide.

The agent checks which results actually exist, explains the unfinished steps and offers the existing recharge and upgrade pages. The chat tells the user to use the authorized Frevana account and return with "continue" after purchasing. On return, the agent checks the balance and existing job status, then uses the App's existing resume support. The Runner does not terminate scripts, perform automatic payment or introduce a generic task-resume engine.

## Publish the package and update the website

Run these commands from the Runner checkout. The release script uses `uv` and keeps the publishing token in macOS Keychain. On first use or after rotation, create a [PyPI token](https://pypi.org/manage/account/#api-tokens) scoped to `frevana-agent-app-runner` and paste it at the hidden terminal prompt.

```bash
uv run --script scripts/release.py configure-keychain
```

1. Set the version in `pyproject.toml` and update the package pins and virtual environment paths in `SKILL.md`. From the release checkout, run `uv run --script scripts/release.py build`. It runs the tests, builds a wheel and source distribution in a fresh directory under `dist/`, checks the metadata and smoke-tests a fresh installation of the wheel.
2. Run `uv run --script scripts/release.py publish <artifact-directory>` with the directory printed by the build. The script uploads the two files, compares their SHA-256 hashes with PyPI and verifies a fresh installation of the exact published version. Keep the same directory for any upload retry. Before rolling out a release with new OAuth operations, verify the deployment prerequisites above and prepare a test share.
3. With `frevana-web` checked out next to this repo, run `uv run --script scripts/release.py sync-guide`. It checks that both artifacts for the guide's pinned version are on PyPI before copying the Markdown to `frevana-web/public/SKILL.md`. For documentation-only edits, begin here using the existing published pin.
4. Include the guide in the Web change. After it lands in `master`, run the Web repository's **Deploy Production** workflow from `master` and wait for it to succeed. Run `uv run --script scripts/release.py verify-guide` to compare the production response with the local Markdown. When introducing a new prompt link, switch the Web copy prompt after its destination is live.
