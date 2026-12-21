#!/usr/bin/env python3
"""Write a commit's files to a directory exactly as Git stores them.

`git archive` and checkout pass files through the local clone's smudge
filters, end-of-line and encoding conversion, and export attributes. In an
unlocked clone a smudge filter can decrypt files, which would put plaintext in
Pi's workspace. This writes raw blobs instead, so no repository or user
configuration can change what Pi sees.

Usage:
  export_snapshot.py COMMIT DESTINATION
"""

import os
import re
import subprocess
import sys

CHUNK_BYTES = 1024 * 1024


class SnapshotError(Exception):
    pass


def list_tree(commit):
    """Return [(mode, sha, path)] for every file, link, and submodule in COMMIT."""
    listing = subprocess.run(
        ["git", "ls-tree", "-r", "-z", "--full-tree", commit],
        capture_output=True,
    )
    if listing.returncode != 0:
        raise SnapshotError(f"Could not list {commit}.")
    entries = []
    for record in listing.stdout.split(b"\0"):
        if not record:
            continue
        metadata, separator, path = record.partition(b"\t")
        fields = metadata.split()
        if not separator or len(fields) != 3:
            raise SnapshotError("Unexpected git ls-tree output.")
        entries.append((fields[0], fields[2].decode("ascii"), path))
    return entries


def check_paths(entries):
    """Reject paths that could escape DESTINATION or write through a link."""
    paths = set()
    for _, _, path in entries:
        segments = path.split(b"/")
        if any(segment in (b"", b".", b"..") or segment.lower() == b".git" for segment in segments):
            raise SnapshotError(f"Unsafe path in tree: {path!r}")
        if path in paths:
            raise SnapshotError(f"Duplicate path in tree: {path!r}")
        paths.add(path)
    for path in paths:
        segments = path.split(b"/")
        for depth in range(1, len(segments)):
            if b"/".join(segments[:depth]) in paths:
                raise SnapshotError(f"Path is nested under a file: {path!r}")


class BlobReader:
    """Stream raw blobs from `git cat-file --batch`, which applies no filters."""

    def __init__(self):
        self.process = subprocess.Popen(
            ["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )

    def copy(self, sha, write):
        self.process.stdin.write(sha.encode("ascii") + b"\n")
        self.process.stdin.flush()
        header = self.process.stdout.readline()
        match = re.fullmatch(rb"([0-9a-f]+) blob ([0-9]+)\n", header)
        if not match or match.group(1).decode("ascii") != sha:
            raise SnapshotError(f"Could not read blob {sha}.")
        remaining = int(match.group(2))
        while remaining:
            chunk = self.process.stdout.read(min(remaining, CHUNK_BYTES))
            if not chunk:
                raise SnapshotError(f"Blob {sha} ended early.")
            write(chunk)
            remaining -= len(chunk)
        if self.process.stdout.read(1) != b"\n":
            raise SnapshotError(f"Unexpected git cat-file output after blob {sha}.")

    def close(self):
        self.process.stdin.close()
        self.process.stdout.close()
        if self.process.wait() != 0:
            raise SnapshotError("git cat-file failed.")


def export(commit, destination):
    entries = list_tree(commit)
    check_paths(entries)
    root = os.fsencode(destination)
    reader = BlobReader()
    links = []
    try:
        for mode, sha, path in entries:
            target = os.path.join(root, path)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if mode in (b"100644", b"100755"):
                descriptor = os.open(
                    target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o755 if mode == b"100755" else 0o644,
                )
                with os.fdopen(descriptor, "wb") as output:
                    reader.copy(sha, output.write)
            elif mode == b"120000":
                parts = []
                reader.copy(sha, parts.append)
                links.append((b"".join(parts), target))
            elif mode == b"160000":
                # Submodule contents are not part of this repository; like
                # git archive, leave an empty directory in their place.
                os.mkdir(target)
            else:
                raise SnapshotError(f"Unsupported tree entry mode {mode!r} for {path!r}")
    except BaseException:
        reader.process.kill()
        reader.process.wait()
        raise
    reader.close()
    # Links are created last, and check_paths guarantees nothing is written
    # beneath one, so no write can follow a link out of DESTINATION.
    for link_target, target in links:
        os.symlink(link_target, target)


def main(argv):
    if len(argv) != 2:
        print(__doc__.split("\n\n", 2)[2].rstrip(), file=sys.stderr)
        return 2
    commit, destination = argv
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        print("::error::The snapshot commit must be a full commit SHA.", file=sys.stderr)
        return 1
    try:
        export(commit, destination)
    except (SnapshotError, OSError) as error:
        print(f"::error::Could not export the review snapshot: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
