# Roadmap (v0.4.0 → v1.0.0)

This document captures the technical plan to take Morning Star Code Reviews from `v0.3.0` to a best-in-class, 100% open-source, Mistral-native code reviewer.

## Guiding Principles

- **Mistral-native end to end:** models hosted on Mistral Cloud (including flagship coding/reasoning models like `zai-glm-5-4` and `mistral-large-4`), durable orchestration on Mistral Workflows, and zero-YAML hosting via Mistral Managed Deployments and Mistral Webhooks/Triggers.
- **High signal, honest verdicts:** never guess `clean`, never drop a verified bug, and never leave an already-fixed bug stuck open.
- **Fast and traceable on every push:** every push and PR command should give immediate, unambiguous feedback in GitHub (Check Runs, concise incremental reviews, explicit commands) for both human maintainers and coding agents.
- **Zero execution of untrusted PR code:** preserve the read-only, prompt-injection-hardened security boundary across all phases.

---

## v0.4.0 — Push Reliability, GLM-5.4, and Daily-Driver UX

Eliminate push flakiness, stuck findings, silent skips, and slow incremental updates.

### 1. Mistral-hosted GLM-5.4 (`zai-glm-5-4`) & Cached Token Pricing
- Add `zai-glm-5-4` (GA, third-party, 1M context, 128K output, Loop Transformer, multimodal) to `MODEL_TABLE` (`core/models.py`), `DEFAULT_ALLOWED_MODELS` (`core/contract.py`), and `action.yml`.
- Replace `zai-glm-5-3` with `zai-glm-5-4` as the default primary explorer and verifier in `best`, `balanced`, and `single` presets (keeping `zai-glm-5-3` supported in `MODEL_TABLE` and `DEFAULT_ALLOWED_MODELS` for backward compatibility).
- Track `price_cached_in` per model in `ModelInfo` ($0.14/1M for `zai-glm-5-4` / `zai-glm-5-3`, $0.07/1M for `mistral-large-4`, $0.03/1M for `zai-glm-5-3-flash`, $0.006/1M for `deepseek-v4-1-flash-1017`) and charge cached input tokens at their actual cached rate in `estimate_cost()` so cost estimates and budgets reflect real spend.

### 2. Prior-Finding Reconciliation & Version-Skip Fixes
- **Stop single-line evidence vetoes (`review/reconcile.py`):** store a compact normalized context fingerprint (`context_hash` / surrounding lines) on `PriorFinding` and pass incremental diff hunks into `reconcile_priors`. When the incremental diff modifies the surrounding neighborhood of a prior finding (e.g., adding a guard above/below, wrapping in `try/finally`, adding an `else:` branch) and explorer consensus reports `fixed`, mark the prior as fixed instead of overriding it because one line stayed verbatim.
- **Re-anchor carried findings:** map carried open findings' line numbers against the current head file so summary links stay accurate as lines shift across commits.
- **Fix version-skip mismatch (`github/fetch.py`):** reuse `diff.incremental.major_version` in `decide_skip` instead of `_major()` so `0.x` → `0.(x+1)` upgrades trigger a full re-review instead of skipping as `already_reviewed`.

### 3. Command Suite (`/msreview review`, `/msreview full`) & Workflow Trigger Hygiene
- Extend `github/commands.py` to support:
  - `/msreview review`: force a review of the current PR head (including draft PRs and bypassing `already_reviewed` / `carry_over`).
  - `/msreview full`: force a full-PR review regardless of prior state.
  - `/msreview dismiss <id> [<id> ...] [reason]`: unchanged zero-model fast path.
- Update the workflow template (`morning-star-code-review.yml.tmpl` and `examples/workflows/morning-star-code-review.yml`):
  - Trigger `issue_comment` on `types: [created]` only (drop `edited` to cut bot-edit `skipped` run noise in Actions).
  - Match `/msreview ` commands from authorized collaborators.
  - Add `workflow_dispatch` with `pr_number` and `full` inputs for manual triggers.
  - Short-circuit skipped draft pushes cleanly before installing Python environments where possible.

### 4. GitHub Check Runs (`checks: write`) & Per-Push Visibility
- Add `github/checks.py` to create/update a `Morning Star Code Review` Check Run on every pushed `head_sha`:
  - `in_progress` while reviewing.
  - `skipped` / `neutral` on draft skips, `already_reviewed`, or `superseded`, with a clear hint (e.g., *"Draft PR skipped — comment `/msreview review` to run"*).
  - `success` when ready to merge, or `neutral` / `action_required` when blocking findings remain or coverage is incomplete, linking directly to the pinned summary comment.
- Gracefully degrade on HTTP 403 if an existing App installation does not yet have `Checks: Read & write` (log a single note; never fail the review).
- Write clear GitHub Actions step summaries (`$GITHUB_STEP_SUMMARY`) for skipped and superseded runs as well.

### 5. Faster, Smarter Incremental Pushes
- Add optional `review.incremental_preset` and `review.incremental_max_lines` in `.morning-star-review.yml` (`core/config.py`) so small follow-up pushes can automatically run a faster/cheaper preset (e.g., `balanced` or `single`) while initial/full PR reviews keep `best`.
- Improve `diff/incremental.py` so merging the base branch into a PR branch (sync merges) does not blindly force a full-PR reset when the PR-introduced diff only changed in a subset of files.

