#!/usr/bin/env python3
"""Load trusted repository review rules for Pi.

In a pull request review the rules come only from the PR's base commit, never
from the PR head or the runner checkout, so a PR cannot rewrite the rules it is
reviewed against. An offline replay may instead pass an operator-supplied file.

Usage:
  review_rules.py check PATH
  review_rules.py base BASE_SHA PATH OUTPUT
  review_rules.py file LOCAL_FILE OUTPUT
"""

import re
import subprocess
import sys
from pathlib import Path

MAX_RULES_BYTES = 100 * 1024
MAX_PATH_LENGTH = 1024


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
        if len(argv) == 4 and argv[0] == "base":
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
