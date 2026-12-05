"""Configuration and domain records for the Star mirror synchronizer."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DeletionGuardConfig:
    """Define the file-deletion thresholds that block an existing mirror update."""

    enabled: bool = True
    max_deleted_files: int = 100
    max_deleted_ratio: float = 0.2
    fail_workflow: bool = False


@dataclass(frozen=True)
class SyncConfig:
    """Hold runtime configuration loaded from the control repository."""

    deletion_guard: DeletionGuardConfig = field(default_factory=DeletionGuardConfig)
    schedule: str = "0 18 * * *"
    git_command_timeout_seconds: int = 600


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
        }


@dataclass(frozen=True)
class DeletionReport:
    """Describe the file deletion change detected for one mirror update."""

    deleted_files: int
    old_files: int
    deleted_ratio: float
    affected_refs: tuple[str, ...]

    @property
    def guarded(self) -> bool:
        """Return whether this report contains any deletion to evaluate."""
        return self.deleted_files > 0


@dataclass(frozen=True)
class SyncResult:
    """Describe the outcome of processing one source repository."""

    source_full_name: str
    mirror_full_name: str | None
    status: str
    message: str = ""
    warning: str | None = None


def load_config(path: str) -> SyncConfig:
    """Load synchronization settings from a JSON configuration file."""
    import json
    from pathlib import Path

    config_path = Path(path)
    if not config_path.exists():
        return SyncConfig()
    payload = json.loads(config_path.read_text(encoding="utf-8-sig"))
    guard = payload.get("deletion_guard") or {}
    return SyncConfig(
        deletion_guard=DeletionGuardConfig(
            enabled=bool(guard.get("enabled", True)),
            max_deleted_files=int(guard.get("max_deleted_files", 100)),
            max_deleted_ratio=float(guard.get("max_deleted_ratio", 0.2)),
            fail_workflow=bool(guard.get("fail_workflow", False)),
        ),
        schedule=str(payload.get("schedule") or "0 18 * * *"),
        git_command_timeout_seconds=int(payload.get("git_command_timeout_seconds", 600)),
    )
