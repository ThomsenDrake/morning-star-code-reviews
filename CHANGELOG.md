# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [1.0.0] - 2026-12-07

First stable, 100% Apache-2.0 release: pure `mistralai` SDK agent runtime, Mistral
Cloud Managed Workflows deployment with Zero-YAML GitHub Webhooks, coding-agent MCP
server, Tree-sitter structural context, interactive thread Q&A, local pre-PR reviews,
and GitHub Enterprise Server support.

### Upgrade note

- This is a major release (`1.0.0`), so the first review of each PR after upgrading
  reviews the PR in full.
- For GitHub Actions repositories, install `v1.0.0` and run
  `msreview update --all --force` to pick up the `workflow_dispatch` and
  `/msreview review|full` comment triggers.
- The proprietary `mistralai-agents` / `mistralai-vibe-harness` dependency has been
  removed; the worker and agent now share a pure Apache-2.0 `mistralai` SDK runtime.

### Added

- **Persistent Mistral Cloud Managed Worker (`Dockerfile.worker`, `mistral.json`,
  `msreview worker`):**
  - Multi-stage non-root container (`uid 1001`) serving `CodeReviewWorkflow` and
    `GitHubWebhookWorkflow` across concurrent PRs with per-execution isolated scratch
    directories, HMAC seal keys, ownership-marked cleanup, and lazily minted
    repository-scoped GitHub App installation tokens.
  - Rotating Mistral service-account token support (`MISTRAL_SA_TOKEN_PATH`) across
    both worker and agent subprocesses with no static `MISTRAL_API_KEY` required.
- **Zero-YAML GitHub Webhooks (`morning_star_review.webhooks`):**
  - Constant-time `X-Hub-Signature-256` signature verification, HTTP payload handling,
    and deterministic `GitHubWebhookWorkflow` (`msreview-github-webhook`) routing
    `pull_request`, `issue_comment` (`/msreview review|full|dismiss`), and
    `pull_request_review_comment` (`/msreview ask|dismiss`, `@bot`) events into
    `CodeReviewWorkflow` with fork approval gating.
- **Coding-Agent MCP Server (`msreview mcp`):**
  - Zero-extra-dependency stdio JSON-RPC 2.0 MCP server exposing `review_local_diff`,
    `get_pr_findings` (author-verified against `bot_login` / `MSREVIEW_BOT_LOGIN`),
    and `dismiss_finding`.
- **Tree-sitter Structural Context, Repo Guidance & Persistent Dismissal Memory:**
  - Read-only Tree-sitter prepass (Python, TypeScript/JS, Go, Rust, Java, C/C++)
    surfacing callers of modified symbols, enclosing definitions, and related tests.
  - Automatic bounded ingestion of base-branch `AGENTS.md`, `CLAUDE.md`, and
    `CONTRIBUTING.md` plus `/msreview dismiss <id> <reason> --remember <rule>`.
- **Specialized Ensemble Lenses & Interactive Thread Q&A:**
  - Optional complementary explorer lenses (`correctness`, `security`, `reliability`)
    and in-thread `/msreview ask` / `@bot` verification replies with auto-dismissal
    when a finding is refuted.
- **Local Pre-PR Reviews (`msreview diff`) & Local In-Process CI (`local: "true"`):**
  - Run the full review pipeline on uncommitted working-tree changes, staged changes,
    or `<base>..HEAD` with Markdown or coding-agent JSON output.
- **On-Demand Triggers, GitHub Check Runs & GHES Support:**
  - `/msreview review`, `/msreview full`, `workflow_dispatch`, optional GitHub Check
    Runs (`checks: true`), `incremental_preset`, and GitHub Enterprise Server routing
    via `GITHUB_API_URL` / `GITHUB_SERVER_URL`.
- **30-Case Multi-Language Open PR Benchmark (`eval/benchmark/suite.yaml`):**
  - Reproducible precision, recall, verifier refutation, cost, and latency scorecards.

### Changed

- Upgraded to `mistralai==3.11.0` and `mistralai-workflows==4.0.1`.
- Replaced `mistralai-agents` with an in-repo Apache-2.0 async agent runtime using
  Mistral prompt-prefix caching (`prompt_cache_key`) and cached-token cost tracking.
- Added `zai-glm-5-4` as the default primary explorer/verifier model in presets.
- Improved reconciliation to detect surrounding-code fixes, re-anchor carried lines,
  and keep merge-sync pushes incremental.

