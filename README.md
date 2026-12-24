# Terros reusable GitHub Actions

- [opencode](opencode/action.yml) — Run OpenCode in GitHub Actions
- [open-code-review](open-code-review/action.yml) — AI-powered PR code review using OpenCodeReview
- [pi-code-review](pi-code-review/action.yml) — PR review with Pi, including inline findings and approval through `gh`
- [drive-sync](drive-sync/action.yml) — Publish Markdown files tagged `drive: <folder>` as Google Docs in a shared drive

Pin every action by full commit SHA, never `@main`, so a caller runs only the code it reviewed.
CI (`.github/workflows/ci.yml`) runs each action's tests; its `CI complete` job is the required check.

## Pi code review

The caller checks out the PR head. The action installs Pi in a Docker image,
collects PR evidence with `gh`, and runs Pi against a read-only snapshot of the
head commit. The snapshot holds the committed blobs as Git stores them, so local
smudge filters (such as a decryption filter in an unlocked clone) never apply.
Pi returns a structured review; the host validates it, posts each inline
finding separately with `gh api`, then submits the final summary and verdict.
Failed inline posts are recorded and included in the summary without an
automatic retry. The host checks the PR head before and after the review.
CI results are optional review context. If CI status cannot be read, the action
records that context is unavailable and continues posting findings and the final
review. Checks do not have to pass before approving. Repository-required checks
continue to gate merging.

The action requires a successful Pi process and a completed final assistant turn
with nonblank text and stop reason `stop` before validating and posting the
review. Empty, incomplete, or failed output aborts publication. The answer must
hold exactly one JSON object with `event`, `body`, and `comments`; text around it
is ignored. Otherwise the action runs Pi once more, before anything is posted,
and fails if the second answer has no such object either. The object then has to
pass the review checks. Failure diagnostics
include process status, stderr byte count, and available completion or proxy
metadata; raw Pi stderr and upstream response bodies are withheld from job logs.

```yaml
name: Pi code review
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]

permissions:
  contents: read
  pull-requests: write
  checks: read # optional CI context
  statuses: read # optional CI context

jobs:
  review:
    if: github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v5
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          fetch-depth: 0
          persist-credentials: false

      - uses: terros-inc/actions/pi-code-review@<full commit SHA>
        env:
          OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
          LINEAR_API_KEY: ${{ secrets.LINEAR_API_KEY }} # optional
        with:
          model: openrouter/anthropic/claude-sonnet-4.6
```

Use a Linux runner with Docker, Bash, Git, Python 3, `gh`, and `jq`; GitHub-hosted
Ubuntu runners include them. Pi defaults to version `1.1.0` and Node.js `24`. Set
`pi_version`, `node_version`, `thinking`, or `prompt` to customize the version,
reasoning level, or additional review guidance. `model` currently accepts
OpenRouter models in `openrouter/model` format. Store `OPENROUTER_API_KEY` as a
GitHub repository or organization secret and pass it through the step
environment, as shown above. The model proxy holds that key on the host and
forwards only OpenRouter chat-completion requests. Pi receives a temporary
proxy token and never receives the provider or GitHub token. Its container has
no runner checkout, `.git` directory, or Docker socket.

To replace the code review focus for documentation or other repository types,
set `review_guidance` in the caller's `with:` block. Omitted or whitespace-only
guidance keeps the built-in code focus. The existing `prompt` input still appends
additional guidance with either focus. The credential boundaries, JSON output,
severity labels, high-confidence findings rule, and approval constraints apply
to both modes. Custom guidance uses “blocking issues” for the request-changes
verdict, so repository policy violations can block a documentation PR.

```yaml
with:
  model: openrouter/anthropic/claude-sonnet-4.6
  review_guidance: |
    Review these documentation changes for accuracy, durable knowledge,
    and compliance with our contribution policy. Report concrete policy
    violations. Avoid mechanical checks already covered by CI.
  prompt: "Explain any evidence that could not be verified."
```

Treat `review_guidance` and `prompt` as trusted workflow configuration. For
privileged events such as `pull_request_target`, keep them in the default-branch
workflow. Do not populate them from PR descriptions, comments, or files checked
out from the PR head. Repository files remain review evidence.

The action loads repository review rules from `REVIEW.md` at the head of the
repository's **default branch** and adds them to Pi's instructions as trusted
project review standards, alongside the built-in focus or `review_guidance` and
the `prompt` input. It resolves the default branch commit and reads the file
through the GitHub API with `github_token`, and checks the content against its
Git object ID. It never reads the rules from the PR head, the runner checkout,
or the PR's base commit (`baseRefOid`). On a stacked PR the base is another
unreviewed branch, so only default-branch content counts as maintainer-written:
a PR cannot change the rules it is reviewed against, and an edit to `REVIEW.md`
applies to reviews once it merges into the default branch. If the default
branch commit cannot be resolved or read, the review fails without posting
rather than falling back to another commit. Set `review_rules_path` to read
another repository-relative file. A blank value disables the rules and the
lookup. Absolute paths, `..` segments, and control characters are rejected. A
missing file is skipped. A file over 100 KiB, a file that is not UTF-8 text, or
a path that is not a regular file is skipped with a warning. Template-like text
such as `{{...}}` in the file stays literal.

