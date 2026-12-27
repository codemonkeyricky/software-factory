"""Git worktrees for units: create, refresh, commit, merge and remove."""

from __future__ import annotations

import fcntl
import json
import re
import subprocess
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
INTEGRATION_DIR = "_integration"
FALLBACK_IDENTITY = {"user.name": "Software Factory", "user.email": "factory@localhost"}
NO_HOOKS = ["-c", "core.hooksPath=/dev/null"]
PROTECTED_BRANCHES = ("main", "master")


class GitError(RuntimeError):
    """A git command failed; the message is git's own text."""


def _check_id(unit: str) -> str:
    """Return the unit id, or raise ValueError when it breaks the contract pattern."""
    if not isinstance(unit, str) or ID_RE.fullmatch(unit) is None:
        raise ValueError(f"bad unit id: {unit!r}")
    return unit


def _git(path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run git with `-C path` and argv only; raise GitError with git's words on failure."""
    result = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True
    )
    if check and result.returncode != 0:
        text = (result.stderr or result.stdout).strip()
        raise GitError(text or f"git {args[0]} failed")
    return result


def _settings(root) -> tuple[str, str]:
    """Read (base, integration) from root/factory.json and refuse protected branches."""
    config = json.loads((Path(root) / "factory.json").read_text())
    git = config.get("git")
    if not git:
        raise GitError("factory.json has no git section; git work is off")
    base, integration = git["base"], git["integration"]
    if integration in (*PROTECTED_BRANCHES, base):
        raise GitError(f"refusing integration branch {integration!r}")
    return base, integration


def _branch_exists(root, branch: str) -> bool:
    """True when the local branch exists."""
    return _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0


def _is_ancestor(root, ancestor: str, descendant: str) -> bool:
    """True when `ancestor` is reachable from `descendant` (both branch names)."""
    result = _git(
        root,
        "merge-base",
        "--is-ancestor",
        f"refs/heads/{ancestor}",
        f"refs/heads/{descendant}",
        check=False,
    )
    return result.returncode == 0


def _identity_args(path) -> list[str]:
    """`-c` pairs for any identity the repo does not configure."""
    args: list[str] = []
    for key, fallback in FALLBACK_IDENTITY.items():
        if not _git(path, "config", "--get", key, check=False).stdout.strip():
            args += ["-c", f"{key}={fallback}"]
    return args


def _head(path) -> str:
    """The commit sha at HEAD of a worktree."""
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _guard(path) -> None:
    """Refuse to write unless `path` is its own worktree folder, not a folder inside another repo."""
    top = _git(path, "rev-parse", "--show-toplevel").stdout.strip()
    if Path(top).resolve() != Path(path).resolve():
        raise GitError(f"{path} is not its own git worktree (git sees {top}); refusing to write")


def _detach(path) -> None:
    """Put a worktree on a detached head so that no branch is checked out in it."""
    _guard(path)
    if _git(path, "symbolic-ref", "-q", "HEAD", check=False).returncode == 0:
        _git(path, "checkout", "--force", "--detach")


def _branch_sha(root, branch: str) -> str:
    """The commit sha a local branch points at."""
    return _git(root, "rev-parse", f"refs/heads/{branch}").stdout.strip()


def _rollback(path, sha: str) -> None:
    """Make a worktree clean at `sha`: abort a merge in progress, reset hard, remove untracked files."""
    _guard(path)
    _git(path, "merge", "--abort", check=False)
    _git(path, "reset", "--hard", sha)
    _git(path, "clean", "-fd")


def _unit_path(root, unit: str) -> Path:
    """Folder of a unit's worktree."""
    return Path(root) / "run" / "worktrees" / unit


def _ensure_tree(root, path: Path, branch: str, start: str) -> str:
    """Make `path` a worktree on `branch`, cutting the branch from `start` if missing."""
    _git(root, "worktree", "prune")
    if not path.is_dir():
        path.parent.mkdir(parents=True, exist_ok=True)
        if _branch_exists(root, branch):
            _git(root, "worktree", "add", str(path), branch)
        else:
            _git(root, "worktree", "add", "-b", branch, str(path), start)
    return str(path)


