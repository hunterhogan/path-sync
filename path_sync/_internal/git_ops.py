from __future__ import annotations

import logging
import os
import re
import subprocess
from configparser import NoOptionError, NoSectionError
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from git import GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Repo

logger = logging.getLogger(__name__)

GH_PR_BODY_MAX_CHARS = 64536  # real limit is 65536, but we leave some buffer
_TRUNCATION_NOTICE = "\n\n... (truncated, output too long for PR body)"
_CODE_FENCE_RE = re.compile(r"^`{3,}", re.MULTILINE)


def _truncate_body(body: str) -> str:
    if len(body) <= GH_PR_BODY_MAX_CHARS:
        return body
    cut = GH_PR_BODY_MAX_CHARS - len(_TRUNCATION_NOTICE)
    truncated = body[:cut]
    fence_count = len(_CODE_FENCE_RE.findall(truncated))
    suffix = "\n```" + _TRUNCATION_NOTICE if fence_count % 2 else _TRUNCATION_NOTICE
    return truncated[: GH_PR_BODY_MAX_CHARS - len(suffix)] + suffix


def _auth_url(url: str) -> str:
    """Inject GH_TOKEN into HTTPS URL for authentication."""
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        return url
    if url.startswith("https://github.com/"):
        return url.replace("https://", f"https://x-access-token:{token}@")
    return url


def get_repo(path: Path) -> Repo:
    try:
        return Repo(path)
    except InvalidGitRepositoryError as e:
        raise ValueError(f"Not a git repository: {path}") from e


def is_git_repo(path: Path) -> bool:
    with suppress(InvalidGitRepositoryError, NoSuchPathError):
        Repo(path)
        return True
    return False


def get_default_branch(repo: Repo) -> str:
    with suppress(GitCommandError):
        return repo.git.symbolic_ref("refs/remotes/origin/HEAD", short=True).replace("origin/", "")
    return "main"


def fetch_and_reset_to_default(repo: Repo, default_branch: str) -> None:
    """Fetch latest from remote and reset to default branch."""
    logger.info(f"Fetching origin and resetting to {default_branch}")
    repo.remotes.origin.fetch()
    if repo.head.is_detached or repo.active_branch.name != default_branch:
        repo.git.checkout(default_branch)
    repo.git.reset("--hard", f"origin/{default_branch}")


