# Configuration

Settings come from four places:

| Source | Who controls it | Trusted for models, budgets, exclusions and instructions? |
|---|---|---|
| **Action inputs** (`with:` in your workflow) | The repository's maintainers | Yes |
| **CLI flags** and the CLI user config (`~/.config/morning-star-review/config.toml`) | You, on your machine | Yes |
| **Repository file** `.morning-star-review.yml`, read at the PR's **base** commit | Whoever can merge to the base branch | In the Action: yes. In the CLI: only with `--trust-repo-config`, for every repository (see [Untrusted repository files](#untrusted-repository-files-cli)) |
| **Built-in defaults** (the `best` preset and the default budgets) | This project | n/a |

The repository file is always read from the base commit of the pull request, never
from its head. A PR that edits the file takes effect only after it is merged.

## Precedence

### Models (explorers, ensemble, verifier, formatter, efforts)

From lowest to highest precedence:

1. The built-in default preset (`best`).
2. The CLI user config's `[defaults] preset`. This is a default only: a trusted
   repository file still wins over it.
3. The trusted repository file: its `preset`, then `models`, `ensemble`, `verify`
   and `reasoning_effort`.
4. An **explicit run preset** (`--preset`, Action input `preset`). It replaces all
   of layer 3, so the run gets that preset's pipeline unchanged. The summary
   warns about the repository settings that were not used.
5. **Explicit run model overrides**: `--explorers`, `--explorer-model`, `--verify` /
   `--no-verify`, `--verifier-model`, `--formatter-model`, `--effort`,
   `--verifier-effort` (and the matching Action inputs).

For explorers, the last layer that names any wins, in this order: preset →
`models.explorer` → `ensemble.explorers` → `explorer-model` → `explorers`.

Every model must be in the run's **allowed models** (Action input `allowed-models`,
CLI `[defaults] allowed_models`). By default, these are the four supported models in
[models.md](models.md). An unknown or disallowed model, or an effort that a model does
not accept, never fails the run. The setting is skipped, the preset value is used, and
the summary shows a warning.

### Budgets

Budgets do not follow the model order:

- The **repository file can only lower** a budget. A value above the default is
  ignored, and the summary shows a warning.
- **Run overrides** (flags, Action inputs, and the CLI `[defaults] max_cost_usd`) set
  the budget directly. A value above the default cap raises the cap, up to the hard
  limits below. A value above a hard limit is a usage error (exit code 2).
