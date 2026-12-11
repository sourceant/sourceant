"""What has changed in a checkout, without anybody hosting it.

The hosted path learns about a change because a forge told it. Work in progress
on somebody's laptop has no forge and no pull request, and that is exactly when
being told what is wrong is worth the most: before it is proposed to anyone.

So the same change set is read straight from git. Uncommitted work is included,
because uncommitted work is the work.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

from src.core.scope import Scope

from .models import ChangedFile, ChangeSet

TIMEOUT = 60

# Enough of a change to show all of it to a person. What a model is sent is
# bounded separately and far lower, so this is only about what a page can draw
# and what an answer can carry.
#
# Too low and the files at the end of a long change arrive with no diff at all,
# which reads as "nothing changed here" rather than as "this was cut off".
MAX_DIFF = 2_000_000

STATUS = {
    "A": "added",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
    "M": "modified",
}


class GitError(RuntimeError):
    pass


def _git(root: Path, *arguments: str) -> str:
    try:
        completed = subprocess.run(
            ["git", *arguments],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise GitError(str(error)) from error
    if completed.returncode != 0:
        raise GitError(completed.stderr.strip() or "git failed")
    return completed.stdout


def default_branch(root: Path) -> str:
    """What this checkout branched off, as its remote says.

    The remote's own head, not a guess at a name: a repository whose trunk is
    `dev` is not unusual, and reviewing a branch against a `main` that has not
    moved in a year reports the year as the change.
    """
    for reference in ("refs/remotes/origin/HEAD",):
        try:
            named = _git(root, "symbolic-ref", "--quiet", reference).strip()
        except GitError:
            continue
        if named:
            return named.removeprefix("refs/remotes/origin/")
    for name in ("main", "master", "dev", "develop"):
        try:
            _git(root, "rev-parse", "--verify", "--quiet", name)
        except GitError:
            continue
        return name
    return ""


def branch_of(root: Path) -> str:
    """What this checkout is on, or the commit when it is on no branch."""
    try:
        named = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except GitError:
        return ""
    return "" if named == "HEAD" else named


def commits_since(root: Path, base: str) -> int:
    """How many commits this checkout has that the branch it came from does not."""
    if not base:
        return 0
    try:
        return int(_git(root, "rev-list", "--count", f"{base}..HEAD").strip() or 0)
    except (GitError, ValueError):
        return 0


# Enough to read what the work was, without paging a long-lived branch.
MAX_COMMITS = 100


def commits_in(root: Path, base: str, limit: int = MAX_COMMITS) -> list[dict]:
    """The commits this checkout has that the branch it came from does not.

    Newest first. Uncommitted work is not here: it is in the diff.
    """
    if not base:
        return []
    # A unit separator, because a subject may contain anything a person typed.
    fields = "%H%x1f%an%x1f%aI%x1f%s%x1f%b"
    try:
        written = _git(
            root,
            "log",
            f"--max-count={limit}",
            f"--format={fields}%x1e",
            f"{base}..HEAD",
        )
    except GitError:
        return []

    found = []
    for record in written.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split("\x1f")
        if len(parts) < 4:
            continue
        found.append(
            {
                "sha": parts[0],
                "author": parts[1],
                "at": parts[2],
                "subject": parts[3],
                "body": parts[4].strip() if len(parts) > 4 else "",
            }
        )
    return found


def _base(root: Path, against: str) -> str:
    """Where this branch left the one it is going back to.

    The fork point rather than the tip, so a trunk that moved on while somebody
    worked does not turn everybody else's commits into their change.
    """
    if not against:
        return ""
    for candidate in (f"origin/{against}", against):
        try:
            return _git(root, "merge-base", "HEAD", candidate).strip()
        except GitError:
            continue
    return ""


def _differ(root: Path, *arguments: str) -> str:
    """git diff, where a difference is the answer rather than a failure.

    ``--no-index`` exits 1 when the files differ, which is the case this is
    called for.
    """
    try:
        completed = subprocess.run(
            ["git", "diff", *arguments],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise GitError(str(error)) from error
    if completed.returncode > 1:
        raise GitError(completed.stderr.strip() or "git failed")
    return completed.stdout


def _untracked(root: Path) -> list[str]:
    """Files git has not been told about yet.

    A file somebody has written but not staged is still part of what they are
    about to propose, and it is the part most likely to have been forgotten.

    A directory comes back where git will not look inside one, which is how it
    reports a checkout nested in this one: a worktree, or a repository somebody
    cloned in here. Whatever is in there is that checkout's work and not this
    one's, so it is left out rather than reported as a file somebody added.
    """
    try:
        listed = _git(root, "ls-files", "--others", "--exclude-standard")
    except GitError:
        return []
    return [
        line
        for line in listed.splitlines()
        if line and not line.isspace() and not line.endswith("/")
    ]


# The line git starts every file's patch with. Splitting on it turns one diff
# into the piece belonging to each file, without asking git once per file.
FILE = re.compile(r"^diff --git ", re.MULTILINE)

# Enough of one file to read, and a stop before a generated bundle fills a
# screen nobody was going to scroll.
MAX_PATCH = 60_000


def split(diff: str) -> dict[str, str]:
    """One diff, as the piece of it belonging to each file.

    Keyed by the path on the right of the change, which is the file as it is
    now. A deletion has no right side, so it is keyed by the left.
    """
    pieces: dict[str, str] = {}
    for piece in FILE.split(diff):
        if not piece.strip():
            continue
        piece = "diff --git " + piece
        first = piece.splitlines()[0]
        # `diff --git a/where b/where`, and a path with a space in it is why
        # this reads the halves rather than splitting on whitespace.
        marker = first.find(" b/")
        if marker == -1:
            continue
        right = first[marker + 3 :].strip()
        left = first[len("diff --git a/") : marker].strip()
        name = right if right != "dev/null" else left
        if name:
            pieces[name] = piece[:MAX_PATCH]
    return pieces


def _changed(root: Path, base: str) -> list[ChangedFile]:
    lines = _git(root, "diff", "--name-status", base).splitlines()
    files: list[ChangedFile] = []
    seen: set[str] = set()
    for line in lines:
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        letter = parts[0][:1]
        path = parts[-1]
        if not path or path in seen:
            continue
        seen.add(path)
        files.append(ChangedFile(path=path, change=STATUS.get(letter, "modified")))

    for path in _untracked(root):
        if path in seen:
            continue
        seen.add(path)
        files.append(ChangedFile(path=path, change="added"))
    return files


def read_change(
    root: Path,
    scope: Scope,
    against: str = "",
    title: str = "",
    description: str = "",
    impact_scope: Scope | None = None,
    complete_diff: bool = False,
) -> ChangeSet | None:
    """This checkout's work, as the same change set a hosted review is given.

    None when nothing has changed, which is a fine answer and not an error.
    """
    root = Path(root)
    if not (root / ".git").exists():
        raise GitError("not a git checkout")

    against = against or default_branch(root)
    base = _base(root, against)
    if not base:
        raise GitError(
            "Could not tell what this branch came from. Name the branch to "
            "compare against."
        )

    files = _changed(root, base)
    if not files:
        return None

    diff = _git(root, "diff", base)
    for path in _untracked(root):
        if len(diff) > MAX_DIFF:
            break
        diff += _differ(root, "--no-index", "--", os.devnull, path)
    if len(diff) > MAX_DIFF and not complete_diff:
        diff = diff[:MAX_DIFF] + "\n… the rest of the diff was left out\n"

    # Each file carries its own piece, so a screen can show somebody what
    # changed in the file they are looking at rather than a list of names.
    pieces = split(diff)
    files = [
        replace(
            item,
            properties={**dict(item.properties), "patch": pieces.get(item.path, "")},
        )
        for item in files
    ]

    try:
        revision = _git(root, "rev-parse", "HEAD").strip()
    except GitError:
        revision = ""

    return ChangeSet(
        scope=scope,
        files=tuple(files),
        revision=revision,
        base_revision=base,
        title=title,
        description=description,
        diff=diff,
        # A checkout knows which repository it is and nothing about which
        # system holds it. Asked of the repository alone the walk cannot
        # leave it, so reaching anywhere else takes a scope from whoever
        # drew the system.
        impact_scope=impact_scope,
        repository_paths=lambda: tuple(
            _git(
                root, "ls-files", "--cached", "--others", "--exclude-standard"
            ).splitlines()
        ),
    )