def clone_repo(url: str, dest: Path) -> Repo:
    logger.info(f"Cloning {url} to {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    return Repo.clone_from(_auth_url(url), str(dest))


def checkout_branch(repo: Repo, branch: str) -> None:
    current = repo.active_branch.name
    if current == branch:
        return
    logger.info(f"Checking out {branch}")
    try:
        repo.git.checkout(branch)
    except GitCommandError:
        repo.git.checkout("-b", branch)


def prepare_copy_branch(repo: Repo, default_branch: str, copy_branch: str, from_default: bool = False) -> None:
    """Prepare copy_branch for syncing.

    Args:
        from_default: If True, fetch origin and reset to origin/default_branch
                      before creating copy_branch. Use in CI for clean state.
                      If False, just switch to or create copy_branch from current HEAD.
    """
    if from_default:
        logger.info("Fetching origin")
        repo.git.fetch("origin")

        logger.info(f"Checking out {default_branch}")
        repo.git.checkout(default_branch)
        repo.git.reset("--hard", f"origin/{default_branch}")

        with suppress(GitCommandError):
            repo.git.branch("-D", copy_branch)
            logger.info(f"Deleted existing local branch: {copy_branch}")

        logger.info(f"Creating fresh branch: {copy_branch}")
        repo.git.checkout("-b", copy_branch)
    else:
        checkout_branch(repo, copy_branch)


def get_current_sha(repo: Repo) -> str:
    return repo.head.commit.hexsha


def get_commit_timestamp(repo: Repo) -> str:
    return repo.head.commit.committed_datetime.isoformat()


def get_remote_url(repo: Repo, remote_name: str = "origin") -> str:
    try:
        return repo.remote(remote_name).url
    except ValueError:
        return ""


def has_changes(repo: Repo) -> bool:
    return repo.is_dirty(submodules=False) or len(repo.untracked_files) > 0


def commit_changes(repo: Repo, message: str) -> None:
    repo.git.add("-A")
    if repo.is_dirty(submodules=False):
        _ensure_git_user(repo)
        repo.git.commit("-m", message)
        logger.info(f"Committed: {message}")


def stage_and_commit(repo: Repo, add_paths: list[str], message: str) -> bool:
    """Stage specified paths and commit if there are changes. Returns True if a commit was made."""
    include = [p for p in add_paths if not p.startswith("!")]
    exclude = [p[1:] for p in add_paths if p.startswith("!")]
    for path in include:
        repo.git.add(path)
    for path in exclude:
        repo.git.reset("HEAD", "--", path)
    if not repo.is_dirty(index=True, submodules=False):
        return False
    _ensure_git_user(repo)
    repo.git.commit("-m", message)
    logger.info(f"Committed: {message}")
    return True


def commit_paths(repo: Repo, paths: list[str], message: str) -> bool:
    """Commit only ``paths`` from the working tree, leaving other staged changes staged."""
    if not paths or not repo.git.status("--porcelain", "--", *paths).strip():
        return False
    _ensure_git_user(repo)
    repo.git.commit("-m", message, "--", *paths)
    logger.info(f"Committed: {message}")
    return True


def _ensure_git_user(repo: Repo) -> None:
    """Configure git user if not already set."""
    try:
        repo.config_reader().get_value("user", "name")
    except (NoOptionError, NoSectionError):
        repo.config_writer().set_value("user", "name", "path-sync[bot]").release()
        repo.config_writer().set_value("user", "email", "path-sync[bot]@users.noreply.github.com").release()


def remote_branch_has_same_content(repo: Repo, branch: str) -> bool:
    """Check if origin/{branch} has identical file content (tree) as local {branch}."""
    with suppress(GitCommandError):
        local_tree = repo.git.rev_parse(f"{branch}^{{tree}}")
        remote_tree = repo.git.rev_parse(f"origin/{branch}^{{tree}}")
        return local_tree == remote_tree
    return False


def push_branch(repo: Repo, branch: str, force: bool = True) -> bool:
    """Push branch to origin. Returns False if skipped (content unchanged on remote)."""
    if force and remote_branch_has_same_content(repo, branch):
        logger.info(f"Skipping push for {branch}: content unchanged on remote")
        return False
    logger.info(f"Pushing {branch}" + (" (force)" if force else ""))
    args = ["--force", "-u", "origin", branch] if force else ["-u", "origin", branch]
    repo.git.push(*args)
    return True


def _get_repo_full_name(repo_path: Path) -> str | None:
    """Get owner/repo from gh CLI."""
    cmd = [
        "gh",
        "repo",
        "view",
        "--json",
        "owner,name",
        "-q",
        '.owner.login + "/" + .name',
    ]
    result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        logger.warning(f"Failed to get repo info: {result.stderr}")
        return None
    return result.stdout.strip()


def _get_pr_number(repo_path: Path, branch: str) -> str | None:
    """Get PR number for a branch."""
    cmd = ["gh", "pr", "view", branch, "--json", "number", "-q", ".number"]
    result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        logger.warning(f"Failed to get PR number: {result.stderr}")
        return None
    return result.stdout.strip()


def update_pr_body(repo_path: Path, branch: str, body: str) -> bool:
    """Update PR body using REST API (only requires 'repo' scope, not 'read:org')."""
    repo_full = _get_repo_full_name(repo_path)
    if not repo_full:
        return False

    pr_number = _get_pr_number(repo_path, branch)
    if not pr_number:
        return False

    body = _truncate_body(body)
    cmd = [
        "gh",
        "api",
        "-X",
        "PATCH",
        f"repos/{repo_full}/pulls/{pr_number}",
        "-f",
        f"body={body}",
    ]
    result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        logger.warning(f"Failed to update PR body: {result.stderr}")
        return False
    pr_url = f"https://github.com/{repo_full}/pull/{pr_number}"
    logger.info(f"Updated PR body: {pr_url}")
    return True


def get_pr_body(repo_path: Path, branch: str) -> str | None:
    cmd = ["gh", "pr", "view", branch, "--json", "body,state", "-q", 'select(.state == "OPEN") | .body']
    result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        return None
    body = result.stdout.strip()
    return body or None


def has_open_pr(repo_path: Path, branch: str) -> bool:
    cmd = ["gh", "pr", "view", branch, "--json", "state", "-q", ".state"]
    result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        return False
    return result.stdout.strip() == "OPEN"


def close_pr(repo_path: Path, branch: str, comment: str) -> bool:
    cmd = ["gh", "pr", "close", branch, "-c", comment]
    result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        logger.warning(f"Failed to close PR for {branch}: {result.stderr}")
        return False
    logger.info(f"Closed PR for {branch}")
    return True


def create_or_update_pr(
    repo_path: Path,
    branch: str,
    title: str,
    body: str = "",
    labels: list[str] | None = None,
    reviewers: list[str] | None = None,
    assignees: list[str] | None = None,
) -> str:
    body = _truncate_body(body) if body else ""
    cmd = ["gh", "pr", "create", "--head", branch, "--title", title]
    cmd.extend(["--body", body])
    if labels:
        cmd.extend(["--label", ",".join(labels)])
    if reviewers:
        cmd.extend(["--reviewer", ",".join(reviewers)])
    if assignees:
        cmd.extend(["--assignee", ",".join(assignees)])

    result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        if "already exists" in result.stderr:
            logger.info("PR already exists, updating body")
            update_pr_body(repo_path, branch, body)
            return ""
        raise RuntimeError(f"Failed to create PR: {result.stderr}")
    pr_url = result.stdout.strip()
    logger.info(f"Created PR: {pr_url}")
    return pr_url


def file_has_git_changes(repo: Repo, file_path: Path, base_ref: str = "HEAD") -> bool:
    rel_path = str(file_path.relative_to(repo.working_dir))
    diff = repo.git.diff("--name-only", base_ref, "--", rel_path)
    return bool(diff.strip())


def get_changed_files(repo: Repo, base_ref: str = "HEAD") -> list[Path]:
    diff = repo.git.diff("--name-only", base_ref)
    if not diff.strip():
        return []
    repo_root = Path(repo.working_dir)
    return [repo_root / p for p in diff.strip().split("\n")]


def _translate_newlines(text: str) -> str:
    """Translate CRLF and CR to LF, as `Path.read_text` does, so git content matches working-tree content."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def get_file_content_at_ref(repo: Repo, file_path: Path, ref: str) -> str | None:
    rel_path = file_path.relative_to(repo.working_dir).as_posix()
    with suppress(GitCommandError):
        return _translate_newlines(repo.git.show(f"{ref}:{rel_path}", strip_newline_in_stdout=False))
    return None


def path_porcelain_status(repo: Repo, file_path: Path) -> str | None:
    rel_path = str(file_path.relative_to(repo.working_dir))
    status = repo.git.status("--porcelain", "--", rel_path).strip()
    return status or None


def path_is_dirty(repo: Repo, file_path: Path) -> bool:
    return path_porcelain_status(repo, file_path) is not None


def path_is_tracked_dirty(repo: Repo, file_path: Path) -> bool:
    if status := path_porcelain_status(repo, file_path):
        return status[:2] != "??"
    return False


def file_last_commit_unix(repo: Repo, file_path: Path) -> int | None:
    rel_path = str(file_path.relative_to(repo.working_dir))
    with suppress(GitCommandError):
        ts = repo.git.log("-1", "--format=%ct", "--", rel_path).strip()
        return int(ts) if ts else None
    return None


@dataclass(frozen=True)
class FileVersion:
    sha: str
    commit_unix: int
    path: str
    renamed_from: str | None = None


_COMMIT_HEADER_RE = re.compile(r"^COMMIT:(?P<sha>[0-9a-f]{40}):(?P<ct>\d+)$")


def walk_file_history(repo: Repo, rel_path: str) -> list[FileVersion]:
    """Walk one file's history newest first, following renames.

    ``git log --follow`` takes exactly one pathspec, so this works on one file at a time.
    ``-z`` keeps paths raw (no C-quoting), so non-ASCII and special characters resolve.
    Returns ``[]`` when the path has no history.
    """
    try:
        raw = repo.git.log("--follow", "--name-status", "-z", "--format=%x00COMMIT:%H:%ct", "--", rel_path)
    except GitCommandError:
        return []
    tokens = raw.split("\x00")
    versions: list[FileVersion] = []
    idx = 0
    while idx < len(tokens):
        if (header := _COMMIT_HEADER_RE.match(tokens[idx])) is None:
            idx += 1
            continue
        idx += 1
        path: str | None = None
        renamed_from: str | None = None
        while idx < len(tokens) and _COMMIT_HEADER_RE.match(tokens[idx]) is None:
            status = tokens[idx].strip()
            idx += 1
            if not status:
                continue
            code = status[:1]
            if code in {"A", "M", "T"}:
                path, renamed_from = tokens[idx], None
                idx += 1
            elif code in {"R", "C"}:
                renamed_from, path = tokens[idx], tokens[idx + 1]
                idx += 2
            elif code == "D":
                path, renamed_from = None, None
                idx += 1
        if path is not None:
            versions.append(
                FileVersion(sha=header["sha"], commit_unix=int(header["ct"]), path=path, renamed_from=renamed_from)
            )
    return versions


def file_content_at_commit(repo: Repo, sha: str, path: str) -> str | None:
    """Return the file content at ``sha:path``, or None when the path is missing or binary."""
    try:
        return _translate_newlines(repo.git.show(f"{sha}:{path}", strip_newline_in_stdout=False))
    except (GitCommandError, UnicodeDecodeError):
        return None