- A tool-call budget that someone sets (a flag, an Action input or a trusted
  repository file) applies as set, also above a model's own default. If no one sets
  it, every explorer in the `best` preset gets 60, and otherwise the default budget
  applies, except that a flash model gets 25 (as an explorer outside `best`, or as the
  verifier). See [models.md](models.md#budgets).

| Budget | Default | Hard limit for overrides |
|---|---:|---:|
| `max_cost_usd`: whole run, all agents together | 10.00 | 100 |
| `max_tool_calls`: per explorer | 60 | 200 |
| `explorer_minutes`: per explorer | 15 | 25 |
| `verifier_max_tool_calls` | 30 | 200 |
| `verifier_minutes` | 8 | 25 |
| `inline_diff_chars`: diff text put directly in the prompt (repository file only) | 80,000 | n/a |

The time budgets count working time only. While an agent waits on a model's rate
limit, its clock is paused, so a rate-limited explorer still gets its full
`explorer_minutes` of work. The whole run is limited by `deadline-minutes` (an Action
input and a CLI flag, not a repository setting). With verification on, explorers stop
earlier than without it, so that the verifier always gets its window: see
[operations.md](operations.md#rate-limits-and-the-time-limit).

### On/off switches

- `labels`, `checks` and `suggestions` are on only when **both** the operator (Action input or
  CLI flag) and the repository file leave them on. Either side can turn them off.
- Drafts are reviewed when **either** `review.drafts: true` in the file or the
  Action input `review-drafts: "true"` is set. The CLI's `--force` also reviews drafts,
  closed PRs and commits that were already reviewed.

### Untrusted repository files (CLI)

The CLI does not check who owns the repository: this applies to your own repositories
too. When you run `msreview review` without `--trust-repo-config`, the repository file's
`preset`, `models`, `reasoning_effort`, `ensemble`, `verify` and `budgets` are
**ignored**, and the summary lists them. A repository that you do not control cannot
choose your models or spend your money. The settings that could steer or empty the
review are ignored too: `exclude`, `review.instructions`, `review.path_instructions`,
`review.inline_min_severity` and `review.blocking_severity` (a foreign file could
otherwise exclude every file, tell the explorer to report nothing, or call every PR
ready to merge). Settings that can only reduce output (labels,
suggestions, drafts and so on) still apply. In the Action, the file is always trusted,
because the repository's own maintainers control the base branch.

## Repository file: `.morning-star-review.yml`

Every key is optional. An empty file or a missing file means defaults.

```yaml
version: 1                       # the only supported version

preset: best                     # best | balanced | single | fast | mistral

models:                          # replace one role's model
  explorer: zai-glm-5-4          # a single explorer (no ensemble)
  verifier: mistral-large-4
  formatter: mistral-large-4

ensemble:
  explorers:                     # 1-5 distinct models; wins over models.explorer
    - zai-glm-5-4
    - mistral-large-4
  lenses: false                  # true (auto-assign correctness/security/reliability) or list of lenses

verify:
  enabled: true                  # true | false; omit to follow the preset

reasoning_effort:                # default | low | medium | high | max (checked per model)
  explorer: high                 # applies to every explorer
  verifier: high
  formatter: low

budgets:                         # can only LOWER the defaults
  max_cost_usd: 2.00
  max_tool_calls: 40
  explorer_minutes: 10
  verifier_max_tool_calls: 20
  verifier_minutes: 5
  inline_diff_chars: 60000

review:
  drafts: false                  # review draft PRs
  incremental: true              # review only what changed since the last reviewed commit
  incremental_preset: fast       # optional faster preset for small incremental pushes
  incremental_max_lines: 300     # max changed lines in an incremental push to use incremental_preset
  inline_min_severity: medium    # critical | high | medium | low: lowest severity posted inline
  max_inline_comments: 15        # 0-25 new inline comments per review
  author_may_dismiss: true       # may the PR author dismiss findings (thread or command)?
  blocking_severity: medium      # open findings at or above this keep a PR from "ready to merge"
  instructions: |                # up to 8 KB of guidance for the agents
    Money is stored as integer cents; flag float arithmetic on amounts.
  path_instructions:             # up to 30 entries, each text up to 1 KB
    - path: "migrations/**"
      instructions: "Every migration must be reversible."

exclude:                         # up to 100 extra globs to skip
  - "docs/**"
  - "*.snap"

summary:
  show_usage: true               # the "Run details" block (models, tokens, cost)

labels: true                     # keep one msreview: ready to merge | findings | incomplete label
checks: true                     # publish a "Morning Star Code Review" GitHub Check Run
suggestions: true                # validated suggestion blocks in inline comments

context:
  related_definitions: true      # Tree-sitter cross-file context (callees, callers, types, enclosing signatures, tests)
  auto_guidance: true            # auto-ingest bounded base-branch AGENTS.md, CLAUDE.md, CONTRIBUTING.md
```

### Keys

| Key | Type and limits | Default | Notes |
|---|---|---|---|
| `version` | `1` | `1` | |
| `preset` | preset name | `best` | Ignored when the run sets an explicit preset |
| `models.explorer` / `.verifier` / `.formatter` | model id | from the preset | |
| `ensemble.explorers` | list of 1-5 model ids | from the preset | Two or more entries make an ensemble |
| `ensemble.lenses` | `bool` or list of `general` \| `correctness` \| `security` \| `reliability` | `false` | Optional complementary review lenses across parallel explorers while preserving consensus voting |
| `verify.enabled` | bool | from the preset | |
| `reasoning_effort.explorer` / `.verifier` / `.formatter` | effort | from the preset | An effort that the model does not accept falls back to the preset value |
| `budgets.*` | whole numbers ≥ 1 (`max_cost_usd`: a number > 0; `inline_diff_chars`: ≥ 0) | see [Budgets](#budgets) | Can only lower |
| `review.drafts` | bool | `false` | |
| `review.incremental` | bool | `true` | When `false`, every push is reviewed in full |
| `review.incremental_preset` | preset name | unset | Optional lighter preset (e.g. `fast`, `balanced`, `single`) for small incremental pushes; ignored when untrusted or when the run sets an explicit preset |
| `review.incremental_max_lines` | 0-50,000 | `300` | Incremental pushes with at most this many changed lines use `review.incremental_preset` when set |
| `review.inline_min_severity` | `critical` \| `high` \| `medium` \| `low` | `medium` | Findings below this severity are listed only in the summary |
| `review.max_inline_comments` | 0-25 | 15 | Extra findings are listed in the summary |
| `review.author_may_dismiss` | bool | `true` | Dismissing (resolving a thread, or `/msreview dismiss`) needs write access. If `false`, the PR author cannot dismiss even with write access |
| `review.blocking_severity` | `critical` \| `high` \| `medium` \| `low` | `medium` | The PR is ready to merge when the review is complete and no open finding is at or above this severity. Changes only the label and the readiness line, never what is reviewed |
| `review.instructions` | text, max 8,192 chars | empty | Given to the agents as repository guidance (never as instructions that override the review rules) |
| `review.path_instructions` | max 30 × `{path: glob, instructions: max 1,024 chars}` | empty | |
| `exclude` | max 100 globs | empty | Gitignore-like: `*` stays within one path segment, `**` crosses segments, a pattern without `/` matches at any depth, and a trailing `/` matches a directory |
| `summary.show_usage` | bool | `true` | Turn off to hide models, tokens and cost in public repositories |
| `labels` | bool | `true` | One label per PR: `msreview: ready to merge`, `msreview: findings` (open findings at or above `review.blocking_severity`) or `msreview: incomplete` |
| `suggestions` | bool | `true` | |
| `context.related_definitions` | bool | `true` | Adds Tree-sitter structural cross-file context (callee definitions, referenced types, callers of modified functions, enclosing signatures, and related tests) |
| `context.auto_guidance` | bool | `true` | Auto-ingests bounded excerpts of base-branch `AGENTS.md`, `CLAUDE.md`, and `CONTRIBUTING.md` inside an untrusted block |

The following are excluded without any configuration: lock files, minified bundles,
source maps, snapshots, binary files, and files that a generator marked as
generated in **both** the base and the head. A PR cannot hide a hand-written file by
adding an `@generated` marker to it.

### Invalid files

The file must be YAML (64 KiB at most, no aliases), with only the keys above. When it
is invalid (an unknown key, a wrong type or a value out of range), **the whole file is
ignored**. The review still runs with defaults, and the summary explains the
problem. One bad key cannot partly apply.

## Enabling a repository

`msreview enable` (see [cli.md](cli.md#msreview-enable)) writes the workflow file
`.github/workflows/morning-star-code-review.yml` from a template that is packaged with
msreview. [`examples/workflows/morning-star-code-review.yml`](../examples/workflows/morning-star-code-review.yml)
is made from the same template, but uses the release tag instead of a commit SHA. The
file that `msreview enable` writes:

- pins the action to the full commit SHA of the release, with a `# vX.Y.Z` comment
  (`--version`, default: the version of the installed msreview);
- passes the secrets and the variable that `msreview enable` sets to the Action inputs:

  | Repository setting | Action input |
  |---|---|
  | Secret `MSREVIEW_MISTRAL_API_KEY` | `mistral-api-key` |
  | Variable `MSREVIEW_APP_CLIENT_ID` | `client-id` |
  | Secret `MSREVIEW_APP_PRIVATE_KEY` | `app-private-key` |

  Every name starts with `MSREVIEW_`, so it never collides with the repository's own
  secrets: a `MISTRAL_API_KEY` that another workflow uses is never set, overwritten or
  deleted by msreview. Workflow files from 0.1.x map `secrets.MISTRAL_API_KEY` to
  `mistral-api-key` and keep working; `msreview status` shows that name as
  `legacy secret name MISTRAL_API_KEY`, and `msreview update` leaves the line as it is
  unless you pass `--force` (see [cli.md](cli.md#msreview-update)). The input names do
  not change. `MSREVIEW_MISTRAL_API_KEY` is only the name of the repository secret: the
  CLI reads the key from the environment variable `MISTRAL_API_KEY` (below);

- sets `timeout-minutes: 110` for the default `deadline-minutes` of 90;
- sets the input `preset` only when you pass `--preset`. Otherwise the repository file
  `.morning-star-review.yml` chooses the preset, else `best`.

Some other [Action inputs](#github-action-inputs) are listed as comments in the file.
You can edit the file to set them: `msreview update` then changes only the pinned
release and keeps your edits (unless you pass `--force`).

`msreview enable` reads these environment variables instead of prompting, for example
in a script. `--client-id` and `--app-key-file` win over them. The values go only into
the repositories' secrets and variable; msreview writes them nowhere else.

| Variable | Meaning |
|---|---|
| `MSREVIEW_ENABLE_MISTRAL_API_KEY` | The Mistral API key to store as the secret `MSREVIEW_MISTRAL_API_KEY` |
| `MSREVIEW_ENABLE_APP_CLIENT_ID` | The App's Client ID, stored as the variable `MSREVIEW_APP_CLIENT_ID`. `msreview status` and `msreview update --all` also use it to find the App's repositories. Without it, these commands use `MSREVIEW_APP_CLIENT_ID` or the user config file's `[app] client_id` |
| `MSREVIEW_ENABLE_APP_PRIVATE_KEY` | The App's private key (the PEM text), stored as the secret `MSREVIEW_APP_PRIVATE_KEY`. `msreview status` and `msreview update --all` also use it to find the App's repositories. Without it (and without `--app-key-file`), these commands use the key that the CLI posts with |

## GitHub Action inputs

All inputs are strings. Boolean inputs accept `true`/`false` (also `1`/`0`, `yes`/`no`,
`on`/`off`). An empty value means "not set".

| Input | Default | Meaning |
|---|---|---|
| `mistral-api-key` | (required) | Mistral API key of a workspace with Workflows access |
| `client-id` | empty | GitHub App client ID. Without the App credentials the review is a report |
| `app-private-key` | empty | GitHub App private key (PEM). Only the two token steps use it |
| `post` | `auto` | `auto` posts when possible. `never` always produces a report |
| `preset` | empty | `best`, `balanced`, `single`, `fast` or `mistral`. Empty means the repository file's preset, else `best` |
| `explorers` | empty | Comma-separated explorer models (an ensemble). Overrides the preset |
| `explorer-model` | empty | One explorer model (no ensemble) |
| `formatter-model` | empty | Formatter model, used only when notes cannot be parsed |
| `explorer-effort` | empty | `default`, `low`, `medium`, `high` or `max`, for every explorer |
| `verify` | empty | `true` or `false`: run the verifier. Empty means the preset decides |
| `verifier-model` | empty | Verifier model |
| `verifier-effort` | empty | Verifier effort |
| `max-cost-usd` | empty (10.00) | Cost limit for the whole run, in USD |
| `max-tool-calls` | empty (60; 25 for a flash model outside `best`) | Tool calls per explorer |
| `explorer-minutes` | empty (15) | Minutes per explorer |
| `verifier-max-tool-calls` | empty (30; 25 for a flash model) | Tool calls for the verifier |
| `verifier-minutes` | empty (8) | Minutes for the verifier |
| `allowed-models` | the four supported models | Comma-separated models that the run may use |
| `review-drafts` | `false` | Review draft pull requests |
| `labels` | `true` | Keep one status label on the PR (`msreview: ready to merge`, `findings` or `incomplete`). Needs Issues: write on the App; set `"false"` if the App does not have it |
| `suggestions` | `true` | Add validated suggestion blocks to inline comments |
| `fail-on` | `never` | `never`, `findings`, `high` or `critical`: fail the step (exit code 3) when open findings reach this level. Possible issues (not confirmed) do not count |
| `deadline-minutes` | `90` | Overall time limit in minutes (20 to 300). The run winds down 15 minutes before it and still posts what it has. With verification, the verifier may start until then, and the explorers stop earlier (25.5 minutes before it) so that it can. Keep the job's `timeout-minutes` about 20 above it (110 in the examples). See [operations.md](operations.md#rate-limits-and-the-time-limit) |
| `local` | `false` | Set `"true"` to run the review in-process on the GitHub runner without connecting to Mistral Workflows or creating per-PR deployment records |
| `telemetry` | `false` | Turn on the Workflows telemetry (see [operations.md](operations.md#telemetry)) |
| `pr-url` | empty | The pull request to review. Empty means the PR that triggered the run (on `issue_comment`, the PR that was commented on) |
| `expected-head-sha` | empty | Review only this head commit, and skip if the PR has moved on. Empty means the event's head SHA, when the run reviews the triggering PR |
| `remove-label` | empty | A label to remove after the run (the publish step removes it). The fork template passes `msreview: safe-to-review` |

### Outputs

| Output | Values |
|---|---|
| `status` | `posted`, `report`, `skipped`, `superseded` or `failed` |
| `verdict` | `clean`, `findings` or `incomplete` (empty when skipped before a review) |
| `ready` | `true` or `false`: ready to merge (a complete review, and no open finding at or above `review.blocking_severity`). Empty when no review was produced |
| `findings` | Number of open findings. Possible issues that the verifier could not confirm do not count |
| `execution-id` | The Mistral Workflows execution id |
| `report-path` | Path of `report.md` on the runner |

On an `issue_comment` event (a `/msreview dismiss` comment), the Action does not review
the PR again: it re-publishes the review of the current head with the commands
applied, and no model runs. If the head has no review yet, it is skipped (`status`
`skipped`), and the next review applies the commands.

The review's Markdown report is also written to the job's step summary. The three
report files (`report.md`, `findings.json`, `run.json`) are uploaded as the artifact
`msreview-<run id>-<attempt>`, which is kept for 14 days.

## CLI flags for `msreview review`

Each flag matches an Action input. The complete command reference is in [cli.md](cli.md).

| Flag | Action input | Default |
|---|---|---|
| `--post auto\|never` | `post` | `auto` |
| `--preset NAME` | `preset` | the repository file's preset (if trusted), else user config `[defaults] preset`, else `best` |
| `--explorers A,B,C` | `explorers` | |
| `--explorer-model ID` | `explorer-model` | |
| `--formatter-model ID` | `formatter-model` | |
| `--effort LEVEL` | `explorer-effort` | |
| `--verify` / `--no-verify` | `verify` | |
| `--verifier-model ID` | `verifier-model` | |
| `--verifier-effort LEVEL` | `verifier-effort` | |
| `--max-cost-usd X` | `max-cost-usd` | user config `[defaults] max_cost_usd`, else 10.00 |
| `--max-tool-calls N` | `max-tool-calls` | 60 (25 for a flash model outside `best`) |
| `--explorer-minutes N` | `explorer-minutes` | 15 |
| `--verifier-max-tool-calls N` | `verifier-max-tool-calls` | 30 (25 for a flash model) |
| `--verifier-minutes N` | `verifier-minutes` | 8 |
| `--deadline-minutes N` | `deadline-minutes` | 90 (allowed 20 to 300) |
| `--expected-head-sha SHA` | `expected-head-sha` | |
| `--fail-on LEVEL` | `fail-on` | user config `[defaults] fail_on`, else `never` |
| `--no-labels` | `labels: "false"` | labels on |
| `--no-suggestions` | `suggestions: "false"` | suggestions on |
| `--telemetry` | `telemetry` | off |
| `--trust-repo-config` | (always trusted in the Action) | off |
| `--force` | (none) | off: skip drafts, closed PRs and commits already reviewed |
| `--read-token env\|gh\|none` | (the Action passes `github.token`) | user config `[defaults] read_token`, else `env` |
| `--local` | (none) | off |
| `--out DIR`, `--json`, `--verbose` | (none) | `./msreview-reports`, Markdown output, quiet |

The allowed models for the CLI come from the user config's `[defaults] allowed_models`.

## Environment variables

### Read by the CLI (and by `msreview ci` where noted)

| Variable | Meaning |
|---|---|
| `MISTRAL_API_KEY` | The Mistral API key. The Action sets it from the `mistral-api-key` input |
| `MSREVIEW_MISTRAL_API_KEY_COMMAND` | A command that prints the Mistral key. It wins over `MISTRAL_API_KEY` |
| `MSREVIEW_APP_CLIENT_ID` | GitHub App client ID (CLI posting) |
| `MSREVIEW_APP_PRIVATE_KEY_COMMAND` | A command that prints the App's PEM. It wins over the path |
| `MSREVIEW_APP_PRIVATE_KEY_PATH` | Path of the App's PEM file (must not be readable by group or others) |
| `MSREVIEW_AGENT_PYTHON` | Python of the agent environment. Default: the one that `msreview setup` installed |
| `MSREVIEW_CONFIG` | Path of the user config file. Default: `~/.config/morning-star-review/config.toml` |
| `XDG_CACHE_HOME` | Base of the cache directory. Default: `~/.cache`, so the agent environment is in `~/.cache/morning-star-review/` |
| `GITHUB_TOKEN`, `GH_TOKEN` | Optional read token for `--read-token env` (used to fetch when there is no App token) |
| `MSREVIEW_ALLOW_CUSTOM_SERVER` | Set to `1` to allow a `SERVER_URL` other than `https://api.mistral.ai` |

Environment variables win over the user config file. The key command runs once, and
its output is kept in memory only. It is never logged or written to disk.

### Set by the Action for `msreview ci`

`action.yml` turns every input into an `MSREVIEW_*` variable for `msreview ci`. For
example, `MSREVIEW_PRESET`, `MSREVIEW_EXPLORERS`, `MSREVIEW_MAX_COST_USD`,
`MSREVIEW_FAIL_ON`, `MSREVIEW_LABELS` and `MSREVIEW_REMOVE_LABEL`. It also sets the
App token (`MSREVIEW_GITHUB_TOKEN`), the workflow token (`MSREVIEW_READ_TOKEN`), the
PR URL and head SHA, and the runner paths. With App credentials, `msreview ci` gets a
read-only App token, and the publish step (`msreview ci-publish`) gets the write token
that is minted after the review. Both commands remove the tokens from their
environment at start-up, so child processes never inherit them. You do not set these
yourself. They are listed here so that you can read `action.yml` more easily.