def _ensure_integration(root, base: str, integration: str) -> Path:
    """Create the integration branch from base if missing, and its worktree, on a detached head."""
    if not _branch_exists(root, integration):
        _git(root, "branch", integration, base)
    path = Path(root) / "run" / "worktrees" / INTEGRATION_DIR
    _ensure_tree(root, path, integration, integration)
    _detach(path)
    return path


def ensure(root, unit: str) -> str:
    """Create or repair the unit's worktree and return its path."""
    _check_id(unit)
    base, integration = _settings(root)
    _ensure_integration(root, base, integration)
    return _ensure_tree(root, _unit_path(root, unit), f"unit/{unit}", integration)


def commit_all(root, unit: str, message: str) -> str | None:
    """Commit all work in the unit worktree; return the sha, or None when nothing changed."""
    path = ensure(root, unit)
    _guard(path)
    _git(path, "add", "-A")
    if _git(path, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return None
    _git(path, *NO_HOOKS, *_identity_args(path), "commit", "-m", message)
    return _head(path)


def changed(root, unit: str) -> bool:
    """True when the unit worktree has uncommitted work."""
    _check_id(unit)
    path = _unit_path(root, unit)
    if not path.is_dir():
        return False
    return bool(_git(path, "status", "--porcelain").stdout.strip())


def uncommitted(root, unit: str) -> list[str]:
    """Paths of the files left uncommitted in the unit worktree; ignored files are not counted."""
    _check_id(unit)
    path = _unit_path(root, unit)
    if not path.is_dir():
        return []
    listing = _git(path, "status", "--porcelain", "--untracked-files=all").stdout
    return [line[3:] for line in listing.splitlines() if line.strip()]


LEFT_OUT_SHOWN = 3


def _left_out_note(root, unit: str) -> str | None:
    """A note naming the uncommitted files a merge leaves out, or None when there are none."""
    files = uncommitted(root, unit)
    if not files:
        return None
    more = f" (+{len(files) - LEFT_OUT_SHOWN} more)" if len(files) > LEFT_OUT_SHOWN else ""
    names = ", ".join(files[:LEFT_OUT_SHOWN])
    return (f"uncommitted files would be lost: {names}{more}; "
            'set "commit": true on the station that writes them')


def _set_aside(root, unit: str, path: Path) -> str:
    """Remove the unit worktree and rename its branch to unit/<id>-old-<n>."""
    branch = f"unit/{unit}"
    _git(root, "worktree", "remove", "--force", str(path))
    n = 1
    while _branch_exists(root, f"{branch}-old-{n}"):
        n += 1
    old = f"{branch}-old-{n}"
    _git(root, "branch", "-m", branch, old)
    return old


def refresh(root, unit: str) -> str | None:
    """Merge the integration branch into the unit branch; return a note, or None if up to date."""
    _check_id(unit)
    _, integration = _settings(root)
    branch = f"unit/{unit}"
    path = Path(ensure(root, unit))
    if _is_ancestor(root, integration, branch):
        return None
    _guard(path)
    result = _git(
        path,
        *NO_HOOKS,
        *_identity_args(path),
        "merge",
        "--no-ff",
        "--no-edit",
        integration,
        check=False,
    )
    if result.returncode == 0:
        return f"merged {integration} into {branch}"
    old = _set_aside(root, unit, path)
    ensure(root, unit)
    return f"conflict with {integration}: kept old branch {old}, restarted {branch} from {integration}"


@contextmanager
def _merge_lock(root):
    """Hold an exclusive flock on run/merge.lock."""
    lock_path = Path(root) / "run" / "merge.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _checked_out_at(root, integration: str) -> str | None:
    """The folder where the integration branch is checked out, or None when no worktree has it."""
    listing = _git(root, "worktree", "list", "--porcelain").stdout
    for block in listing.split("\n\n"):
        lines = block.splitlines()
        folder = next((line[len("worktree "):] for line in lines if line.startswith("worktree ")), None)
        if folder is not None and f"branch refs/heads/{integration}" in lines:
            return folder
    return None


def _check_not_checked_out(root, integration: str) -> str | None:
    """A note when a user folder has the integration branch checked out, else None."""
    folder = _checked_out_at(root, integration)
    if folder is None:
        return None
    return (f"{integration} is checked out at {folder}; "
            "switch that folder to another branch, then retry")


def _move_branch(root, integration: str, new: str, old: str) -> bool:
    """Compare and swap the integration branch from `old` to `new`; False when it has moved."""
    result = _git(root, "update-ref", f"refs/heads/{integration}", new, old, check=False)
    return result.returncode == 0


def _merge_into(root, unit: str, checks: list, run_checks, base: str, integration: str) -> dict:
    """Merge the unit into the detached integration worktree, run checks, then move the branch.

    The branch moves only after every check has passed, and only if it still
    points where this merge started.
    """
    int_path = _ensure_integration(root, base, integration)
    held = _check_not_checked_out(root, integration)
    if held is not None:
        return {"ok": False, "note": held, "checks": []}
    before = _branch_sha(root, integration)
    _rollback(int_path, before)
    branch = f"unit/{unit}"
    left = _left_out_note(root, unit)
    if not _branch_exists(root, branch) or _is_ancestor(root, branch, integration):
        if left is not None:
            return {"ok": False, "note": left, "checks": []}
        note = "nothing to merge"
    else:
        _guard(int_path)
        result = _git(
            int_path,
            *NO_HOOKS,
            *_identity_args(int_path),
            "merge",
            "--no-ff",
            "--no-edit",
            "-m",
            f"Merge {branch}",
            branch,
            check=False,
        )
        if result.returncode != 0:
            _rollback(int_path, before)
            text = (result.stdout + result.stderr).strip()
            return {"ok": False, "note": f"merge conflict: {text}", "checks": []}
        note = f"merged {branch}"
    if left is not None:
        note = f"{note}; {left}"
    try:
        results = run_checks(checks, str(int_path))
    except Exception as exc:  # the caller's checks raised: undo the merge
        _rollback(int_path, _branch_sha(root, integration))
        return {"ok": False, "note": f"checks raised: {exc}", "checks": []}
    if checks:
        expected, got = Counter(c["name"] for c in checks), Counter(r.get("name") for r in results)
        if expected != got:
            _rollback(int_path, _branch_sha(root, integration))
            missing = sorted((expected - got).elements())
            if missing:
                note = "checks did not run: " + ", ".join(missing)
            else:
                extra = sorted(str(name) for name in (got - expected).elements())
                note = "check results do not match the configured checks: " + ", ".join(extra)
            return {"ok": False, "note": note, "checks": results}
    failed = [r["name"] for r in results if not r["ok"]]
    if failed:
        _rollback(int_path, _branch_sha(root, integration))
        return {"ok": False, "note": "checks failed: " + ", ".join(failed), "checks": results}
    held = _check_not_checked_out(root, integration)
    if held is not None:
        _rollback(int_path, _branch_sha(root, integration))
        return {"ok": False, "note": held, "checks": results}
    new = _head(int_path)
    if new != before and not _move_branch(root, integration, new, before):
        _rollback(int_path, _branch_sha(root, integration))
        note = f"{integration} moved during the checks; merge not applied"
        return {"ok": False, "note": note, "checks": results}
    return {"ok": True, "note": note, "checks": results}


def merge(root, unit: str, checks: list, run_checks) -> dict:
    """Merge a unit into integration, run checks there, and undo everything on failure.

    `run_checks(checks, cwd)` returns `[{"name", "ok", ...}]`. Files left uncommitted in the
    unit worktree are not merged: with nothing else to merge the merge fails, else the note names them.
    """
    _check_id(unit)
    base, integration = _settings(root)
    with _merge_lock(root):
        return _merge_into(root, unit, checks, run_checks, base, integration)


def remove(root, unit: str) -> None:
    """Remove the unit worktree; delete its branch only when merged into integration."""
    _check_id(unit)
    _, integration = _settings(root)
    path = _unit_path(root, unit)
    if path.is_dir():
        _git(root, "worktree", "remove", "--force", str(path))
    _git(root, "worktree", "prune")
    branch = f"unit/{unit}"
    if _branch_exists(root, branch) and _is_ancestor(root, branch, integration):
        _git(root, "branch", "-D", branch)
