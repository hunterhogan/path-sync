from __future__ import annotations

import fnmatch
import glob as glob_mod
import re
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, NamedTuple, get_args

from pydantic import BaseModel, Field, model_validator
from pydantic.fields import FieldInfo

LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"

DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
    }
)


def _default_exclude_dirs() -> set[str]:
    return set(DEFAULT_EXCLUDE_DIRS)


class MergeMethod(StrEnum):
    SQUASH = "squash"
    MERGE = "merge"
    REBASE = "rebase"


def _null_means_default(field: FieldInfo | None) -> bool:
    return field is not None and not field.is_required() and type(None) not in get_args(field.annotation)


class NullAsDefaultBase(BaseModel):
    """A YAML key with no value is null: treat it as absent when the field has a default and does not accept None."""

    @model_validator(mode="before")
    @classmethod
    def _drop_null_for_default_fields(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        return {k: v for k, v in data.items() if v is not None or not _null_means_default(cls.model_fields.get(k))}


class AutoMergeConfig(NullAsDefaultBase):
    method: MergeMethod = MergeMethod.MERGE
    delete_branch: bool = True
    poll_interval_seconds: int = 30
    timeout_seconds: int = 900


class SyncMode(StrEnum):
    SYNC = "sync"
    REPLACE = "replace"
    SCAFFOLD = "scaffold"


class OnFailStrategy(StrEnum):
    SKIP = "skip"
    FAIL = "fail"
    WARN = "warn"


class CommitConfig(NullAsDefaultBase):
    message: str
    add_paths: list[str] = Field(default_factory=lambda: ["."])


class VerifyStep(NullAsDefaultBase):
    run: str
    commit: CommitConfig | None = None
    on_fail: OnFailStrategy | None = None


class VerifyConfig(NullAsDefaultBase):
    on_fail: OnFailStrategy = OnFailStrategy.WARN
    steps: list[VerifyStep] = Field(default_factory=list)


class PathMapping(NullAsDefaultBase):
    src_path: str
    dest_path: str = ""
    sync_mode: SyncMode = SyncMode.SYNC
    exclude_dirs: set[str] = Field(default_factory=_default_exclude_dirs)
    exclude_file_patterns: set[str] = Field(default_factory=set)
    wrap: bool | None = None

    def should_wrap(self, config_default: bool) -> bool:
        return self.wrap if self.wrap is not None else config_default

    def resolved_dest_path(self) -> str:
        return self.dest_path or self.src_path

    def is_excluded(self, path: Path) -> bool:
        if self.exclude_dirs & set(path.parts):
            return True
        return any(fnmatch.fnmatch(path.name, pat) for pat in self.exclude_file_patterns)

    def expand_dest_paths(self, repo_root: Path) -> list[Path]:
        dest_path = self.resolved_dest_path()
        pattern = repo_root / dest_path

        if "*" in dest_path:
            return [Path(p) for p in glob_mod.glob(str(pattern), recursive=True)]
        if pattern.is_dir():
            return [p for p in pattern.rglob("*") if p.is_file()]
        if pattern.exists():
            return [pattern]
        return []


HEADER_TEMPLATE = "path-sync copy -n {config_name}"

SYNC_METADATA_PATTERN = re.compile(r"<!-- path-sync: sha=(?P<sha>[0-9a-f]+) ts=(?P<ts>[^\s]+) -->")


class SyncMetadata(NamedTuple):
    sha: str
    ts: str


def parse_sync_metadata(body: str) -> SyncMetadata | None:
    if match := SYNC_METADATA_PATTERN.search(body):
        return SyncMetadata(sha=match["sha"], ts=match["ts"])
    return None


def _parse_ts(ts: str) -> datetime | None:
    """Parse an ISO-8601 timestamp, assuming UTC when it has no offset. None if unparsable."""
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def pr_already_synced(pr_body: str | None, commit_ts: str) -> SyncMetadata | None:
    """Return metadata if pr_body was synced from a source commit >= commit_ts.

    Timestamps are compared as instants, because their UTC offsets can differ.
    A timestamp without an offset is read as UTC. An unparsable one counts as not synced.
    """
    if not pr_body:
        return None
    metadata = parse_sync_metadata(pr_body)
    if not metadata:
        return None
    synced_ts = _parse_ts(metadata.ts)
    current_ts = _parse_ts(commit_ts)
    if synced_ts and current_ts and synced_ts >= current_ts:
        return metadata
    return None


class HeaderConfig(NullAsDefaultBase):
    comment_prefixes: dict[str, str] = Field(default_factory=dict)
    comment_suffixes: dict[str, str] = Field(default_factory=dict)


DEFAULT_BODY_TEMPLATE = """\
<!-- path-sync: sha={src_sha_short} ts={src_commit_ts} -->
Synced from [{src_repo_name}]({src_repo_url}) @ `{src_sha_short}` ({src_commit_ts})

<details>
<summary>Sync Log</summary>

```
{sync_log}
```

</details>
"""


class PRFieldsBase(NullAsDefaultBase):
    """Common PR fields shared by copy and dep-update commands."""

    labels: list[str] = Field(default_factory=list)
    reviewers: list[str] = Field(default_factory=list)
    assignees: list[str] = Field(default_factory=list)


class PRDefaults(PRFieldsBase):
    title: str = "chore: sync {name} files"
    body_template: str = DEFAULT_BODY_TEMPLATE
    body_suffix: str = ""

    def format_body(
        self,
        src_repo_url: str,
        src_sha: str,
        sync_log: str,
        dest_name: str,
        src_commit_ts: str = "",
    ) -> str:
        src_repo_name = src_repo_url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        body = self.body_template.format(
            src_repo_url=src_repo_url,
            src_repo_name=src_repo_name,
            src_sha=src_sha,
            src_sha_short=src_sha[:8],
            sync_log=sync_log,
            dest_name=dest_name,
            src_commit_ts=src_commit_ts,
        )
        if self.body_suffix:
            body = f"{body}\n---\n{self.body_suffix}"
        return body


class Destination(NullAsDefaultBase):
    name: str
    repo_url: str = ""
    dest_path_relative: str
    copy_branch: str = ""
    default_branch: str = "main"
    skip_sections: dict[str, list[str]] = Field(default_factory=dict)
    skip_file_patterns: set[str] = Field(default_factory=set)
    include_groups: list[str] = Field(default_factory=list)
    verify: VerifyConfig | None = None

    def resolved_copy_branch(self, config_name: str) -> str:
        return self.copy_branch or f"sync/{config_name}"

    def is_skipped(self, dest_key: str) -> bool:
        return any(fnmatch.fnmatch(dest_key, pat) for pat in self.skip_file_patterns)

    def resolve_verify(self, fallback: VerifyConfig | None) -> VerifyConfig:
        return self.verify if self.verify is not None else (fallback or VerifyConfig())


class SrcConfig(NullAsDefaultBase):
    CONFIG_EXT: ClassVar[str] = ".src.yaml"

    name: str
    git_remote: str = "origin"
    src_repo_url: str = ""
    schedule: str = "0 6 * * *"
    header_config: HeaderConfig = Field(default_factory=HeaderConfig)
    pr_defaults: PRDefaults = Field(default_factory=PRDefaults)
    paths: list[PathMapping] = Field(default_factory=list)
    path_groups: dict[str, list[PathMapping]] = Field(default_factory=dict)
    destinations: list[Destination] = Field(default_factory=list)
    verify: VerifyConfig | None = None
    wrap_synced_files: bool = False
    auto_merge: AutoMergeConfig | None = None
    keep_pr_on_no_changes: bool = False
    force_resync: bool = False

    @model_validator(mode="after")
    def _validate_include_groups(self) -> SrcConfig:
        for dest in self.destinations:
            seen: set[str] = set()
            for group in dest.include_groups:
                if group not in self.path_groups:
                    raise ValueError(f"Destination {dest.name!r} references unknown path_group {group!r}")
                if group in seen:
                    raise ValueError(f"Destination {dest.name!r} has duplicate include_group {group!r}")
                seen.add(group)
        return self

    def resolve_paths(self, dest: Destination) -> list[PathMapping]:
        extra = [m for g in dest.include_groups for m in self.path_groups[g]]
        return self.paths + extra if extra else self.paths

    def find_destination(self, name: str) -> Destination:
        for dest in self.destinations:
            if dest.name == name:
                return dest
        available = ", ".join(dest.name for dest in self.destinations)
        raise ValueError(f"Destination not found: {name} (available: {available})")


def resolve_config_path(repo_root: Path, name: str) -> Path:
    return repo_root / ".github" / f"{name}{SrcConfig.CONFIG_EXT}"


def find_repo_root(start_path: Path) -> Path:
    current = start_path.resolve()
    while current != current.parent:
        if (current / ".git").exists():
            return current
        current = current.parent
    raise ValueError(f"No git repository found from {start_path}")
