"""Mirror repository naming and collision decisions."""

from __future__ import annotations

from dataclasses import dataclass

from .models import MirrorRecord, Repository


@dataclass(frozen=True)
class NamingDecision:
    """Describe whether an existing mirror can be reused or a name can be created."""

    mirror: Repository | None
    name: str | None
    strategy: str | None
    conflict: str | None = None


def _mirror_name(prefix: str) -> str:
    """Build a GitHub repository name within 100 characters while preserving `_mirror`."""
    suffix = "_mirror"
    available_prefix_length = 100 - len(suffix)
    return f"{prefix[:available_prefix_length]}{suffix}"


def choose_mirror(
    source: Repository,
    owned_repositories: list[Repository],
    records: dict[int, MirrorRecord],
) -> NamingDecision:
    """Resolve an existing tool mirror or a safe new name for one source repository."""
    by_id = {repository.repository_id: repository for repository in owned_repositories}
    record = records.get(source.repository_id)
    if record and record.mirror_repository_id in by_id:
        mirror = by_id[record.mirror_repository_id]
        if record.mirror_full_name and mirror.full_name != record.mirror_full_name:
            return NamingDecision(None, None, None, "indexed mirror full name does not match GitHub")
        return NamingDecision(mirror, None, record.name_strategy, None)

    # A previous run can create the GitHub repository before its control-index commit is saved.
    # Matching the creation description lets the next run reuse that repository instead of creating a second mirror.
    mirror_description = f"Private Git mirror of {source.full_name}"
    described_mirrors = [
        repository
        for repository in owned_repositories
        if repository.description == mirror_description
    ]
    if described_mirrors:
        mirror = sorted(described_mirrors, key=lambda repository: repository.repository_id)[0]
        return NamingDecision(mirror, None, record.name_strategy if record else "discovered", None)

    reserved_by_other_record = {
        record.mirror_repository_id
        for repository_id, record in records.items()
        if repository_id != source.repository_id and record.mirror_repository_id is not None
    }
    by_name = {repository.name.casefold(): repository for repository in owned_repositories}
    plain_name = _mirror_name(source.name)
    if record and record.mirror_full_name:
        recorded_name = record.mirror_full_name.rsplit("/", 1)[-1]
        recorded_mirror = by_name.get(recorded_name.casefold())
        if recorded_mirror:
            return NamingDecision(recorded_mirror, None, record.name_strategy, None)
        return NamingDecision(None, recorded_name, record.name_strategy, None)
    if plain_name.casefold() not in by_name and record and record.mirror_repository_id is None and not record.mirror_full_name:
        return NamingDecision(None, plain_name, "plain", None)
    if plain_name.casefold() in by_name:
        existing = by_name[plain_name.casefold()]
        if existing.repository_id not in reserved_by_other_record and record and record.mirror_repository_id == existing.repository_id:
            return NamingDecision(existing, None, record.name_strategy, None)

    owner_prefix_name = _mirror_name(f"{source.owner}_{source.name}")
    if owner_prefix_name.casefold() not in by_name:
        return NamingDecision(None, owner_prefix_name, "owner_prefixed", None)
    return NamingDecision(None, None, None, "both mirror names are already occupied")
