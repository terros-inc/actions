#!/usr/bin/env bash
set -euo pipefail
umask 077

fail() {
  echo "::error::$1" >&2
  exit 1
}

# Offline replay (REVIEW_EVAL_MODE=1) reviews a historical PR from local git
# history for evaluation. It runs the same prompt, container, proxy, and
# validation steps, writes the validated review to REVIEW_OUTPUT_DIR, and never
# calls GitHub: no gh command runs and the GitHub and Linear keys are dropped.
case "${REVIEW_EVAL_MODE:-}" in
  "") eval_mode=0 ;;
  1) eval_mode=1 ;;
  *) fail "REVIEW_EVAL_MODE must be 1 or unset." ;;
esac

review_tools=(docker git jq python3)
[[ "$eval_mode" == 1 ]] || review_tools+=(gh)
for review_tool in "${review_tools[@]}"; do
  command -v "$review_tool" >/dev/null || fail "Required command not found: $review_tool"
done

if [[ "$eval_mode" == 1 ]]; then
  unset GH_TOKEN GITHUB_TOKEN LINEAR_API_KEY
  [[ -n "${REVIEW_OUTPUT_DIR:-}" && -d "$REVIEW_OUTPUT_DIR" ]] || fail "REVIEW_OUTPUT_DIR must be an existing directory in offline replay."
  [[ "${REVIEW_BASE_SHA:-}" =~ ^[0-9a-f]{40}$ ]] || fail "REVIEW_BASE_SHA must be a full commit SHA in offline replay."
  [[ -z "${PR_NUMBER:-}" || "$PR_NUMBER" =~ ^[1-9][0-9]*$ ]] || fail "pr_number must be a positive pull request number."
  REVIEW_REPOSITORY=${REVIEW_REPOSITORY:-local/replay}
else
  [[ -z "${REVIEW_RULES_FILE:-}" ]] || fail "REVIEW_RULES_FILE is only supported in offline replay."
  [[ -n "${GH_TOKEN:-}" ]] || fail "github_token is required."
  [[ "${PR_NUMBER:-}" =~ ^[1-9][0-9]*$ ]] || fail "pr_number must be a positive pull request number."
