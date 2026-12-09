from __future__ import annotations

import os
from pathlib import Path

import pytest
from git import Repo

from path_sync._internal import git_ops
from path_sync._internal.git_ops import (
    GH_PR_BODY_MAX_CHARS,
    _truncate_body,
    push_branch,
    remote_branch_has_same_content,
)


def _commit_file(repo: Repo, root: Path, rel: str, content: str, when: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    repo.index.add([rel])
    env = os.environ.copy()
    if when:
        env["GIT_AUTHOR_DATE"] = when
        env["GIT_COMMITTER_DATE"] = when
    repo.git.commit("-m", "commit", env=env)


def test_path_is_dirty_clean(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    path = tmp_repo / "clean.txt"
    path.write_text("x")
    _commit_file(repo, tmp_repo, "clean.txt", "x")
    assert git_ops.path_porcelain_status(repo, path) is None
    assert not git_ops.path_is_dirty(repo, path)


def test_path_is_dirty_modified(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    path = tmp_repo / "dirty.txt"
    _commit_file(repo, tmp_repo, "dirty.txt", "a")
    path.write_text("b")
    assert git_ops.path_is_dirty(repo, path)


def test_path_is_dirty_untracked(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    path = tmp_repo / "new.txt"
    path.write_text("new")
    assert git_ops.path_is_dirty(repo, path)


def test_file_last_commit_unix_missing_path(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    path = tmp_repo / "never.txt"
    path.write_text("x")
    assert git_ops.file_last_commit_unix(repo, path) is None


def test_file_last_commit_unix(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    when = "2026-09-01T12:00:00+0000"
    _commit_file(repo, tmp_repo, "dated.txt", "v1", when)
    path = tmp_repo / "dated.txt"
    ts = git_ops.file_last_commit_unix(repo, path)
    assert ts is not None
    _commit_file(repo, tmp_repo, "dated.txt", "v2", "2026-10-01T12:00:00+0000")
    ts2 = git_ops.file_last_commit_unix(repo, path)
    assert ts is not None and ts2 is not None
    assert ts2 > ts


def test_walk_file_history_two_commits(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    _commit_file(repo, tmp_repo, "hist.txt", "v1")
    _commit_file(repo, tmp_repo, "hist.txt", "v2")
    versions = git_ops.walk_file_history(repo, "hist.txt")
    assert [v.path for v in versions] == ["hist.txt", "hist.txt"]
    assert versions[0].commit_unix >= versions[1].commit_unix
    assert all(v.renamed_from is None for v in versions)


def test_walk_file_history_rename(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    _commit_file(repo, tmp_repo, "old.txt", "content")
    repo.git.mv("old.txt", "new.txt")
    repo.git.commit("-m", "rename")
    versions = git_ops.walk_file_history(repo, "new.txt")
    assert versions[0].path == "new.txt"
    assert versions[0].renamed_from == "old.txt"
    assert versions[-1].path == "old.txt"


def test_walk_file_history_missing_path(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    assert git_ops.walk_file_history(repo, "never.txt") == []


def test_walk_file_history_non_ascii_path(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    _commit_file(repo, tmp_repo, "café.md", "v1")
    _commit_file(repo, tmp_repo, "café.md", "v2")
    versions = git_ops.walk_file_history(repo, "café.md")
    assert [v.path for v in versions] == ["café.md", "café.md"]
    assert git_ops.file_content_at_commit(repo, versions[0].sha, versions[0].path) == "v2"


def test_commit_paths_leaves_other_staged(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    _commit_file(repo, tmp_repo, "merged.txt", "base")
    _commit_file(repo, tmp_repo, "other.txt", "base")
    (tmp_repo / "merged.txt").write_text("merged")
    (tmp_repo / "other.txt").write_text("staged")
    repo.git.add("other.txt")
    assert git_ops.commit_paths(repo, ["merged.txt"], "merge merged.txt")
    assert repo.head.commit.message.strip() == "merge merged.txt"
    assert repo.git.diff("--cached", "--name-only").splitlines() == ["other.txt"]


def test_file_content_at_commit(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    _commit_file(repo, tmp_repo, "present.txt", "hello")
    sha = repo.head.commit.hexsha
    assert git_ops.file_content_at_commit(repo, sha, "present.txt") == "hello"
    assert git_ops.file_content_at_commit(repo, sha, "absent.txt") is None


def test_get_file_content_at_ref_nested_file(tmp_repo):
    repo = git_ops.get_repo(tmp_repo)
    _commit_file(repo, tmp_repo, "sub/dir/nested.txt", "hello")
    assert git_ops.get_file_content_at_ref(repo, tmp_repo / "sub" / "dir" / "nested.txt", "HEAD") == "hello"
    assert git_ops.get_file_content_at_ref(repo, tmp_repo / "sub" / "dir" / "absent.txt", "HEAD") is None


def test_truncate_body_short_unchanged():
    body = "short body"
    assert _truncate_body(body) == body


def test_truncate_body_at_limit_unchanged():
    body = "x" * GH_PR_BODY_MAX_CHARS
    assert _truncate_body(body) == body


def test_truncate_body_over_limit():
    body = "x" * (GH_PR_BODY_MAX_CHARS + 500)
    result = _truncate_body(body)
    assert len(result) == GH_PR_BODY_MAX_CHARS
    assert result.endswith("... (truncated, output too long for PR body)")


def test_truncate_body_closes_open_code_fence():
    prefix = "## Command Output\n\n```\n"
    filler = "log line\n" * 10_000
    body = prefix + filler
    assert len(body) > GH_PR_BODY_MAX_CHARS

    result = _truncate_body(body)
    assert len(result) <= GH_PR_BODY_MAX_CHARS
    assert "\n```\n" in result[len(prefix) :]
    assert result.endswith("... (truncated, output too long for PR body)")


def test_truncate_body_no_extra_fence_when_closed():
    prefix = "## Output\n\n```\nsome log\n```\n\nmore text\n"
    filler = "x" * GH_PR_BODY_MAX_CHARS
    body = prefix + filler

    result = _truncate_body(body)
    assert len(result) == GH_PR_BODY_MAX_CHARS
    assert "```\n\n... (truncated" not in result


def _init_repo_with_remote(tmp_path: Path) -> tuple[Repo, Repo]:
    bare_path = tmp_path / "remote.git"
    bare = Repo.init(bare_path, bare=True)
    bare.git.symbolic_ref("HEAD", "refs/heads/main")

    clone_path = tmp_path / "clone"
    clone = Repo.clone_from(str(bare_path), str(clone_path))
    (clone_path / "file.txt").write_text("initial")
    clone.index.add(["file.txt"])
    clone.index.commit("initial")
    clone.git.push("-u", "origin", "main")
    return bare, clone


def test_same_content_returns_true(tmp_path: Path):
    _, clone = _init_repo_with_remote(tmp_path)
    clone.git.checkout("-b", "feature")
    (Path(clone.working_dir) / "file.txt").write_text("updated")
    clone.index.add(["file.txt"])
    clone.index.commit("first")
    clone.git.push("-u", "origin", "feature")

    clone.git.commit("--allow-empty", "-m", "second")

    assert remote_branch_has_same_content(clone, "feature")


def test_different_content_returns_false(tmp_path: Path):
    _, clone = _init_repo_with_remote(tmp_path)
    clone.git.checkout("-b", "feature")
    (Path(clone.working_dir) / "file.txt").write_text("v1")
    clone.index.add(["file.txt"])
    clone.index.commit("first")
    clone.git.push("-u", "origin", "feature")

    (Path(clone.working_dir) / "file.txt").write_text("v2")
    clone.index.add(["file.txt"])
    clone.index.commit("second")

    assert not remote_branch_has_same_content(clone, "feature")


def test_no_remote_branch_returns_false(tmp_path: Path):
    _, clone = _init_repo_with_remote(tmp_path)
    clone.git.checkout("-b", "new-branch")
    (Path(clone.working_dir) / "file.txt").write_text("changed")
    clone.index.add(["file.txt"])
    clone.index.commit("first")

    assert not remote_branch_has_same_content(clone, "new-branch")


def test_push_branch_skips_when_content_unchanged(tmp_path: Path):
    _, clone = _init_repo_with_remote(tmp_path)
    clone.git.checkout("-b", "feature")
    (Path(clone.working_dir) / "file.txt").write_text("updated")
    clone.index.add(["file.txt"])
    clone.index.commit("first")
    clone.git.push("-u", "origin", "feature")

    clone.git.commit("--allow-empty", "-m", "empty commit")

    assert not push_branch(clone, "feature", force=True)


def test_push_branch_pushes_when_content_differs(tmp_path: Path):
    _, clone = _init_repo_with_remote(tmp_path)
    clone.git.checkout("-b", "feature")
    (Path(clone.working_dir) / "file.txt").write_text("v1")
    clone.index.add(["file.txt"])
    clone.index.commit("first")
    clone.git.push("-u", "origin", "feature")

    (Path(clone.working_dir) / "file.txt").write_text("v2")
    clone.index.add(["file.txt"])
    clone.index.commit("second")

    assert push_branch(clone, "feature", force=True)


@pytest.mark.parametrize(
    ("func", "args"),
    [
        (git_ops._get_repo_full_name, ()),
        (git_ops._get_pr_number, ("branch",)),
        (git_ops.get_pr_body, ("branch",)),
        (git_ops.create_or_update_pr, ("branch", "title")),
    ],
)
def test_gh_stdout_utf8(tmp_path, locale_cp1252, commands_print_utf8, func, args):
    assert func(tmp_path, *args) == "Ángel ✓"


@pytest.mark.parametrize("commands_print_utf8", [1], indirect=True)
@pytest.mark.parametrize(
    ("func", "args"),
    [
        (git_ops._get_repo_full_name, ()),
        (git_ops._get_pr_number, ("branch",)),
        (git_ops.close_pr, ("branch", "comment")),
    ],
)
def test_gh_stderr_utf8_logged(tmp_path, caplog, locale_cp1252, commands_print_utf8, func, args):
    func(tmp_path, *args)
    assert "Ángel ✓" in caplog.text


@pytest.mark.parametrize("commands_print_utf8", [1], indirect=True)
def test_create_or_update_pr_error_utf8(tmp_path, locale_cp1252, commands_print_utf8):
    with pytest.raises(RuntimeError, match="Ángel ✓"):
        git_ops.create_or_update_pr(tmp_path, "branch", "title")


@pytest.mark.parametrize(
    "content",
    [b"one\r\ntwo\r\n", b"one\ntwo\n", b"one\rtwo\r"],
    ids=["crlf", "lf", "cr"],
)
def test_file_content_at_commit_translates_newlines(tmp_repo, content):
    repo = git_ops.get_repo(tmp_repo)
    (tmp_repo / "file.txt").write_bytes(content)
    repo.index.add(["file.txt"])
    repo.index.commit("file")
    assert git_ops.file_content_at_commit(repo, repo.head.commit.hexsha, "file.txt") == "one\ntwo\n"


@pytest.mark.parametrize(
    "content",
    [b"one\r\ntwo\r\n", b"one\ntwo\n", b"one\rtwo\r"],
    ids=["crlf", "lf", "cr"],
)
def test_get_file_content_at_ref_translates_newlines(tmp_repo, content):
    repo = git_ops.get_repo(tmp_repo)
    (tmp_repo / "file.txt").write_bytes(content)
    repo.index.add(["file.txt"])
    repo.index.commit("file")
    assert git_ops.get_file_content_at_ref(repo, tmp_repo / "file.txt", "HEAD") == "one\ntwo\n"