```yaml
with:
  model: openrouter/anthropic/claude-sonnet-4.6
  review_rules_path: docs/REVIEW.md # default: REVIEW.md
```

For optional Linear context, create a personal Linear API key with only the
`Read` permission and limit it to the teams needed for reviews. Store it as a
GitHub repository or organization secret named `LINEAR_API_KEY`, then pass it
through the step environment as shown above. Workspace admins may disable API
key creation; a key can also access private teams available to its owner, so
select only the needed teams. If the secret is unset, the review continues
without Linear. With it set, Pi can submit GraphQL documents and variables to
a host-side proxy whose only upstream destination is Linear's GraphQL API. This
includes Linear's native `semanticSearch` query for natural-language discovery
across issues, projects, initiatives, and documents. Linear enforces read-only
access through the key's permission; the proxy bounds request and response
sizes and the timeout. The Linear key never enters the container or its mounts.

`github_token` defaults to the workflow token. The repository must allow GitHub
Actions to create and approve pull requests, and the token needs
`pull-requests: write`, plus `contents: read` to load review rules from the
default branch. Supply a GitHub App token or PAT through `github_token`
when repository policy requires a different reviewer identity. Fork PR workflows
typically lack secrets and write permissions, so the example skips them. For
events without a pull request payload, pass `pr_number` and `head_sha` explicitly.

Posting reviews does not require checks or statuses permissions. To include CI
context, grant both `checks: read` and `statuses: read` to the token used by the
action: set workflow permissions for `GITHUB_TOKEN`, or have an admin enable
Checks and Commit statuses read permissions for a GitHub App token. Required PR
metadata must still be readable; failures to load it abort the action.