---

## v0.5.0 — 100% Apache-2.0 Runtime, Local Pre-PR Reviews, & Workflows 4.x

Remove the proprietary runtime dependency, cut CI boot latency in half, unlock local pre-PR reviews, and upgrade to current Mistral Workflows SDKs.

1. **Pure Apache-2.0 Agent Loop on `mistralai` SDK:**
   - Replace the `mistralai-agents` / proprietary `mistralai-vibe-harness` dependency (`agent/runner.py`, `agent/hooks.py`) with a lightweight, pure-Python async tool-calling loop directly over the Apache-2.0 `mistralai` SDK using the same 5 read-only tools (`agent/tools.py`), `Meter` budgets, shared rate-limit cooldowns, and rescue turns.
   - Collapse the two-venv CI installation (`venv-worker` + `venv-agent`) into a single venv in `action.yml`, cutting setup time and removing the proprietary-component caveat from `README.md`.
   - Structure prompts for maximum Mistral prefix-cache reuse and support `zai-glm-5-4` multimodal/thinking content cleanly.
2. **Upgrade to `mistralai-workflows >= 4.0`:**
   - Migrate `@workflows.workflow.define(...)` in `workflow.py` off removed 3.x kwargs (`workflow_display_name`, `workflow_description`) and verify worker/deployment APIs against 4.x.
   - Add an opt-in `local: "true"` Action input for GitHub Actions users who want single-job execution without accumulating per-PR deployment records in Mistral Studio.
3. **Local Pre-PR Review (`msreview diff`):**
   - Review uncommitted working-tree changes or `<base>..HEAD` locally before pushing, with human Markdown and coding-agent JSON output (`--format agent`).
4. **Distribution & Enterprise Readiness:**
   - Publish `morning-star-code-reviews` to PyPI (`uvx msreview`), list the Action on GitHub Marketplace, and support custom `GITHUB_API_URL` for GitHub Enterprise Server.

---

## v0.6.0 — Best-in-Class Review Quality & Open Real-World Benchmark

Push precision, recall, and cross-file reasoning beyond closed commercial reviewers and prove it publicly.

1. **Tree-sitter Structural Context Prepass (`diff/related.py`):**
   - Replace regex `git grep` heuristics with local read-only Tree-sitter parsing (Python, TypeScript/JS, Go, Rust, Java, C/C++) to surface:
     - **Callers** of modified functions/methods across the repository (catching broken callers, not only broken callees).
     - Enclosing class/function signatures, type/interface/schema definitions, and corresponding test files.
2. **Repository Guidance & Persistent Dismissal Memory:**
   - Auto-ingest bounded base-branch repo instructions (`AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`), opt-out via `.morning-star-review.yml`.
   - Support `/msreview dismiss <id> --remember <rule>` to propose or record durable repo-level review rules from false positives.
3. **Specialized Ensemble Lenses & Interactive Thread Q&A:**
   - Give parallel explorers optional complementary review lenses (correctness/contracts, security/auth/data-flow, reliability/resource/concurrency bounds) while preserving consensus voting.
   - Support replying to bot inline review threads (`/msreview ask ...` or direct mention): the verifier answers in-thread with code citations and can auto-dismiss if the discussion proves the finding false.
4. **Unsaturated Open PR Benchmark (`eval/`):**
   - Curate 50–100 real bug-introducing PRs from open-source repositories (verified by subsequent fix commits) plus 50 clean / false-positive-trap PRs to directly measure verifier refutation rate.
   - Publish reproducible precision, recall, false-positive rate, cached-adjusted cost, and p50/p95 latency across presets (`best`, `balanced`, `mistral`, `single`, `fast`).

---

## v1.0.0 — Mistral-Native Managed Deployment & GitHub Webhooks (Zero-YAML Mode)

Deliver the zero-configuration GitHub App experience natively on Mistral Cloud.

1. **Persistent Managed Workflow Deployment:**
   - Ship a production `Dockerfile.worker` and `mistral.json` for Mistral Cloud Managed Workflows (`nl-north-1`), authenticating via rotating service-account tokens (`MISTRAL_SA_TOKEN_PATH`) with no static Mistral API key inside the container.
   - Run all PR reviews through one stable deployment (`msreview-worker`) — zero per-PR deployment accumulation, sub-2s startup, and workspace-wide concurrency and rate-limit queuing.
2. **Mistral Native GitHub Webhooks & JMESPath Triggers:**
   - Receive GitHub App webhooks directly via Mistral Webhooks (`https://webhooks.mistral.ai/providers/github/sources/{webhook_id}`), letting Mistral handle HMAC signature verification, delivery deduplication, retries, and JMESPath event filtering.
   - Use `mistralai-workflows-plugins-triggers` (`github.Event`) to route `pull_request` and `issue_comment` events straight into `CodeReviewWorkflow`.
   - Store the GitHub App private key as a managed deployment secret so target repositories need zero `.github/workflows/*.yml` files, zero copied secrets, and fork PRs work safely out of the box.
3. **Coding-Agent Ecosystem:**
   - Expose `msreview mcp` (read open findings, dismiss with reason, run local diff checks) so coding agents can inspect and verify fixes in a tight loop before pushing.
