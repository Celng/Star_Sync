"""Configuration and domain records for the Star mirror synchronizer."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import json


@dataclass(frozen=True)
class DeletionGuardConfig:
    """Define the file-deletion thresholds that block an existing mirror update."""

    enabled: bool = True
    max_deleted_files: int = 100
    max_deleted_ratio: float = 0.2
    fail_workflow: bool = False


@dataclass(frozen=True)
class TimeFilter:
    """Represent the supported before, after, between, and unrestricted time filters."""

    mode: str = "all"
    field: str = "updated_at"
    at: str | None = None
    from_time: str | None = None
    to: str | None = None

    def matches(self, payload: dict[str, Any]) -> bool:
        """Return whether one GitHub object falls inside this filter's time range."""
        if self.mode == "all":
            return True
        value = payload.get(self.field)
        if not value:
            return False
        object_time = _parse_timestamp(str(value))
        if self.mode in {"before", "after"}:
            if not self.at:
                return False
            boundary = _parse_timestamp(self.at)
            return object_time < boundary if self.mode == "before" else object_time > boundary
        if self.mode == "between":
            if not self.from_time or not self.to:
                return False
            return _parse_timestamp(self.from_time) <= object_time <= _parse_timestamp(self.to)
        raise ValueError(f"unsupported time filter mode: {self.mode}")

    def summary(self) -> str:
        """Return a safe compact representation for logs and the control index."""
        if self.mode == "all":
            return f"{self.field}:all"
        if self.mode in {"before", "after"}:
            return f"{self.field}:{self.mode}:{self.at}"
        return f"{self.field}:between:{self.from_time}/{self.to}"


@dataclass(frozen=True)
class GitConfig:
    """Define which branches, history, tags, and Git references are copied."""

    mode: str = "branch_latest"
    branches: str | tuple[str, ...] = "default"
    depth: int | str = 1
    tags: str | tuple[str, ...] = "none"
    pr_refs: str = "none"
    submodules: str = "none"


@dataclass(frozen=True)
class PullRequestConfig:
    """Define Pull Request object, comment, and review migration switches."""

    enabled: bool = False
    time: TimeFilter = field(default_factory=TimeFilter)
    comments_enabled: bool = False
    comments_time: TimeFilter = field(default_factory=TimeFilter)
    reviews_enabled: bool = False
    reviews_time: TimeFilter = field(default_factory=TimeFilter)


@dataclass(frozen=True)
class IssueConfig:
    """Define Issue and Issue comment migration switches and filters."""

    enabled: bool = False
    states: str = "all"
    time: TimeFilter = field(default_factory=TimeFilter)
    comments_enabled: bool = False
    comments_time: TimeFilter = field(default_factory=TimeFilter)


@dataclass(frozen=True)
class WikiConfig:
    """Define Wiki history migration and its independent time filter."""

    enabled: bool = False
    time: TimeFilter = field(default_factory=TimeFilter)
    history: str = "revisions"


@dataclass(frozen=True)
class ReleaseConfig:
    """Define Release migration, time filtering, and optional asset copying."""

    enabled: bool = False
    time: TimeFilter = field(default_factory=TimeFilter)
    assets: str = "none"


@dataclass(frozen=True)
class PlatformConfig:
    """Group all GitHub platform object migration settings."""

    pull_requests: PullRequestConfig = field(default_factory=PullRequestConfig)
    issues: IssueConfig = field(default_factory=IssueConfig)
    wiki: WikiConfig = field(default_factory=WikiConfig)
    releases: ReleaseConfig = field(default_factory=ReleaseConfig)


@dataclass(frozen=True)
class RepositoryConfig:
    """Define the visibility used when a new mirror repository is created."""

    visibility: str = "private"


@dataclass(frozen=True)
class ActionsConfig:
    """Define whether Actions are disabled on mirror repositories before push."""

    disabled: bool = True


@dataclass(frozen=True)
class SyncConfig:
    """Hold runtime configuration loaded from the control repository."""

    deletion_guard: DeletionGuardConfig = field(default_factory=DeletionGuardConfig)
    schedule: str = "0 18 * * *"
    git_command_timeout_seconds: int = 1800
    repository: RepositoryConfig = field(default_factory=RepositoryConfig)
    actions: ActionsConfig = field(default_factory=ActionsConfig)
    git: GitConfig = field(default_factory=GitConfig)
    platform: PlatformConfig = field(default_factory=PlatformConfig)


