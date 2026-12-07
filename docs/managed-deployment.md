# Managed Deployment & Zero-YAML GitHub Webhooks

Run Morning Star Code Reviews as a persistent Mistral Cloud Managed Workflows
deployment (`msreview-worker`) so target repositories need **zero**
`.github/workflows/*.yml` files and zero copied secrets.

## Architecture

- **Persistent worker (`Dockerfile.worker` + `mistral.json`):** Runs
  `python -m morning_star_review.managed_worker` (or `msreview worker`) as a non-root
  user (`uid 1001`) serving both `morning-star-code-review` (`CodeReviewWorkflow`) and
  `msreview-github-webhook` (`GitHubWebhookWorkflow`).
- **Rotating Mistral Service Account Auth:** Authenticates via
  `MISTRAL_SA_TOKEN_PATH` injected by Mistral Cloud Managed Workflows — no static
  `MISTRAL_API_KEY` is stored in the container. Both the worker and agent subprocesses
  re-read the token file transparently when it rotates.
- **Per-Execution Isolation & GitHub App Token Minting:** Each workflow execution gets
  its own isolated `RunContext`, derived HMAC `seal_key`, temporary `run_dir`, and
  short-lived repository-scoped GitHub App installation token minted on demand from
  `MSREVIEW_APP_CLIENT_ID` and `MSREVIEW_APP_PRIVATE_KEY`.
- **Webhook Routing (`morning_star_review.webhooks`):**
  - Verifies GitHub's `X-Hub-Signature-256` HMAC-SHA256 signature in constant time.
  - Translates `pull_request` (`opened`, `synchronize`, `reopened`, `ready_for_review`),
    `issue_comment` (`/msreview review`, `/msreview full`, `/msreview dismiss`), and
    `pull_request_review_comment` (`/msreview ask`, `@<bot>`, `/msreview dismiss`)
    events into `ReviewRequest`s and dispatches `CodeReviewWorkflow` as a child workflow.
  - Ignores bot-authored comments, non-PR issues, and non-triggering chatter.

## Deploying to Mistral Cloud Managed Workflows

1. **Create workspace secrets** in your Mistral workspace:
   - `MSREVIEW_APP_CLIENT_ID` — your GitHub App's Client ID
   - `MSREVIEW_APP_PRIVATE_KEY` — your GitHub App's PEM private key
   - `MSREVIEW_WEBHOOK_SECRET` — shared HMAC secret configured on your GitHub App webhook
2. **Deploy `msreview-worker`** using `mistral.json` and `Dockerfile.worker` at the
   repository root (defaults to region `nl-north-1`).
3. **Configure GitHub App Webhook:**
   - Enable the webhook in your GitHub App settings and point it to your Mistral
     Webhook endpoint (`https://webhooks.mistral.ai/providers/github/sources/{webhook_id}`)
     routed to `msreview-github-webhook`.
   - Subscribe to **Pull request**, **Issue comment**, and **Pull request review
     comment** events.
   - Install the GitHub App on any repository you want reviewed — no workflow YAML file
     or repository secrets are required.

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `MISTRAL_SA_TOKEN_PATH` | Managed Cloud | Path to rotating Mistral service-account token (fallback: `MISTRAL_API_KEY`) |
| `MSREVIEW_APP_CLIENT_ID` | Recommended | GitHub App Client ID for minting per-repo installation tokens |
| `MSREVIEW_APP_PRIVATE_KEY` | Recommended | GitHub App private key PEM (raw or `\n`-escaped; or set `MSREVIEW_APP_PRIVATE_KEY_PATH`) |
| `MSREVIEW_WEBHOOK_SECRET` | Webhooks | GitHub webhook HMAC-SHA256 secret |
| `MSREVIEW_BOT_LOGIN` | Optional | Bot login (auto-discovered via `GET /app` when App credentials are set) |
| `DEPLOYMENT_NAME` | Optional | Managed deployment name (default: `msreview-worker`) |
| `MSREVIEW_RUN_ROOT` | Optional | Per-execution scratch directory (default: `/tmp/msreview-runs`) |
| `MSREVIEW_SEAL_SECRET` | Optional | Master HMAC key for sealing activity payloads (random per boot if omitted) |
| `MSREVIEW_DEADLINE_MINUTES` | Optional | Per-review wall-clock deadline in minutes (20–300, default: `25`) |
| `MSREVIEW_ALLOW_FORK_PRS` | Optional | Set `true` to auto-review PRs from untrusted fork authors without maintainer approval (default: `false`) |
| `MSREVIEW_TELEMETRY` | Optional | Set `true` to keep OpenTelemetry enabled in agent subprocesses |

## Coding-Agent MCP Server (`msreview mcp`)

Coding agents (such as Mistral Vibe, Claude Code, or Cursor) can connect to
`msreview mcp` over stdio JSON-RPC 2.0:

```json
{
  "mcpServers": {
    "morning-star-review": {
      "command": "msreview",
      "args": ["mcp"]
    }
  }
}
```

Available MCP tools:

- **`review_local_diff`**: Run a local review on uncommitted changes, staged changes, or
  a git range (`main..HEAD`) and receive structured JSON findings (`verdict`, `ready`,
  `blocking`, `findings`, `cost_usd`, `usage`, `coverage`). Requires `MISTRAL_API_KEY`
  or `MISTRAL_SA_TOKEN_PATH`.
- **`get_pr_findings`**: Fetch open (or all) structured findings and remembered rules
  from a PR's Morning Star summary comment. Requires `bot_login` (or `MSREVIEW_BOT_LOGIN`)
  to verify the summary comment author.
- **`dismiss_finding`**: Post `/msreview dismiss <finding_id> <reason> [--remember <rule>]`
  to a PR. Requires `GITHUB_TOKEN` (or `MSREVIEW_GITHUB_TOKEN`).
