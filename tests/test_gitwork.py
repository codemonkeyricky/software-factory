"""Tests for factory.gitwork on real temporary git repositories."""

import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from factory import gitwork
from factory.gitwork import GitError

SETTINGS = {"base": "main", "integration": "factory/integration"}


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    """Keep the user's global git config out of every test."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def run_git(cwd, *args):
    """Run git in cwd and return its stdout."""
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def make_root(tmp_path, git_cfg=SETTINGS, user=True):
    """Create a user checkout on main with factory.json; optionally set a local identity."""
    root = tmp_path / "root"
    root.mkdir()
    run_git(root, "init", "-q", "-b", "main")
    if user:
        run_git(root, "config", "user.name", "Tester")
        run_git(root, "config", "user.email", "tester@example.com")
    (root / "factory.json").write_text(json.dumps({"name": "t", "git": git_cfg}))
    (root / "README.md").write_text("root\n")
    (root / ".gitignore").write_text("run/\n")
    run_git(root, "add", "-A")
    run_git(root, "-c", "user.name=Setup", "-c", "user.email=setup@example.com",
            "commit", "-q", "-m", "init")
    return root


def commit_file(root, unit, name, text):
    """Write a file in the unit worktree and commit it; return the sha."""
    path = Path(gitwork.ensure(root, unit))
    (path / name).write_text(text)
    return gitwork.commit_all(root, unit, f"{unit} writes {name}")


def pass_checks(checks, cwd):
    """A run_checks stand-in that passes every check."""
    return [{"name": c["name"], "ok": True} for c in checks]


def integration_path(root):
    """Folder of the integration worktree."""
    return Path(root) / "run" / "worktrees" / "_integration"


def integration_sha(root):
    """Sha of the integration branch."""
    return run_git(root, "rev-parse", "refs/heads/factory/integration")


def test_ensure_twice_returns_same_worktree(tmp_path):
    root = make_root(tmp_path)
    first = gitwork.ensure(root, "a")
    second = gitwork.ensure(root, "a")
    assert first == second
    assert Path(first).is_dir()
    assert run_git(root, "rev-parse", "--verify", "refs/heads/unit/a")
    assert integration_path(root).is_dir()


def test_ensure_after_worktree_deleted_by_hand(tmp_path):
    root = make_root(tmp_path)
    path = gitwork.ensure(root, "a")
    shutil.rmtree(path)
    gitwork.ensure(root, "a")
    assert Path(path, ".git").exists()
    shutil.rmtree(integration_path(root))
    gitwork.ensure(root, "a")
    assert integration_path(root).is_dir()


def test_ensure_when_branch_exists_without_worktree(tmp_path):
    root = make_root(tmp_path)
    path = gitwork.ensure(root, "a")
    commit_file(root, "a", "work.txt", "kept\n")
    run_git(root, "worktree", "remove", "--force", path)
    gitwork.ensure(root, "a")
    assert (Path(path) / "work.txt").read_text() == "kept\n"


def test_unit_cut_after_merge_sees_merged_file(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "shared.txt", "from a\n")
    assert gitwork.merge(root, "a", [], pass_checks)["ok"] is True
    path_b = gitwork.ensure(root, "b")
    assert (Path(path_b) / "shared.txt").read_text() == "from a\n"


def test_commit_all_with_and_without_changes(tmp_path):
    root = make_root(tmp_path)
    gitwork.ensure(root, "a")
    assert gitwork.commit_all(root, "a", "nothing") is None
    sha = commit_file(root, "a", "f.txt", "x\n")
    assert sha is not None
    assert run_git(root, "rev-parse", "refs/heads/unit/a") == sha


def test_commit_all_uses_fallback_identity(tmp_path):
    root = make_root(tmp_path, user=False)
    commit_file(root, "a", "f.txt", "x\n")
    author = run_git(root, "log", "-1", "--format=%an|%ae", "refs/heads/unit/a")
    assert author == "Software Factory|factory@localhost"


def test_changed_counts_uncommitted_work(tmp_path):
    root = make_root(tmp_path)
    path = Path(gitwork.ensure(root, "a"))
    assert gitwork.changed(root, "a") is False
    (path / "f.txt").write_text("x\n")
    assert gitwork.changed(root, "a") is True
    gitwork.commit_all(root, "a", "save")
    assert gitwork.changed(root, "a") is False


def test_merge_pass_runs_checks_in_integration(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    seen = {}

    def run_checks(checks, cwd):
        seen["cwd"] = cwd
        seen["names"] = [c["name"] for c in checks]
        return [{"name": "t", "ok": True}]

    result = gitwork.merge(root, "a", [{"name": "t", "command": ["true"]}], run_checks)
    assert result["ok"] is True
    assert result["checks"] == [{"name": "t", "ok": True}]
    assert seen == {"cwd": str(integration_path(root)), "names": ["t"]}
    assert (integration_path(root) / "f.txt").read_text() == "x\n"


def test_merge_nothing_to_merge_still_runs_checks(tmp_path):
    root = make_root(tmp_path)
    gitwork.ensure(root, "a")
    calls = []
    result = gitwork.merge(root, "a", [], lambda c, cwd: calls.append(cwd) or [])
    assert result == {"ok": True, "note": "nothing to merge", "checks": []}
    assert calls == [str(integration_path(root))]


def test_merge_conflict_keeps_sha_and_clean_worktree(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "base", "x.txt", "base\n")
    gitwork.merge(root, "base", [], pass_checks)
    gitwork.ensure(root, "a")
    gitwork.ensure(root, "b")
    commit_file(root, "a", "x.txt", "from a\n")
    commit_file(root, "b", "x.txt", "from b\n")
    assert gitwork.merge(root, "b", [], pass_checks)["ok"] is True
    before = integration_sha(root)

    def must_not_run(checks, cwd):
        raise AssertionError("checks must not run after a conflict")

    result = gitwork.merge(root, "a", [], must_not_run)
    assert result["ok"] is False
    assert "CONFLICT" in result["note"]
    assert integration_sha(root) == before
    assert run_git(integration_path(root), "status", "--porcelain") == ""


def test_failing_checks_keep_sha(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    before = integration_sha(root)
    result = gitwork.merge(root, "a", [{"name": "t"}], lambda c, cwd: [{"name": "t", "ok": False}])
    assert result["ok"] is False
    assert result["note"] == "checks failed: t"
    assert integration_sha(root) == before
    assert not (integration_path(root) / "f.txt").exists()


def test_run_checks_raising_resets(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    before = integration_sha(root)

    def boom(checks, cwd):
        raise RuntimeError("runner broke")

    result = gitwork.merge(root, "a", [], boom)
    assert result == {"ok": False, "note": "checks raised: runner broke", "checks": []}
    assert integration_sha(root) == before
    assert run_git(integration_path(root), "status", "--porcelain") == ""


def test_dirty_integration_is_reset_before_merge(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    gitwork.ensure(root, "a")
    (integration_path(root) / "README.md").write_text("dirty\n")
    (integration_path(root) / "junk.txt").write_text("junk\n")
    result = gitwork.merge(root, "a", [], pass_checks)
    assert result["ok"] is True
    assert not (integration_path(root) / "junk.txt").exists()
    assert (integration_path(root) / "README.md").read_text() == "root\n"
    assert run_git(integration_path(root), "status", "--porcelain") == ""


def test_refresh_clean_merges_integration_into_unit(tmp_path):
    root = make_root(tmp_path)
    gitwork.ensure(root, "a")
    assert gitwork.refresh(root, "a") is None
    commit_file(root, "b", "from_b.txt", "b\n")
    gitwork.merge(root, "b", [], pass_checks)
    note = gitwork.refresh(root, "a")
    assert note == "merged factory/integration into unit/a"
    assert (Path(gitwork.ensure(root, "a")) / "from_b.txt").exists()
    assert gitwork.refresh(root, "a") is None


def test_refresh_conflict_keeps_old_branches(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "base", "x.txt", "base\n")
    gitwork.merge(root, "base", [], pass_checks)
    gitwork.ensure(root, "a")
    gitwork.ensure(root, "b")
    commit_file(root, "a", "x.txt", "from a\n")
    commit_file(root, "b", "x.txt", "from b\n")
    gitwork.merge(root, "b", [], pass_checks)

    note = gitwork.refresh(root, "a")
    assert "unit/a-old-1" in note
    assert run_git(root, "rev-parse", "--verify", "refs/heads/unit/a-old-1")
    assert (Path(gitwork.ensure(root, "a")) / "x.txt").read_text() == "from b\n"

    commit_file(root, "a", "x.txt", "again a\n")
    commit_file(root, "c", "x.txt", "from c\n")
    gitwork.merge(root, "c", [], pass_checks)
    note = gitwork.refresh(root, "a")
    assert "unit/a-old-2" in note
    assert run_git(root, "rev-parse", "--verify", "refs/heads/unit/a-old-2")


@pytest.mark.parametrize("integration", ["main", "master", "base"])
def test_refuses_protected_integration(tmp_path, integration):
    root = make_root(tmp_path, git_cfg={"base": "base", "integration": integration})
    with pytest.raises(GitError):
        gitwork.ensure(root, "a")
    with pytest.raises(GitError):
        gitwork.merge(root, "a", [], pass_checks)


def test_refuses_missing_git_section(tmp_path):
    root = make_root(tmp_path, git_cfg=None)
    with pytest.raises(GitError):
        gitwork.ensure(root, "a")


@pytest.mark.parametrize(
    "unit", ["", "a b", "-x", "_integration", "../escape", "a/b", "a" * 65, "a\n"]
)
def test_bad_unit_ids_are_refused(tmp_path, unit):
    root = make_root(tmp_path)
    with pytest.raises(ValueError):
        gitwork.ensure(root, unit)
    with pytest.raises(ValueError):
        gitwork.merge(root, unit, [], pass_checks)


def test_remove_deletes_merged_branch_and_keeps_unmerged(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    gitwork.merge(root, "a", [], pass_checks)
    commit_file(root, "b", "g.txt", "y\n")
    gitwork.remove(root, "a")
    gitwork.remove(root, "b")
    assert not Path(root, "run", "worktrees", "a").exists()
    assert run_git(root, "branch", "--list", "unit/a") == ""
    assert run_git(root, "branch", "--list", "unit/b") == "unit/b"


def test_user_checkout_unchanged_after_full_cycle(tmp_path):
    root = make_root(tmp_path)
    (root / "README.md").write_text("root with uncommitted edit\n")
    (root / "notes.txt").write_text("untracked\n")
    watched = [root / "README.md", root / "notes.txt", root / "factory.json",
               root / ".git" / "index", root / ".git" / "HEAD"]

    def snapshot():
        return [p.read_bytes() for p in watched] + [run_git(root, "rev-parse", "HEAD")]

    before = snapshot()
    gitwork.ensure(root, "a")
    commit_file(root, "a", "f.txt", "x\n")
    gitwork.merge(root, "a", [], pass_checks)
    gitwork.ensure(root, "b")
    gitwork.refresh(root, "b")
    commit_file(root, "b", "g.txt", "y\n")
    gitwork.remove(root, "b")
    gitwork.remove(root, "a")
    assert snapshot() == before


def is_detached(path):
    """True when the worktree at path has a detached head."""
    done = subprocess.run(
        ["git", "-C", str(path), "symbolic-ref", "-q", "HEAD"], capture_output=True
    )
    return done.returncode != 0


def test_checks_see_old_branch_and_merged_file(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "shared.txt", "from a\n")
    commit_file(root, "b", "other.txt", "b\n")
    before = integration_sha(root)
    seen = {}

    def run_checks(checks, cwd):
        seen["branch_during"] = integration_sha(root)
        seen["file_in_checks"] = (Path(cwd) / "shared.txt").exists()
        assert gitwork.refresh(root, "b") is None
        seen["b_has_file"] = (Path(gitwork.ensure(root, "b")) / "shared.txt").exists()
        return [{"name": "t", "ok": True}]

    result = gitwork.merge(root, "a", [{"name": "t"}], run_checks)
    assert result["ok"] is True
    assert seen == {"branch_during": before, "file_in_checks": True, "b_has_file": False}
    assert integration_sha(root) != before
    assert (integration_path(root) / "shared.txt").exists()


def test_kill_during_checks_leaves_branch_and_next_merges_work(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    before = integration_sha(root)
    marker = tmp_path / "in_checks"
    code = textwrap.dedent(f"""
        import time
        from pathlib import Path
        from factory import gitwork

        def run_checks(checks, cwd):
            Path({str(marker)!r}).write_text("started")
            time.sleep(60)
            return []

        gitwork.merge({str(root)!r}, "a", [], run_checks)
    """)
    repo = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(repo)}
    child = subprocess.Popen([sys.executable, "-c", code], env=env)
    try:
        deadline = time.monotonic() + 20
        while not marker.exists():
            assert time.monotonic() < deadline, "child never reached the checks"
            time.sleep(0.05)
        child.kill()
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
    assert integration_sha(root) == before

    failing = gitwork.merge(root, "a", [{"name": "t"}], lambda c, cwd: [{"name": "t", "ok": False}])
    assert failing["ok"] is False
    assert integration_sha(root) == before
    assert run_git(integration_path(root), "status", "--porcelain") == ""

    commit_file(root, "c", "g.txt", "y\n")
    assert gitwork.merge(root, "c", [], pass_checks)["ok"] is True
    assert (integration_path(root) / "g.txt").exists()
    assert not (integration_path(root) / "f.txt").exists()
    assert run_git(root, "rev-parse", "--verify", "refs/heads/unit/a")


def test_branch_move_refused_when_branch_moved_during_checks(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    other = run_git(root, "rev-parse", "refs/heads/unit/a")

    def move_branch(checks, cwd):
        run_git(root, "update-ref", "refs/heads/factory/integration", other)
        return [{"name": "t", "ok": True}]

    result = gitwork.merge(root, "a", [], move_branch)
    assert result["ok"] is False
    assert "moved during the checks" in result["note"]
    assert integration_sha(root) == other
    assert run_git(integration_path(root), "status", "--porcelain") == ""


def test_integration_worktree_on_branch_is_detached_by_merge(tmp_path):
    root = make_root(tmp_path)
    gitwork.ensure(root, "a")
    path = integration_path(root)
    run_git(root, "worktree", "remove", "--force", str(path))
    run_git(root, "worktree", "add", str(path), "factory/integration")
    assert is_detached(path) is False
    commit_file(root, "a", "f.txt", "x\n")
    assert gitwork.merge(root, "a", [], pass_checks)["ok"] is True
    assert is_detached(path) is True
    assert (path / "f.txt").exists()


def test_guard_refuses_unit_folder_that_is_not_a_worktree(tmp_path):
    root = make_root(tmp_path)
    fake = Path(root, "run", "worktrees", "a")
    fake.mkdir(parents=True)
    (fake / "f.txt").write_text("plain\n")
    watched = [root / "README.md", root / "factory.json", root / ".git" / "index", root / ".git" / "HEAD"]

    def snapshot():
        return [p.read_bytes() for p in watched] + [run_git(root, "status", "--porcelain")]

    before = snapshot()
    with pytest.raises(GitError, match="not its own git worktree"):
        gitwork.commit_all(root, "a", "must not commit")
    assert snapshot() == before
    assert (fake / "f.txt").read_text() == "plain\n"


def test_guard_refuses_integration_folder_that_is_not_a_worktree(tmp_path):
    root = make_root(tmp_path)
    run_git(root, "branch", "factory/integration", "main")
    fake = integration_path(root)
    fake.mkdir(parents=True)
    (fake / "f.txt").write_text("plain\n")
    watched = [root / "README.md", root / "factory.json", root / ".git" / "index", root / ".git" / "HEAD"]

    def snapshot():
        return [p.read_bytes() for p in watched] + [run_git(root, "status", "--porcelain")]

    before = snapshot()
    with pytest.raises(GitError, match="not its own git worktree"):
        gitwork.merge(root, "a", [], pass_checks)
    assert snapshot() == before
    assert (fake / "f.txt").read_text() == "plain\n"


TWO_CHECKS = [{"name": "tests", "command": ["true"]}, {"name": "lint", "command": ["true"]}]


@pytest.mark.parametrize("results, note", [
    pytest.param([], "checks did not run: lint, tests", id="no-results"),
    pytest.param([{"name": "tests", "ok": True}], "checks did not run: lint", id="one-of-two"),
    pytest.param([{"name": "other", "ok": True}, {"name": "tests", "ok": True}],
                 "checks did not run: lint", id="wrong-name"),
])
def test_merge_fails_when_configured_checks_did_not_all_run(tmp_path, results, note):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    before = integration_sha(root)
    result = gitwork.merge(root, "a", TWO_CHECKS, lambda checks, cwd: results)
    assert result["ok"] is False
    assert result["note"] == note
    assert integration_sha(root) == before
    assert not (integration_path(root) / "f.txt").exists()


def test_merge_fails_on_a_duplicate_check_result(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    before = integration_sha(root)
    doubled = [{"name": "tests", "ok": True}, {"name": "tests", "ok": True}]
    result = gitwork.merge(root, "a", [{"name": "tests"}], lambda checks, cwd: doubled)
    assert result["ok"] is False
    assert result["note"] == "check results do not match the configured checks: tests"
    assert integration_sha(root) == before


def snapshot(folder):
    """Every file under folder (not .git) as bytes, plus HEAD and status."""
    files = {}
    for path in sorted(Path(folder).rglob("*")):
        rel = path.relative_to(folder)
        if rel.parts[0] == ".git" or not path.is_file():
            continue
        files[str(rel)] = path.read_bytes()
    return files, run_git(folder, "rev-parse", "HEAD"), run_git(folder, "status", "--porcelain")


def held_note(user):
    return (f"factory/integration is checked out at {user}; "
            "switch that folder to another branch, then retry")


def test_merge_refused_before_checks_when_a_user_folder_has_the_branch(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    before = integration_sha(root)
    user = tmp_path / "mine"
    run_git(root, "worktree", "add", str(user), "factory/integration")
    snap = snapshot(user)

    def must_not_run(checks, cwd):
        raise AssertionError("checks must not run while a user folder holds the branch")

    result = gitwork.merge(root, "a", [{"name": "t"}], must_not_run)
    assert result == {"ok": False, "note": held_note(user), "checks": []}
    assert integration_sha(root) == before
    assert snapshot(user) == snap


def test_checkout_that_appears_during_checks_stops_the_branch_move(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    before = integration_sha(root)
    user = tmp_path / "mine"
    seen = {}

    def run_checks(checks, cwd):
        run_git(root, "worktree", "add", str(user), "factory/integration")
        seen["snap"] = snapshot(user)
        return [{"name": "t", "ok": True}]

    result = gitwork.merge(root, "a", [{"name": "t"}], run_checks)
    assert result["ok"] is False
    assert result["note"] == held_note(user)
    assert integration_sha(root) == before
    assert snapshot(user) == seen["snap"]
    assert run_git(user, "rev-parse", "--abbrev-ref", "HEAD") == "factory/integration"
    assert not (integration_path(root) / "f.txt").exists()


def test_uncommitted_lists_left_out_files_and_names_three_in_the_note(tmp_path):
    root = make_root(tmp_path)
    commit_file(root, "a", "f.txt", "x\n")
    path = Path(gitwork.ensure(root, "a"))
    for name in ("b.txt", "c.txt", "d.txt", "e.txt"):
        (path / name).write_text("x\n")
    assert gitwork.uncommitted(root, "a") == ["b.txt", "c.txt", "d.txt", "e.txt"]
    result = gitwork.merge(root, "a", [], lambda checks, cwd: [])
    assert result["ok"] is True
    assert result["note"] == ('merged unit/a; uncommitted files would be lost: b.txt, c.txt, d.txt '
                              '(+1 more); set "commit": true on the station that writes them')
    assert (path / "b.txt").read_text() == "x\n"


def test_merge_with_only_uncommitted_files_fails_and_keeps_them(tmp_path):
    root = make_root(tmp_path)
    path = Path(gitwork.ensure(root, "a"))
    (path / "scratch.txt").write_text("x\n")
    calls = []
    result = gitwork.merge(root, "a", [], lambda checks, cwd: calls.append(cwd) or [])
    assert result == {"ok": False, "checks": [],
                      "note": ('uncommitted files would be lost: scratch.txt; '
                               'set "commit": true on the station that writes them')}
    assert calls == []
    assert (path / "scratch.txt").read_text() == "x\n"