## [0.3.0] - 2026-11-24

The summary comment becomes the PR's list of what is still open, findings can be
dismissed with a comment, and one label says whether the PR is ready to merge.

### Upgrade note

- Run `msreview update OWNER/REPO ... --force` (or `msreview update --all --force`) to
  get the new workflow file: it adds the `issue_comment` trigger that
  `/msreview dismiss` comments use, and keeps the preset (not other edits). Without
  `--force`, `msreview update` only re-pins the release; commands then take effect at
  the next review, and `msreview status` shows a hint.
- The label `msreview: clean` is replaced by `msreview: ready to merge`, and its meaning
  changes: a PR is ready when the review is complete and no open finding is at or
  above `review.blocking_severity` (default `medium`). Open low findings no longer keep
  a PR from being ready. The old label is removed at the next review. Branch protection
  or automation that looked for `msreview: clean` needs the new name. The `verdict`
  output and `fail-on` are unchanged.
- This is a new minor version, so the first review of each PR after the upgrade
  reviews the PR in full.

### Added

- **The summary lists every open finding**, inline or not, in one table with its id,
  severity, location and status (`new`, or `still open` with a link to its thread, or
  why it has no thread), and a collapsed block with each open finding's explanation
  and suggested fix. A coding agent can read everything that is still outstanding in
  one comment.
- **A record of fixed and dismissed findings** (collapsed): "fixed in `<commit>`", or
  "dismissed by `<login>`: `<reason>`". The state marker keeps it across runs.
- **`/msreview dismiss <id> [<id> ...] [reason]`** in a PR comment dismisses findings,
  also ones without an inline thread. Only people with write access can dismiss (the
  PR author too, unless `review.author_may_dismiss: false`); the summary says when a
  command was ignored and why. The comment starts a short run that re-publishes the
  review of the current head without calling a model, replies "Dismissed by …" on the
  finding's thread and hides it as resolved. When the head has no review yet, the run
  is skipped and the next review applies the command.
- **Dismissals stick.** The explorers are shown the dismissed findings and told not to
  report them again, and a new finding that repeats a dismissed one in other words (the
  same file, and the same code or a title that shares most of its words, within 40
  lines) is recorded as a repeat of it instead of being shown as open.
- **Ready to merge:** a line under the verdict, the label `msreview: ready to merge`,
  the Action output `ready`, and the repository setting `review.blocking_severity`.
- Finding ids in inline comments, the summary and the report.
- A carried-over review (a refresh, or a push that changes no reviewable file) shows
  the reasons and the coverage of the review it carries over, not a generic reason,
  and keeps each finding's line range.
- `msreview status` and `msreview update` say when a workflow does not run on comments;
  `msreview status --json` has `workflow.commands`.

### Changed

- A finding whose code changed is recorded as **fixed**, also when someone resolved
  its thread (before, resolving the thread counted as a dismissal).
- The example workflow (and the file that `msreview enable` writes) runs on
  `issue_comment` too (comments by bots never start a review job). Its concurrency
  group is set on the job, so runs that other comments start (and skip) never join it;
  a push still cancels the review in progress, while a command waits for it.
- `msreview status` shows the last review run, not the last run of any kind.
- The "Other findings" and "Resolved since the last review" sections of the summary
  are replaced by the open findings table and the record.

## [0.2.0] - 2026-11-21

Enable the reviewer in many repositories with one command. Your keys are stored only
as GitHub Actions secrets of those repositories.

### Upgrade note

- Workflows that pin an earlier release keep working. To move them to this release,
  install it and run `msreview update --all` (or `msreview update OWNER/REPO ...`).
- The repository secret for the Mistral key is now `MSREVIEW_MISTRAL_API_KEY`.
  Workflows from 0.1.x that map `secrets.MISTRAL_API_KEY` keep working, and
  `msreview update` leaves that line as it is. To move a repository to the new name,
  run `msreview enable OWNER/REPO --secrets-only`, then
  `msreview update OWNER/REPO --force`; then delete the old `MISTRAL_API_KEY` yourself
  if no other workflow uses it.
- This is a new minor version, so the first review of each PR after the upgrade
  reviews the PR in full, not only the files changed since the last review.
- The example workflows' concurrency group is now `${{ github.workflow }}-<PR number>`,
  so a review can no longer be cancelled by another workflow that happened to use the
  same group name on the same pull request.