fi
[[ -n "${OPENROUTER_API_KEY:-}" ]] || fail "OPENROUTER_API_KEY must be provided from a GitHub secret."
[[ "${PI_MODEL:-}" == openrouter/* ]] || fail "model must use the openrouter/model format."
openrouter_model=${PI_MODEL#openrouter/}
[[ -n "$openrouter_model" ]] || fail "An OpenRouter model ID is required."
[[ "${HEAD_SHA:-}" =~ ^[0-9a-f]{40}$ ]] || fail "head_sha must be a full commit SHA."
[[ "${REVIEW_REPOSITORY:-}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "Invalid GitHub repository."
[[ -n "${REVIEW_ACTION_PATH:-}" && -n "${PI_REVIEW_IMAGE:-}" ]] || fail "The action path and image are required."
[[ -n "${RUNNER_TEMP:-}" ]] || fail "RUNNER_TEMP is required."

case "${PI_THINKING:-}" in
  off|minimal|low|medium|high|xhigh|max) ;;
  *) fail "Invalid thinking level." ;;
esac

# An unset path uses the default REVIEW.md; an explicitly blank one disables
# repository review rules.
review_rules_path=${REVIEW_RULES_PATH-REVIEW.md}
if [[ -n "$review_rules_path" ]]; then
  python3 "$REVIEW_ACTION_PATH/review_rules.py" check "$review_rules_path" || fail "Invalid review_rules_path."
fi

if [[ "$eval_mode" == 1 ]]; then
  git cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null || fail "head_sha is not in the local clone."
  git cat-file -e "$REVIEW_BASE_SHA^{commit}" 2>/dev/null || fail "REVIEW_BASE_SHA is not in the local clone."
else
  [[ "$(git rev-parse HEAD)" == "$HEAD_SHA" ]] || fail "Check out head_sha before running Pi Code Review."
fi

review_dir=$(mktemp -d "$RUNNER_TEMP/pi-code-review.XXXXXX")
proxy_pid=
cleanup() {
  if [[ -n "$proxy_pid" ]]; then
    kill "$proxy_pid" 2>/dev/null || true
    wait "$proxy_pid" 2>/dev/null || true
  fi
  rm -rf -- "$review_dir"
}
trap cleanup EXIT

mkdir -p "$review_dir/context" "$review_dir/workspace" "$review_dir/action"
cp "$REVIEW_ACTION_PATH/run-pi.sh" "$REVIEW_ACTION_PATH/linear-graphql.mjs" "$review_dir/action/"

gather_replay_context() {
  # Rebuild the PR as it was opened. Historical review comments, reviews, and
  # post-merge checks are withheld so they cannot reveal the expected findings.
  merge_base=$(git merge-base "$base_sha" "$HEAD_SHA") || fail "The base and head commits share no history."
  # --no-textconv keeps local diff drivers, such as decryption, out of the diff,
  # and the submodule options stop local configuration from expanding or hiding
  # gitlink changes.
  git diff --no-color --no-ext-diff --no-textconv --submodule=short --ignore-submodules=dirty "$merge_base" "$HEAD_SHA" -- > "$review_dir/context/diff.patch"
  git diff --no-ext-diff --no-textconv --submodule=short --ignore-submodules=dirty --name-only -z "$merge_base" "$HEAD_SHA" -- > "$review_dir/changed-files"
  python3 -I - "$review_dir/changed-files" "$review_dir/context/pr.json" <<'PY'
import json
import os
import sys

with open(sys.argv[1], "rb") as names:
    paths = [name.decode("utf-8", "surrogateescape") for name in names.read().split(b"\0") if name]
pr = {
    "title": os.environ.get("REVIEW_EVAL_TITLE", ""),
    "body": os.environ.get("REVIEW_EVAL_BODY", ""),
    "baseRefName": "",
    "baseRefOid": os.environ["REVIEW_BASE_SHA"],
    "headRefOid": os.environ["HEAD_SHA"],
    "files": [{"path": path} for path in paths],
    "isDraft": False,
    "state": "OFFLINE_REPLAY",
}
with open(sys.argv[2], "w", encoding="utf-8") as output:
    json.dump(pr, output)
PY
  : > "$review_dir/context/comments.jsonl"
  : > "$review_dir/context/reviews.jsonl"
  printf 'CI context is not available in this review; continue from the other evidence.\n' > "$review_dir/context/checks.txt"
}

gather_pr_context() {
  # The host gathers GitHub evidence while authenticated. Pi only reads these
  # files and a fresh snapshot of committed source, never the runner checkout.
  gh pr view "$PR_NUMBER" --repo "$REVIEW_REPOSITORY" \
    --json title,body,baseRefName,baseRefOid,headRefOid,files,isDraft,state \
    > "$review_dir/context/pr.json"
  [[ "$(jq -r '.state' "$review_dir/context/pr.json")" == "OPEN" ]] || fail "The pull request is no longer open."
  [[ "$(jq -r '.headRefOid' "$review_dir/context/pr.json")" == "$HEAD_SHA" ]] || fail "The pull request head changed; rerun the review."

  gh pr diff "$PR_NUMBER" --repo "$REVIEW_REPOSITORY" > "$review_dir/context/diff.patch"
  gh api --paginate "repos/$REVIEW_REPOSITORY/pulls/$PR_NUMBER/comments" \
    --jq '.[] | {path, line, body, commit_id, user: .user.login}' \
    > "$review_dir/context/comments.jsonl"
  gh api --paginate "repos/$REVIEW_REPOSITORY/pulls/$PR_NUMBER/reviews" \
    --jq '.[] | {state, body, commit_id, user: .user.login}' \
    > "$review_dir/context/reviews.jsonl"

  if gh pr checks "$PR_NUMBER" --repo "$REVIEW_REPOSITORY" > "$review_dir/context/checks.txt" 2>&1; then
    printf '\nChecks command exit status: 0\n' >> "$review_dir/context/checks.txt"
  else
    checks_status=$?
    printf '\nChecks command exit status: %s\n' "$checks_status" >> "$review_dir/context/checks.txt"
    printf 'CI context is unavailable or incomplete; continuing the review with the available evidence.\n' >> "$review_dir/context/checks.txt"
  fi
}

if [[ "$eval_mode" == 1 ]]; then
  base_sha=$REVIEW_BASE_SHA
  gather_replay_context
else
  gather_pr_context
  base_sha=$(jq -r '.baseRefOid // ""' "$review_dir/context/pr.json")
fi

# Review rules are trusted repository configuration. A PR review reads them
# from the head of the repository's default branch through the GitHub API,
# never from the PR head, the runner checkout, or the PR base commit, which on
# a stacked PR is another unreviewed branch. If that commit cannot be resolved
# or verified, the review stops rather than falling back. An offline replay
# reads the case's base commit or an operator-supplied candidate file.
rules_file="$review_dir/review-rules.md"
: > "$rules_file"
rules_source=none
if [[ "$eval_mode" == 1 && -n "${REVIEW_RULES_FILE:-}" ]]; then
  python3 "$REVIEW_ACTION_PATH/review_rules.py" file "$REVIEW_RULES_FILE" "$rules_file" || fail "Could not load REVIEW_RULES_FILE."
  rules_source=file
elif [[ -n "$review_rules_path" && "$eval_mode" == 1 ]]; then
  python3 "$REVIEW_ACTION_PATH/review_rules.py" base "$base_sha" "$review_rules_path" "$rules_file" || fail "Could not load review rules."
  rules_source=base
elif [[ -n "$review_rules_path" ]]; then
  python3 "$REVIEW_ACTION_PATH/review_rules.py" default-branch "$REVIEW_REPOSITORY" "$review_rules_path" "$rules_file" \
    || fail "Could not load review rules from the default branch; no review was posted."
  rules_source=default-branch
fi

# Raw blobs, not git archive: local smudge filters (for example a decryption
# filter in an unlocked clone) must never put converted content in front of Pi.
python3 -I "$REVIEW_ACTION_PATH/export_snapshot.py" "$HEAD_SHA" "$review_dir/workspace" \
  || fail "Could not export the committed source snapshot."
REVIEW_RULES_PATH="${review_rules_path:-REVIEW.md}" \
  python3 "$REVIEW_ACTION_PATH/prepare_prompt.py" "$review_dir/context/prompt.md" "$rules_file"

# Only the fixed OpenRouter upstream receives the provider key. The container
# gets an ephemeral local proxy token and has no GitHub or provider credential.
bridge_ip=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
[[ -n "$bridge_ip" ]] || fail "Could not find the Docker bridge gateway."
proxy_token=$(python3 -I -c 'import secrets; print(secrets.token_hex(32))')
ready_file="$review_dir/proxy-port"
python3 "$REVIEW_ACTION_PATH/model_proxy.py" \
  --bind "$bridge_ip" --ready "$ready_file" --model "$openrouter_model" --token "$proxy_token" \
  > "$review_dir/proxy.log" 2>&1 &
proxy_pid=$!

for _ in {1..50}; do
  [[ -s "$ready_file" ]] && break
  kill -0 "$proxy_pid" 2>/dev/null || fail "The model proxy failed to start."
  sleep 0.1
done
[[ -s "$ready_file" ]] || fail "Timed out starting the model proxy."
proxy_port=$(<"$ready_file")
[[ "$proxy_port" =~ ^[1-9][0-9]*$ ]] || fail "Invalid model proxy port."

PROXY_URL="http://$bridge_ip:$proxy_port/v1" PROXY_TOKEN="$proxy_token" \
  OPENROUTER_MODEL="$openrouter_model" python3 -I - "$review_dir/context/models.json" <<'PY'
import json
import os
import sys

config = {
    "providers": {
        "review-proxy": {
            "baseUrl": os.environ["PROXY_URL"],
            "api": "openai-completions",
            "apiKey": os.environ["PROXY_TOKEN"],
            "models": [{"id": os.environ["OPENROUTER_MODEL"], "reasoning": True}],
        }
    }
}
with open(sys.argv[1], "w", encoding="utf-8") as output:
    json.dump(config, output)
PY

if [[ -n "${LINEAR_API_KEY:-}" ]]; then
  LINEAR_READ_URL="http://$bridge_ip:$proxy_port" \
    python3 -I - "$review_dir/context/linear.json" <<'PY'
import json
import os
import sys

with open(sys.argv[1], "w", encoding="utf-8") as output:
    json.dump({"baseUrl": os.environ["LINEAR_READ_URL"]}, output)
PY
fi

{
  if [[ -n "${PR_NUMBER:-}" ]]; then
    printf 'Review pull request #%s in %s at commit %s.\n' "$PR_NUMBER" "$REVIEW_REPOSITORY" "$HEAD_SHA"
  else
    printf 'Review the pull request in %s at commit %s.\n' "$REVIEW_REPOSITORY" "$HEAD_SHA"
  fi
  printf 'The PR evidence is in /review/context and the committed source is in /workspace.\n'
  if [[ -n "${REVIEW_PROMPT:-}" ]]; then
    printf '\nAdditional review guidance:\n%s\n' "$REVIEW_PROMPT"
  fi
} > "$review_dir/context/request.txt"

# Docker receives only explicitly listed variables and mounts. In particular,
# GH_TOKEN, OPENROUTER_API_KEY, LINEAR_API_KEY, the runner checkout, and
# Docker's socket stay out. Linear reuses the independent, temporary model
# proxy token; its actual API key remains in the host proxy process.
# A finished review can arrive wrapped in prose or with the wrong fields, so an
# answer without exactly one review object gets one more run. Nothing has been
# posted at this point, which makes the second run safe.
for attempt in 1 2; do
  pi_status=0
  docker run --rm --read-only --user "$(id -u):$(id -g)" \
    --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
    --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
    --mount "type=bind,source=$review_dir/workspace,target=/workspace,readonly" \
    --mount "type=bind,source=$review_dir/context,target=/review/context,readonly" \
    --mount "type=bind,source=$review_dir/action,target=/review/action,readonly" \
    --env PI_MODEL_ID="review-proxy/$openrouter_model" \
    --env PI_THINKING="$PI_THINKING" \
    "$PI_REVIEW_IMAGE" /bin/bash /review/action/run-pi.sh \
    > "$review_dir/events-$attempt.jsonl" 2> "$review_dir/pi.stderr" || pi_status=$?

  if ! python3 "$REVIEW_ACTION_PATH/extract_result.py" \
    "$review_dir/events-$attempt.jsonl" "$review_dir/pi.stderr" "$pi_status" "$review_dir/answer.txt"; then
    # Only allowlisted proxy metadata is logged; upstream bodies and Pi's raw
    # stderr can contain secrets and must never be copied into the job log.
    python3 -I - "$review_dir/proxy.log" <<'PY'
import re
import sys

with open(sys.argv[1], encoding="utf-8", errors="replace") as log:
    for line in log:
        if re.fullmatch(r"Model proxy: (?:upstream HTTP [1-5][0-9]{2}|transport failed|stream failed|client disconnected|forwarded [0-9]+ bytes)\n", line):
            print(line, end="", file=sys.stderr)
PY
    fail "Pi did not produce a complete review; see the safe diagnostics above."
  fi

  if python3 "$REVIEW_ACTION_PATH/prepare_review.py" --extract "$review_dir/answer.txt" "$review_dir/result.json"; then
    break
  fi
  [[ "$attempt" == 1 ]] || fail "Pi's second answer was not a review either; no review was posted."
  echo "::warning::Pi's answer was not a review; asking once more."
  printf '\nAn earlier answer to this request could not be used. Return only one JSON object with exactly event, body, and comments.\n' \
    >> "$review_dir/context/request.txt"
done

# Validate the agent's untrusted output and fix the target on the host. Pi's
# text never becomes a shell command or an arbitrary GitHub API operation.
python3 "$REVIEW_ACTION_PATH/prepare_review.py" \
  "$review_dir/result.json" "$review_dir/context/pr.json" \
  "$HEAD_SHA" "$review_dir/payload.json"

if [[ "$eval_mode" == 1 ]]; then
  cp "$review_dir/payload.json" "$REVIEW_OUTPUT_DIR/review.json"
  cp "$review_dir/context/prompt.md" "$REVIEW_OUTPUT_DIR/prompt.md"
  python3 "$REVIEW_ACTION_PATH/extract_result.py" --usage "$review_dir"/events-*.jsonl "$REVIEW_OUTPUT_DIR/usage.json"
  RULES_SOURCE=$rules_source MERGE_BASE=$merge_base BASE_SHA=$base_sha \
    python3 -I - "$review_dir/context/prompt.md" "$rules_file" "$REVIEW_OUTPUT_DIR/meta.json" "$REVIEW_ACTION_PATH/prompt.md" <<'PY'
import hashlib
import json
import os
import sys

def digest(path):
    with open(path, "rb") as source:
        return hashlib.sha256(source.read()).hexdigest()

rules_present = os.path.getsize(sys.argv[2]) > 0
meta = {
    "model": os.environ["PI_MODEL"],
    "thinking": os.environ["PI_THINKING"],
    "base_sha": os.environ["BASE_SHA"],
    "merge_base": os.environ["MERGE_BASE"],
    "head_sha": os.environ["HEAD_SHA"],
    "prompt_sha256": digest(sys.argv[1]),
    "prompt_template_sha256": digest(sys.argv[4]),
    "review_rules_source": os.environ["RULES_SOURCE"] if rules_present else "none",
    "review_rules_sha256": digest(sys.argv[2]) if rules_present else None,
}
with open(sys.argv[3], "w", encoding="utf-8") as output:
    json.dump(meta, output)
PY
  printf 'Offline replay: wrote the validated review to %s; nothing was posted.\n' "$REVIEW_OUTPUT_DIR/review.json"
  exit 0
fi

current_pr=$(gh pr view "$PR_NUMBER" --repo "$REVIEW_REPOSITORY" --json state,headRefOid,baseRefOid)
[[ "$(jq -r '.state' <<< "$current_pr")" == "OPEN" ]] || fail "The pull request closed during review."
[[ "$(jq -r '.headRefOid' <<< "$current_pr")" == "$HEAD_SHA" ]] || fail "The pull request head changed during review; no review was posted."
[[ "$(jq -r '.baseRefOid // ""' <<< "$current_pr")" == "$base_sha" ]] || fail "The pull request base changed during review; no review was posted."

# Each inline finding is a separate write. A failed CLI call may have reached
# GitHub even when its response was lost, so never retry it automatically.
summary_payload="$review_dir/summary.json"
jq '{commit_id, event, body}' "$review_dir/payload.json" > "$summary_payload"
failed_posts="$review_dir/failed-comments.jsonl"
: > "$failed_posts"
comment_count=$(jq -r '.comments | length' "$review_dir/payload.json")
for ((comment_index = 0; comment_index < comment_count; comment_index++)); do
  comment_payload="$review_dir/comment-$comment_index.json"
  comment_response="$review_dir/comment-$comment_index.response"
  comment_error="$review_dir/comment-$comment_index.error"
  jq --argjson index "$comment_index" '{commit_id} + .comments[$index]' \
    "$review_dir/payload.json" > "$comment_payload"

  post_status=0
  if gh api --method POST "repos/$REVIEW_REPOSITORY/pulls/$PR_NUMBER/comments" \
    --input "$comment_payload" > "$comment_response" 2> "$comment_error"; then
    if jq -e '.id | numbers' "$comment_response" >/dev/null 2>&1; then
      printf 'Posted inline finding %s of %s.\n' "$((comment_index + 1))" "$comment_count"
      continue
    fi
    printf 'GitHub CLI returned success without a review-comment ID.\n' >> "$comment_error"
  else
    post_status=$?
  fi

  failure_record="$review_dir/comment-$comment_index.failure.json"
  if jq -nc --argjson index "$comment_index" --argjson exit_status "$post_status" \
    --rawfile stderr "$comment_error" --rawfile response "$comment_response" \
    --slurpfile comment "$comment_payload" \
    '{index: $index, exit_status: $exit_status,
      diagnostic: (if $stderr != "" then $stderr else $response end),
      comment: $comment[0]}' > "$failure_record"; then
    cat "$failure_record" >> "$failed_posts"
    jq -c '{index, exit_status, path: .comment.path, line: .comment.line,
      diagnostic: (.diagnostic | .[0:1000])}' "$failure_record"
  else
    printf 'Could not record details for inline finding %s; continuing to the final review.\n' "$((comment_index + 1))" >&2
  fi
done

if [[ -s "$failed_posts" ]]; then
  if python3 "$REVIEW_ACTION_PATH/prepare_review.py" --summary \
    "$review_dir/payload.json" "$failed_posts" "$review_dir/summary-with-failures.json"; then
    summary_payload="$review_dir/summary-with-failures.json"
  else
    printf 'Could not add inline-post diagnostics to the final review; posting the original summary.\n' >&2
  fi
fi

final_response="$review_dir/final-review.response"
final_error="$review_dir/final-review.error"
if gh api --method POST "repos/$REVIEW_REPOSITORY/pulls/$PR_NUMBER/reviews" \
  --input "$summary_payload" > "$final_response" 2> "$final_error"; then
  if jq -e '.id | numbers' "$final_response" >/dev/null 2>&1; then
    jq '{id, state, html_url}' "$final_response"
  else
    fail "The final review request returned without a review ID. Its publication status is uncertain; no retry was attempted."
  fi
else
  final_status=$?
  jq -Rs '{final_review_error: .}' < "$final_error" >&2
  fail "The final review was not confirmed (GitHub CLI exit $final_status); no retry was attempted."
fi