References: [Pi CLI](https://github.com/earendil-works/pi/blob/v1.1.0/packages/coding-agent/docs/cli.md),
[GitHub inline comment API](https://docs.github.com/en/rest/pulls/comments#create-a-review-comment-for-a-pull-request),
[GitHub review API](https://docs.github.com/en/rest/pulls/reviews#create-a-review-for-a-pull-request),
and [workflow review permissions](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository#preventing-github-actions-from-creating-or-approving-pull-requests).
Linear setup: [API key permissions](https://linear.app/docs/api-and-webhooks),
[GraphQL authentication](https://linear.app/developers/graphql), and
[private-team access](https://linear.app/docs/private-teams). See Linear's
[semantic search schema](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql)
for query fields and result types.

### Offline evals

[`eval_review.py`](pi-code-review/eval_review.py) replays the review on past
PRs, scores it, and never posts to GitHub. Use it to test a `REVIEW.md` change,
a prompt change, or a different model or thinking level before changing a
workflow. It follows the recall-and-noise method of Claude Code's code-review
eval. It needs Docker, Git, Python 3, `jq`, and `OPENROUTER_API_KEY`, and only
the Python standard library.

The dataset is a JSON file with PRs that shipped a known bug, plus healthy PRs
of similar size and area that have no known bug:

```json
{"cases": [
  {"id": "pr-101", "pr_number": 101, "base_sha": "<full SHA>", "head_sha": "<full SHA>",
   "title": "PR title", "body": "PR description", "split": "train",
   "expected_findings": [{"id": "pr-101-1", "path": "src/refunds/retry.py",
     "description": "A retried refund sends a new idempotency key, so it can be paid twice."}]},
  {"id": "pr-102", "base_sha": "<full SHA>", "head_sha": "<full SHA>", "split": "holdout",
   "expected_findings": []}
]}
```

`split` is `train` (the default) or `holdout`. Tune on train cases and use
holdout cases as a fair check. `title` defaults to the head commit's subject.
`eval_review.py import-claude` converts a Claude Code eval set from
`.claude/code-review/eval/cases.yaml`. `import-claude --template` writes a
starter dataset.

```sh
cd path/to/clone  # holds every case's base and head commits
python3 pi-code-review/eval_review.py run --dataset cases.json --out runs/baseline \
  --model openrouter/anthropic/claude-sonnet-4.6 --model openrouter/openai/gpt-5 \
  --thinking high --runs 3 --review-md REVIEW.md
python3 pi-code-review/eval_review.py run --dataset cases.json --out runs/candidate \
  --model openrouter/anthropic/claude-sonnet-4.6 --review-md REVIEW.candidate.md
python3 pi-code-review/eval_review.py score runs/baseline runs/candidate \
  --judge-model openrouter/anthropic/claude-sonnet-4.6
python3 pi-code-review/eval_review.py compare runs/baseline runs/candidate
```

`run` replays each case `--runs` times for every `--model` and `--thinking`
pair through `review.sh`'s offline mode (`REVIEW_EVAL_MODE=1`). That mode runs
the same prompt, container, proxy, and result validation as a PR review. It
builds the PR from local git history without local filters or diff text
conversion, leaves out historical review comments, reviews, and CI results,
and drops the GitHub and Linear keys. It writes each validated review to disk. Each pair gets its own directory with the reviews,
the model and thinking level, the SHA-256 of the prompt and the `REVIEW.md` used,
each review's duration, and Pi's token usage. By default each case uses the
`REVIEW.md` on its base commit, which stands in for the default branch that a PR
review reads. Use `--review-md FILE` to test
a candidate file on every case, or `--no-review-md` to run without one.
The candidate file is copied into the run directory once, so editing it during
a run does not change the rules. `--review-guidance` and `--prompt` replay those
inputs, and `--jobs` runs reviews in parallel. Each run needs a new `--out`
directory; an existing run is never reused.

`score` sends each review's `[P0]`–`[P2]` findings and the expected findings to
an OpenRouter judge model, then reports, overall and per split:

- **Recall**: the share of expected findings caught. A finding counts as caught
  only when it matched in more than half of the case's runs (2 of 3), and a
  failed review counts as a miss.
- **Noise**: inline findings per review on healthy PRs, and the share of those
  reviews that requested changes.

`compare` takes two or more scored runs and prints a leaderboard: model,
thinking, recall per split, noise, failed reviews, average latency, and average
tokens. It also prints deltas against the first run, a per-bug catch matrix,
and which bugs each run newly caught or missed. It warns when runs used
different judges, cases, or run counts. Keep the judge model fixed across
compared runs. Small datasets give rough numbers, so repeat runs before
trusting a small difference.

## Drive sync

Publishes Markdown files whose frontmatter has `drive: <folder>` as Google Docs in that top-level
folder of a Google shared drive, using the Drive API's own Markdown import. One-way, repo to Drive;
it never deletes docs or creates folders. [`drive_sync.py`](drive-sync/drive_sync.py) documents the
rules. Auth is GitHub OIDC through Workload Identity Federation (WIF); there is no key file.

The calling repository adds `.github/workflows/drive-sync.yml` and uses the action directly, pinned
by commit SHA. There is no reusable workflow in between, so nothing in the chain follows a branch:

```yaml
name: Drive Sync
on:
  push:
    branches: [main]
    paths: ['**.md']
  workflow_dispatch:
    inputs:
      all:
        description: Sync every tagged file, not only changed ones
        type: boolean
        default: false
permissions:
  contents: read
  actions: read   # finds the last successful sync with `gh run list`
  id-token: write
jobs:
  drive-sync:
    runs-on: "runs-on=${{ github.run_id }}/pool=review-small-arm64"
    environment: drive-sync
    timeout-minutes: 10
    concurrency:
      group: drive-sync-${{ github.repository }}
      cancel-in-progress: false
    steps:
      - uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd # v6
        with:
          fetch-depth: 0   # the sync diffs against the last synced commit
          persist-credentials: false
      - uses: terros-inc/actions/drive-sync@<full commit SHA>
        with:
          drive-id: ${{ vars.DRIVE_SYNC_DRIVE_ID }}
          wif-provider: ${{ vars.DRIVE_SYNC_WIF_PROVIDER }}
          service-account: ${{ vars.DRIVE_SYNC_SERVICE_ACCOUNT }}
          all: ${{ inputs.all == true }}
```

Run the sync on the org's RunsOn self-hosted runners, as above, not on GitHub-hosted
`ubuntu-latest`: it starts on every Markdown push to `main`, and RunsOn keeps those runs off the
Actions minutes budget. This repository's own CI stays on GitHub-hosted runners because the
repository is public. The job needs Bash, Git, Python 3 and `gh`. It exits before authenticating
when no tagged file changed, and fails if one did but an input is empty.

Because the caller's own workflow runs the action, the OIDC token's `job_workflow_ref` is
`<owner>/<repo>/.github/workflows/drive-sync.yml@refs/heads/main`, whatever action SHA it pins. Run
the job in an environment (`drive-sync` above) so its `sub` does not match trust granted to the
branch, and give the Google WIF provider an attribute condition that accepts only that workflow on
the default branch of the listed repositories:

```
assertion.repository_owner == '<owner>' &&
assertion.environment == 'drive-sync' &&
assertion.job_workflow_ref in [
  '<owner>/<repo-a>/.github/workflows/drive-sync.yml@refs/heads/main',
  '<owner>/<repo-b>/.github/workflows/drive-sync.yml@refs/heads/main'
]
```

Bumping the action SHA in a caller is a reviewed change to that file on the default branch, so the
condition does not change when the pin moves.