### Added

- **`msreview enable OWNER/REPO [OWNER/REPO ...]`** sets up the GitHub Action in one
  or more repositories, through your GitHub CLI (`gh`) login:
  - it asks for the Mistral API key (hidden) and the App's Client ID once, reads the
    App's private key once from `--app-key-file`, and checks the keys before it
    changes any repository (`--no-verify` checks only their formats). The
    `MSREVIEW_ENABLE_*` environment variables can supply the values instead;
  - for each repository, it checks that the App is installed (if not, it prints a
    link to add the repository and skips it), sets the secrets
    `MSREVIEW_MISTRAL_API_KEY` and `MSREVIEW_APP_PRIVATE_KEY` and the variable
    `MSREVIEW_APP_CLIENT_ID`, and then commits
    `.github/workflows/morning-star-code-review.yml` to the default branch (or opens a
    pull request with `--pr`; that pull request is itself reviewed by the workflow it
    adds);
  - it never sets, overwrites or deletes a secret named `MISTRAL_API_KEY`; if a
    repository has one (for example for another workflow), it prints a note that it
    was left untouched;
  - secret values go to `gh` on stdin, never on the command line, and nothing is
    stored on your computer;
  - it is safe to run again: the same file is not committed twice, and a different
    file is not replaced without `--force`;
  - `--secrets-only` rotates keys; `--no-secrets` writes only the workflow file;
    `--preset` sets the workflow's preset; `--version` chooses the release to pin;
  - a failing repository does not stop the others, and the exit code reports it.
- **`msreview status [OWNER/REPO ...]`** shows, for each repository that the App can
  see, the workflow file with its pinned release and preset, whether the secrets and
  the variable exist (names only), and the last run's conclusion. It changes nothing.
  `--json` prints JSON. Without repository names, it needs the App's private key to
  list them (`--app-key-file`). A 0.1.x workflow's key is shown as
  `legacy secret name MISTRAL_API_KEY`, with a hint on how to move it.
- **`msreview update [OWNER/REPO ... | --all]`** pins enabled repositories to a new
  release. It keeps their preset and any edits to the workflow file (`--force` writes
  the file again from the template).
- **`msreview disable OWNER/REPO [OWNER/REPO ...]`** removes the workflow file, and
  msreview's secrets and variable (only the `MSREVIEW_` names) unless you pass
  `--keep-secrets`. With `--pr`, a second run while the pull request is open prints
  `workflow removal: already proposed in <url>`.

### Changed

- **The secret for the Mistral key is renamed to `MSREVIEW_MISTRAL_API_KEY`**, so
  msreview never collides with a repository's own `MISTRAL_API_KEY` (which another
  workflow may use). The template, both example workflows and the setup commands use
  the new name; the Action's input is still `mistral-api-key`. Existing 0.1.x
  workflows that map `secrets.MISTRAL_API_KEY` keep working.
- The example workflow `examples/workflows/morning-star-code-review.yml` is now made
  from the same template as the file that `msreview enable` writes. The example uses
  the release tag (`@v0.2.0`); `msreview enable` pins the release's full commit SHA,
  with a `# v0.2.0` comment.
- The README quickstart now uses `msreview enable`. The manual setup is still
  documented as an alternative. The documentation no longer suggests keeping keys on
  your computer: local reviews take the Mistral key from `MISTRAL_API_KEY`, and the
  CLI needs the App's private key only if you want it to post.

## [0.1.1] - 2026-11-18

Rate limits now make a review slower. They no longer make it fail.

### Upgrade note

- **Raise `timeout-minutes` in your workflow.** The default `deadline-minutes` is now
  90 for the Action and the CLI (it was 40 and 45). Workflows copied from the 0.1.0
  examples set `timeout-minutes: 45`, so GitHub would cancel the job before a slow
  review can post. Set `timeout-minutes: 110`, or keep a shorter job and lower both,
  for example `deadline-minutes: "30"` with `timeout-minutes: 50`. Keep
  `timeout-minutes` about 20 above `deadline-minutes`.
- `deadline-minutes` (and the CLI's `--deadline-minutes`) now accepts 20 to 300 (it was
  1 to 55). A value below 20 is rejected.

### Changed

