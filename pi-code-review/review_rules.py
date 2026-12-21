#!/usr/bin/env python3
"""Load trusted repository review rules for Pi.

In a pull request review the rules come only from the head of the repository's
default branch, read through the GitHub API. They never come from the PR head,
the PR base commit, or the runner checkout: on a stacked PR the base is another
unreviewed branch, so only default-branch content counts as maintainer-written.
An offline replay reads the case's base commit from the local clone, or an
operator-supplied file.

Usage:
  review_rules.py check PATH
  review_rules.py default-branch OWNER/REPO PATH OUTPUT
  review_rules.py base BASE_SHA PATH OUTPUT
  review_rules.py file LOCAL_FILE OUTPUT
"""

import base64
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

MAX_RULES_BYTES = 100 * 1024
MAX_PATH_LENGTH = 1024
REGULAR_FILE_MODES = (0o100644, 0o100755)

DEFAULT_BRANCH_QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) { defaultBranchRef { name target { oid } } }
}"""

# The commit lookup proves the resolved commit exists, so a missing directory
# can be told apart from a commit that could not be read.
TREE_QUERY = """query($owner: String!, $name: String!, $oid: GitObjectID!, $expression: String!) {
  repository(owner: $owner, name: $name) {
    commit: object(oid: $oid) { __typename oid }
    tree: object(expression: $expression) {
      __typename
      ... on Tree { entries { name mode type oid size } }
    }
  }
}"""


def validate_path(path):
    """Return an error message for an unsafe repository path, or None."""
    if not isinstance(path, str) or not path:
        return "the path is empty"
    if len(path) > MAX_PATH_LENGTH:
        return "the path is too long"
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        return "the path contains control characters"
    if "\\" in path:
        return "the path must use forward slashes"
    if path.startswith("/"):
        return "the path must be relative to the repository root"
    if any(segment in ("", ".", "..") for segment in path.split("/")):
        return "the path must not contain empty, '.', or '..' segments"
    return None


def decode(data, label):
    """Decode rules text, or return (None, warning) when it is unusable."""
    if len(data) > MAX_RULES_BYTES:
        return None, f"{label} is larger than {MAX_RULES_BYTES} bytes; review rules were not loaded."
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, f"{label} is not UTF-8 text; review rules were not loaded."
    if "\x00" in text:
        return None, f"{label} contains NUL bytes; review rules were not loaded."
    if not text.strip():
        return None, None
    return text, None


def git(repo, *args):
    return subprocess.run(["git", "--literal-pathspecs", *args], cwd=repo, capture_output=True)


def load_from_base(base_sha, path, repo="."):
    """Read PATH from BASE_SHA's tree. Returns (text or None, warning or None)."""
    error = validate_path(path)
    if error:
        raise ValueError(f"Invalid review_rules_path: {error}.")
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha or ""):
        return None, "The PR base commit is unknown; review rules were not loaded."
    if git(repo, "cat-file", "-e", f"{base_sha}^{{commit}}").returncode != 0:
        return None, ("The PR base commit is not in the local clone; review rules were not loaded. "
                      "Check out with fetch-depth: 0 to load them.")

    # --full-tree resolves PATH from the repository root whatever the working
    # directory, and --literal-pathspecs keeps pathspec magic out of PATH.
    listing = git(repo, "ls-tree", "-z", "-l", "--full-tree", base_sha, "--", path)
    if listing.returncode != 0:
        return None, "Could not list the PR base commit; review rules were not loaded."
    for record in listing.stdout.split(b"\0"):
        if not record:
            continue
        metadata, _, entry_path = record.partition(b"\t")
        if entry_path != path.encode("utf-8"):
            continue
        fields = metadata.split()
        if len(fields) != 4 or fields[1] != b"blob" or fields[0] not in (b"100644", b"100755"):
            return None, f"{path} on the PR base commit is not a regular file; review rules were not loaded."
        if not fields[3].isdigit() or int(fields[3]) > MAX_RULES_BYTES:
            return None, (f"{path} on the PR base commit is larger than {MAX_RULES_BYTES} bytes; "
                          "review rules were not loaded.")
        blob = git(repo, "cat-file", "blob", fields[2].decode("ascii"))
        if blob.returncode != 0:
            return None, f"Could not read {path} from the PR base commit; review rules were not loaded."
        return decode(blob.stdout, f"{path} on the PR base commit")
    return None, None


def run_gh(*args):
    """Run a read-only gh api call and return its parsed JSON."""
    result = subprocess.run(["gh", "api", *args], capture_output=True)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()[-500:]
        raise ValueError(f"GitHub API request failed (gh exit {result.returncode}): {detail}")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ValueError("GitHub API returned a response that is not JSON.") from None


def graphql_repository(gh, query, owner, name, **variables):
    fields = [f"query={query}", f"owner={owner}", f"name={name}"]
    fields += [f"{key}={value}" for key, value in variables.items()]
    response = gh("graphql", *[part for field in fields for part in ("-f", field)])
    repository = (response.get("data") or {}).get("repository") if isinstance(response, dict) else None
    if not isinstance(repository, dict) or response.get("errors"):
        raise ValueError("GitHub did not return the repository.")
    return repository