@dataclass(frozen=True)
class Repository:
    """Represent the GitHub repository fields required by synchronization."""

    repository_id: int
    full_name: str
    name: str
    owner: str
    clone_url: str
    html_url: str
    default_branch: str
    private: bool
    description: str = ""
    # 归档库只读，目标解析阶段须显式排除；上游归档状态不等同于不可读。
    archived: bool = False

    @classmethod
    def from_api(cls, payload: dict[str, Any]) -> "Repository":
        """Create a repository record from a GitHub REST API response."""
        owner = payload.get("owner") or {}
        return cls(
            repository_id=int(payload["id"]),
            full_name=str(payload["full_name"]),
            name=str(payload["name"]),
            owner=str(owner.get("login") or payload["full_name"].split("/", 1)[0]),
            clone_url=str(payload.get("clone_url") or ""),
            html_url=str(payload.get("html_url") or ""),
            default_branch=str(payload.get("default_branch") or "main"),
            private=bool(payload.get("private", False)),
            description=str(payload.get("description") or ""),
            archived=bool(payload.get("archived", False)),
        )


@dataclass
class MirrorRecord:
    """Persist the relationship between one source repository and its mirror."""

    source_repository_id: int
    source_full_name: str
    source_url: str
    source_default_branch: str
    mirror_repository_id: int | None = None
    mirror_full_name: str | None = None
    name_strategy: str = "plain"
    first_linked_at: str | None = None
    last_seen_starred_at: str | None = None
    last_synced_at: str | None = None
    last_source_refs: dict[str, str] = field(default_factory=dict)
    last_source_head: str | None = None
    status: str = "starred"
    last_warning: str | None = None
    last_error: str | None = None
    platform_objects: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 列表仅保存历史镜像的仓库 ID 和完整路径，当前绑定仍由 mirror_repository_id 管理。
    archived_mirrors: list[dict[str, Any]] = field(default_factory=list)
    # 以归档仓库 ID 为键保存归档时验证的源路径，不能从改写后的描述反推并覆盖。
    archived_source_paths: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MirrorRecord":
        """Create a mirror record while tolerating fields from older indexes."""
        return cls(
            source_repository_id=int(payload["source_repository_id"]),
            source_full_name=str(payload.get("source_full_name") or ""),
            source_url=str(payload.get("source_url") or ""),
            source_default_branch=str(payload.get("source_default_branch") or "main"),
            mirror_repository_id=(
                int(payload["mirror_repository_id"])
                if payload.get("mirror_repository_id") is not None
                else None
            ),
            mirror_full_name=payload.get("mirror_full_name"),
            name_strategy=str(payload.get("name_strategy") or "plain"),
            first_linked_at=payload.get("first_linked_at"),
            last_seen_starred_at=payload.get("last_seen_starred_at"),
            last_synced_at=payload.get("last_synced_at"),
            last_source_refs=dict(payload.get("last_source_refs") or {}),
            last_source_head=payload.get("last_source_head"),
            status=str(payload.get("status") or "starred"),
            last_warning=payload.get("last_warning"),
            last_error=payload.get("last_error"),
            platform_objects=dict(payload.get("platform_objects") or {}),
            archived_mirrors=list(payload.get("archived_mirrors") or []),
            archived_source_paths=dict(payload.get("archived_source_paths") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize the mirror record into the stable index representation."""
        return {
            "source_repository_id": self.source_repository_id,
            "source_full_name": self.source_full_name,
            "source_url": self.source_url,
            "source_default_branch": self.source_default_branch,
            "mirror_repository_id": self.mirror_repository_id,
            "mirror_full_name": self.mirror_full_name,
            "name_strategy": self.name_strategy,
            "first_linked_at": self.first_linked_at,
            "last_seen_starred_at": self.last_seen_starred_at,
            "last_synced_at": self.last_synced_at,
            "last_source_refs": self.last_source_refs,
            "last_source_head": self.last_source_head,
            "status": self.status,
            "last_warning": self.last_warning,
            "last_error": self.last_error,
            "platform_objects": self.platform_objects,
            **({"archived_mirrors": self.archived_mirrors} if self.archived_mirrors else {}),
            **({"archived_source_paths": self.archived_source_paths} if self.archived_source_paths else {}),
        }


@dataclass(frozen=True)
class DeletionReport:
    """Describe the file deletion change detected for one mirror update."""

    deleted_files: int
    old_files: int
    deleted_ratio: float
    affected_refs: tuple[str, ...]
    # 不再由上游提供的受管分支或标签；引用的整条删除独立于文件数量阈值。
    deleted_refs: tuple[str, ...] = ()

    @property
    def guarded(self) -> bool:
        """判断报告中是否有待保护策略评估的文件或引用删除。"""
        return self.deleted_files > 0 or bool(self.deleted_refs)


@dataclass(frozen=True)
class SyncResult:
    """Describe the outcome of processing one source repository."""

    source_full_name: str
    mirror_full_name: str | None
    status: str
    message: str = ""
    warning: str | None = None


def _parse_timestamp(value: str) -> datetime:
    """Parse GitHub's ISO-8601 timestamps into timezone-aware UTC values."""
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _time_filter(payload: dict[str, Any] | None, default_field: str = "updated_at") -> TimeFilter:
    """Build a time filter from JSON while accepting missing legacy configuration."""
    data = payload or {}
    return TimeFilter(
        mode=str(data.get("mode") or "all"),
        field=str(data.get("field") or default_field),
        at=data.get("at"),
        from_time=data.get("from"),
        to=data.get("to"),
    )


def _branch_value(value: Any, default: str) -> str | tuple[str, ...]:
    """Normalize a branch or tag selector into a scalar or immutable name tuple."""
    if isinstance(value, list):
        return tuple(str(item) for item in value)
    return str(value or default)


def load_config(path: str, overrides: dict[str, str] | None = None) -> SyncConfig:
    """Load JSON configuration and apply optional one-run Workflow overrides."""
    config_path = Path(path)
    payload = json.loads(config_path.read_text(encoding="utf-8-sig")) if config_path.exists() else {}
    guard = payload.get("deletion_guard") or {}
    repository_data = payload.get("repository") or {}
    actions_data = payload.get("actions") or {}
    git_data = payload.get("git") or {}
    platform = payload.get("platform") or {}
    pull_data = platform.get("pull_requests") or {}
    issue_data = platform.get("issues") or {}
    issue_comments = platform.get("issue_comments") or {}
    wiki_data = platform.get("wiki") or {}
    release_data = platform.get("releases") or {}
    visibility = str(repository_data.get("visibility") or "private").lower()
    if visibility not in {"private", "public"}:
        raise ValueError("repository.visibility must be private or public")
    config = SyncConfig(
        deletion_guard=DeletionGuardConfig(
            enabled=bool(guard.get("enabled", True)),
            max_deleted_files=int(guard.get("max_deleted_files", 100)),
            max_deleted_ratio=float(guard.get("max_deleted_ratio", 0.2)),
            fail_workflow=bool(guard.get("fail_workflow", False)),
        ),
        schedule=str(payload.get("schedule") or "0 18 * * *"),
        git_command_timeout_seconds=int(payload.get("git_command_timeout_seconds", 1800)),
        repository=RepositoryConfig(visibility=visibility),
        actions=ActionsConfig(disabled=bool(actions_data.get("disabled", True))),
        git=GitConfig(
            mode=str(git_data.get("mode") or "branch_latest"),
            branches=_branch_value(git_data.get("branches"), "default"),
            depth=git_data.get("depth", 1),
            tags=_branch_value(git_data.get("tags"), "none"),
            pr_refs=str(git_data.get("pr_refs") or "none"),
            submodules=str(git_data.get("submodules") or "none"),
        ),
        platform=PlatformConfig(
            pull_requests=PullRequestConfig(
                enabled=bool(pull_data.get("enabled", False)),
                time=_time_filter(pull_data.get("time")),
                comments_enabled=bool((pull_data.get("comments") or {}).get("enabled", False)),
                comments_time=_time_filter((pull_data.get("comments") or {}).get("time")),
                reviews_enabled=bool((pull_data.get("reviews") or {}).get("enabled", False)),
                reviews_time=_time_filter((pull_data.get("reviews") or {}).get("time")),
            ),
            issues=IssueConfig(
                enabled=bool(issue_data.get("enabled", False)),
                states=str(issue_data.get("states") or "all"),
                time=_time_filter(issue_data.get("time")),
                comments_enabled=bool(issue_comments.get("enabled", False)),
                comments_time=_time_filter(issue_comments.get("time")),
            ),
            wiki=WikiConfig(
                enabled=bool(wiki_data.get("enabled", False)),
                time=_time_filter(wiki_data.get("time"), "updated_at"),
                history=str(wiki_data.get("history") or "revisions"),
            ),
            releases=ReleaseConfig(
                enabled=bool(release_data.get("enabled", False)),
                time=_time_filter(release_data.get("time"), "published_at"),
                assets=str(release_data.get("assets") or "none"),
            ),
        ),
    )
    return apply_overrides(config, overrides or {})


def apply_overrides(config: SyncConfig, overrides: dict[str, str]) -> SyncConfig:
    """Return a copy of configuration with non-empty one-run Workflow inputs applied."""
    if not overrides:
        return config

    def override_bool(current: bool, key: str) -> bool:
        """Convert a dispatch boolean while preserving config when no value was supplied."""
        value = overrides.get(key)
        return current if value in {None, "", "config"} else value.lower() == "true"

    # The dispatch form uses "config" as a sentinel meaning that this run keeps the persisted value.
    # Treating the sentinel as a numeric depth would raise before synchronization starts.
    depth: int | str = config.git.depth
    depth_value = overrides.get("git_depth")
    if depth_value not in {None, "", "config"}:
        depth = depth_value if depth_value == "full" else int(depth_value)

    # The visibility and Actions inputs are one-run controls and never write back to JSON.
    visibility_value = overrides.get("repository_visibility")
    visibility = config.repository.visibility if visibility_value in {None, "", "config"} else visibility_value.lower()
    if visibility not in {"private", "public"}:
        raise ValueError("repository_visibility must be private or public")
    repository = RepositoryConfig(visibility=visibility)
    actions = ActionsConfig(disabled=override_bool(config.actions.disabled, "actions_disabled"))

    # Mode and branch scope use the same sentinel semantics as depth.
    mode_value = overrides.get("git_mode")
    branches_value = overrides.get("git_branches")
    git = GitConfig(
        mode=config.git.mode if mode_value in {None, "", "config"} else mode_value,
        branches=config.git.branches if branches_value in {None, "", "config"} else branches_value,
        depth=depth,
        tags=config.git.tags,
        pr_refs=config.git.pr_refs,
        submodules=config.git.submodules,
    )
    def override_time(current: TimeFilter) -> TimeFilter:
        """Apply optional global dispatch time inputs while preserving per-object fields."""
        mode_value = overrides.get("time_mode")
        field_value = overrides.get("time_field")
        mode = current.mode if mode_value in {None, "", "config"} else mode_value
        field = current.field if field_value in {None, "", "config"} else field_value
        at = overrides.get("time_at") or current.at
        from_time = overrides.get("time_from") or current.from_time
        to = overrides.get("time_to") or current.to
        return TimeFilter(mode=mode, field=field, at=at, from_time=from_time, to=to)

    platform = PlatformConfig(
        pull_requests=PullRequestConfig(
            enabled=override_bool(config.platform.pull_requests.enabled, "pull_requests"),
            time=override_time(config.platform.pull_requests.time),
            comments_enabled=config.platform.pull_requests.comments_enabled,
            comments_time=override_time(config.platform.pull_requests.comments_time),
            reviews_enabled=config.platform.pull_requests.reviews_enabled,
            reviews_time=override_time(config.platform.pull_requests.reviews_time),
        ),
        issues=IssueConfig(
            enabled=override_bool(config.platform.issues.enabled, "issues"),
            states=config.platform.issues.states,
            time=override_time(config.platform.issues.time),
            comments_enabled=override_bool(config.platform.issues.comments_enabled, "issue_comments"),
            comments_time=override_time(config.platform.issues.comments_time),
        ),
        wiki=WikiConfig(
            enabled=override_bool(config.platform.wiki.enabled, "wiki"),
            time=override_time(config.platform.wiki.time),
            history=config.platform.wiki.history,
        ),
        releases=ReleaseConfig(
            enabled=override_bool(config.platform.releases.enabled, "releases"),
            time=override_time(config.platform.releases.time),
            assets=config.platform.releases.assets,
        ),
    )
    return SyncConfig(
        deletion_guard=config.deletion_guard,
        schedule=config.schedule,
        git_command_timeout_seconds=config.git_command_timeout_seconds,
        repository=repository,
        actions=actions,
        git=git,
        platform=platform,
    )