- **Rate limits and temporary model errors wait instead of failing.** HTTP 429, 5xx
  and "capacity" errors no longer fail the run, drop an explorer or the verifier, or
  use up a model-call slot:
  - a refused model turn is retried with no count limit. The waits grow 15 s, 30 s,
    60 s, 120 s, then 180 s (plus up to 25 % jitter). A `Retry-After` from the API is
    honoured up to 5 minutes. A successful reply starts the curve again at 15 s;
  - the time spent waiting does not count against the agent's own time budget
    (explorer, verifier or formatter minutes);
  - agents of one run that use the same model share a cooldown, so they do not all
    retry a limited model at the same moment;
  - lost streams and request timeouts are still retried, but at most 6 times in a row;
  - when a full wait would end after the agent's last allowed model call (see the
    wind-down below), the agent makes one last, shorter wait before the time limit:
    it ends 35 s before that call's limit, so the last try still gets its time. If
    that try is refused too, the agent stops, and the review says that the run's time
    limit stopped it. A wait that is not made does not make other agents of the same
    model wait;
  - the model SDK's own wait on a `Retry-After` header is capped at 60 s for each try.
    Longer waits happen in the agent's retry loop, where they are logged and counted.
- **One overall time limit with a wind-down.** `deadline-minutes` is the hard limit of
  the whole run. 15 minutes before it (less for deadlines under an hour), the run winds
  down: explorers stop opening files and write their notes, and the review is
  published with what it has. It is never `clean` then: the verdict is `incomplete`
  (or `findings`), with the reason "the review was finished early to stay within its
  90-minute time limit". If the hard limit is reached anyway, the PR still gets the failure
  banner and the `msreview: incomplete` label.
- **The verifier keeps a reserved window.** With verification on (for example in the
  default preset `best`), the verifier may start until 15 minutes before the deadline
  (less for deadlines under an hour), and the explorers stop early enough for that:
  they stop opening files 25.5 minutes before the deadline and make their last model
  call 20.5 minutes before it (for the default deadline of 90: minutes 64.5 and 69.5).
  So an explorer that is rate-limited the whole time can no longer crowd out the
  verifier; it keeps the notes it wrote, its findings are verified with the others,
  and the review says that the time limit stopped it. Without verification the
  timeline is unchanged.
- **Internal timeouts no longer cut a slow run short.** The per-step and workflow
  timeouts now sit above the largest allowed deadline; heartbeats still detect a stuck
  step. Mistral Workflows API errors (429, 5xx, network) while starting, waiting for
  the worker and polling are retried with backoff until the deadline.
- **GitHub API rate limits wait longer.** One request now waits up to 15 minutes in
  total for a rate limit (it was 3 waits of at most 60 s), but never past the run's
  deadline.
- **Action: the token that posts is minted after the review.** The review step now
  uses a read-only App token. A new publish step mints the write token after the
  review and posts the result, so a long review can no longer outlive the token's
  60-minute lifetime. The App's private key is used only in the two token steps.
  `remove-label` is now handled by the publish step.
- **CLI: the App token is minted again before posting** when it is older than
  45 minutes. The private key still stays in the short-lived mint process.
- The example workflows set `timeout-minutes: 110` and pin `@v0.1.1`.

### Added

- **Rate-limit waits are visible.** While a model is rate-limited, the log shows
  `msreview: <model> rate-limited (explore); waiting 60s (total waited 1m 45s)`.
  The run details of the summary get a `Rate-limit wait` column (for example
  `7m 10s (5x)`) and the total wait, when any model had to wait. The start of a run
  prints the deadline and the wind-down time.
- `msreview ci-publish`: the Action's publish step.

### Fixed

- Failure reasons no longer repeat the error type (they read
  `MsreviewBadRequest: MsreviewBadRequest: ...`).

## [0.1.0] - 2026-11-17

First public release.

### Added

- **GitHub Action** (`action.yml`, composite). It reviews a pull request as a Mistral
  Workflow and posts as your own GitHub App. Inputs cover presets, models, efforts,
  verification, budgets, labels, suggestions, `fail-on` and deadlines. The Action
  has outputs, writes a step summary, and uploads an artifact with `report.md`,
  `findings.json` and `run.json`.
- **Example workflows:**
  - `examples/workflows/morning-star-code-review.yml` for same-repository PRs;
  - `examples/workflows/morning-star-code-review-forks.yml`, a hardened
    `pull_request_target` template for fork PRs. It reviews trusted authors
    automatically. Other authors need a maintainer's `msreview: safe-to-review` label,
    which covers one head commit only. The label counts only when the person who added
    it has write, maintain or admin access (the triage role can add labels too).