def load_from_default_branch(repository, path, gh=run_gh):
    """Read PATH from the head of REPOSITORY's default branch through the GitHub API.

    Returns (text or None, warning or None, source). Raises ValueError when the
    default branch commit cannot be resolved or verified, so the caller fails
    closed instead of falling back to any PR-controlled commit.
    """
    error = validate_path(path)
    if error:
        raise ValueError(f"Invalid review_rules_path: {error}.")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
        raise ValueError("Invalid GitHub repository.")
    owner, name = repository.split("/")

    ref = graphql_repository(gh, DEFAULT_BRANCH_QUERY, owner, name).get("defaultBranchRef")
    branch = ref.get("name") if isinstance(ref, dict) else None
    oid = (ref.get("target") or {}).get("oid") if isinstance(ref, dict) else None
    if not isinstance(branch, str) or not branch or not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}", oid):
        raise ValueError("Could not resolve the head commit of the repository's default branch.")
    source = f"the default branch ({branch}) at {oid}"
    label = f"{path} on {source}"

    directory, _, file_name = path.rpartition("/")
    found = graphql_repository(gh, TREE_QUERY, owner, name, oid=oid, expression=f"{oid}:{directory}")
    commit = found.get("commit")
    if not isinstance(commit, dict) or commit.get("__typename") != "Commit" or commit.get("oid") != oid:
        raise ValueError(f"Could not read {source} from GitHub.")
    tree = found.get("tree")
    if not isinstance(tree, dict) or tree.get("__typename") != "Tree":
        if not directory:
            raise ValueError(f"Could not read the root tree of {source} from GitHub.")
        return None, None, source
    entries = tree.get("entries")
    if not isinstance(entries, list):
        raise ValueError(f"GitHub returned an unexpected tree for {source}.")
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise ValueError(f"GitHub returned an unexpected tree entry for {source}.")
        if entry["name"] != file_name:
            continue
        kind, mode, size = entry.get("type"), entry.get("mode"), entry.get("size")
        if not isinstance(kind, str) or not isinstance(mode, int) or not isinstance(size, int):
            raise ValueError(f"GitHub returned incomplete metadata for {label}.")
        if kind != "blob" or mode not in REGULAR_FILE_MODES:
            return None, f"{label} is not a regular file; review rules were not loaded.", source
        if size > MAX_RULES_BYTES:
            return None, f"{label} is larger than {MAX_RULES_BYTES} bytes; review rules were not loaded.", source
        blob_oid = entry.get("oid")
        if not isinstance(blob_oid, str) or not re.fullmatch(r"[0-9a-f]{40}", blob_oid):
            raise ValueError(f"GitHub returned an invalid object ID for {label}.")
        blob = gh(f"repos/{repository}/git/blobs/{blob_oid}")
        if not isinstance(blob, dict) or blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str):
            raise ValueError(f"GitHub returned an unexpected blob for {label}.")
        try:
            data = base64.b64decode(blob["content"])
        except ValueError:
            raise ValueError(f"GitHub returned an undecodable blob for {label}.") from None
        # Git object IDs hash the content, so this proves the bytes are the
        # default branch's file and nothing else.
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != blob_oid:
            raise ValueError(f"The content GitHub returned for {label} does not match its object ID.")
        text, warning = decode(data, label)
        return text, warning, source
    return None, None, source


def load_from_file(local_file):
    """Read an operator-supplied rules file (offline replay only)."""
    file = Path(local_file)
    try:
        if not file.is_file():
            raise ValueError(f"Review rules file is not a regular file: {local_file}")
        if file.stat().st_size > MAX_RULES_BYTES:
            raise ValueError(f"Review rules file is larger than {MAX_RULES_BYTES} bytes: {local_file}")
        data = file.read_bytes()
    except OSError as error:
        raise ValueError(f"Cannot read review rules file {local_file}: {error.strerror}") from None
    text, warning = decode(data, "The review rules file")
    if warning:
        raise ValueError(warning)
    return text


def main(argv):
    try:
        if len(argv) == 2 and argv[0] == "check":
            error = validate_path(argv[1])
            if error:
                raise ValueError(f"Invalid review_rules_path: {error}.")
            return 0
        if len(argv) == 4 and argv[0] == "default-branch":
            text, warning, source = load_from_default_branch(argv[1], argv[2])
            if warning:
                print(f"::warning::{warning}", file=sys.stderr)
            elif text:
                print(f"Loaded review rules from {argv[2]} on {source}.", file=sys.stderr)
            output = argv[3]
        elif len(argv) == 4 and argv[0] == "base":
            text, warning = load_from_base(argv[1], argv[2])
            if warning:
                print(f"::warning::{warning}", file=sys.stderr)
            output = argv[3]
        elif len(argv) == 3 and argv[0] == "file":
            text = load_from_file(argv[1])
            output = argv[2]
        else:
            print(__doc__.split("\n\n", 2)[2].rstrip(), file=sys.stderr)
            return 2
    except ValueError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    Path(output).write_text(text or "", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