- **CLI `msreview`:**
  - `review` (post or report);
  - `doctor` (with `--models` and `--deployments`);
  - `setup` (a hash-pinned agent environment);
  - `app-check`;
  - `ci` (the Action's entry point).

  You install it with `uv tool install git+https://github.com/ThomsenDrake/morning-star-code-reviews`.
- **Key commands:** the Mistral key and the App's private key can come from any command
  that prints them, for example a secrets-manager CLI (`[mistral] api_key_command`,
  `[app] private_key_command`, or the `MSREVIEW_*_COMMAND` variables). The output is
  kept in memory only.
- **Presets:** `best` (the default: three explorers from different model families,
  then a deterministic merge with votes, then a verifier), `balanced`, `single`, `fast`
  and `mistral`. Supported models: `zai-glm-5-3`, `mistral-large-4`,
  `zai-glm-5-3-flash`, `deepseek-v4-1-flash-1017`.
- **Verifier:** each merged candidate is confirmed, refuted or marked uncertain.
  Uncertain findings go to "Possible issues (not confirmed)"; on their own they do not
  make the verdict `findings`, and `fail-on` and the `findings` output do not count
  them. Refuted findings are dropped and kept in the report JSON.
- **Budgets:** per-run cost cap, and tool-call and time budgets for each agent. A
  tool-call budget that you set applies as set, also above a model's own default (25
  for the flash models), up to the hard limit of 200. A turn that fails with a
  temporary model error (for example HTTP 429) is retried while the agent's deadline
  and cost share allow.
- **Deterministic anchoring:** code anchors findings to diff lines, and evidence must
  match the head file. Inline comments are posted in one `COMMENT` review, with a
  one-by-one fallback when GitHub rejects a position.
- **Validated suggestion blocks:** a suggestion is posted only when the range is
  exact and small, the change is real, the indentation is the same, and the file still
  parses. Empty or no-op suggestions are never posted.
- **Verdict labels:** `msreview: clean`, `msreview: findings` and
  `msreview: incomplete`. There is one label for each PR, it is created when missing,
  and it is best effort.
- **Incremental reviews:** later pushes review only the files changed since the last
  complete review. Findings whose code changed are answered and hidden as resolved. A
  thread that a person with write access resolves dismisses its finding.
- **Report mode:** when the App is missing or not installed, or `post: never` is set,
  the full review is still produced, together with the reason it was not posted.
- **Cross-file context:** the definitions of functions called on added lines are added
  to the prompt.
- **Repository configuration** `.morning-star-review.yml`, read from the base commit.
  It can only lower budgets. The Action always uses it. Unless you pass
  `--trust-repo-config`, the CLI ignores the file's model and budget settings and the
  settings that steer the review (`exclude`, `review.instructions`,
  `review.path_instructions`, `review.inline_min_severity`) for every repository.
- **Security measures:**
  - read-only, confined agent tools;
  - hardened git;
  - allowlisted child environments;
  - HMAC-sealed payloads and pinned activities;
  - output sanitising (markers, mentions, links, HTML);
  - redaction of logs and errors;
  - telemetry off by default.
- **Evaluation harness** in `eval/`: a planted-bug fixture project, answer keys,
  scripts to open the test PRs and to score runs, and the results
  summary in `docs/models.md`.
- **Documentation** in `docs/`.

### Known limitations

- Mistral Workflows is a Public Preview product. This release pins
  `mistralai-workflows==3.19.0`, `mistralai==3.7.0` and `mistralai-agents==1.1.3`.
- The agent environment installs `mistralai-vibe-harness`, which is proprietary, as a
  dependency of `mistralai-agents`. See `NOTICE`.
- Review threads are not resolved automatically, because that needs Contents: write,
  which we do not request. The bot replies and hides its comment instead.
- Each reviewed PR leaves about one inactive deployment record in the Mistral
  workspace. The API cannot delete these records.
- Only github.com is supported (no GitHub Enterprise Server).

[1.0.0]: https://github.com/ThomsenDrake/morning-star-code-reviews/compare/v0.3.0...v1.0.0
[0.3.0]: https://github.com/ThomsenDrake/morning-star-code-reviews/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/ThomsenDrake/morning-star-code-reviews/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/ThomsenDrake/morning-star-code-reviews/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/ThomsenDrake/morning-star-code-reviews/releases/tag/v0.1.0
