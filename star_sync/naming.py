"""镜像仓库命名、归属识别与冲突决策。"""

from __future__ import annotations

# dataclass 表示命名决策；sha256 用于保存确定顺序的 Git 引用快照摘要。
from dataclasses import dataclass
from hashlib import sha256
from string import hexdigits

from .models import MirrorRecord, Repository


MIRROR_PREFIX = "MIRROR_"


@dataclass(frozen=True)
class NamingDecision:
    """描述已有镜像是否可复用，或新镜像应使用的名称。"""

    mirror: Repository | None
    name: str | None
    strategy: str | None
    conflict: str | None = None


def mirror_name(source_name: str) -> str:
    """将源仓库名转换为不超过 GitHub 限制的 MIRROR_ 前缀名称。"""
    # GitHub 仓库名最多 100 个字符，截断源名称时必须保留完整的管理前缀。
    available_source_length = 100 - len(MIRROR_PREFIX)
    return f"{MIRROR_PREFIX}{source_name[:available_source_length]}"


def mirror_description(source_full_name: str) -> str:
    """返回用于确认目标仓库属于本同步器的稳定描述标记。"""
    return f"Git mirror of {source_full_name}"


def legacy_mirror_description(source_full_name: str) -> str:
    """返回旧版描述，以便迁移已有合法镜像而不放宽归属校验。"""
    return f"Private Git mirror of {source_full_name}"


def rollover_name(canonical: str, phase: str, old_id: int) -> str:
    """使用旧仓库 ID 生成固定的暂存名或归档名，并保留 GitHub 长度限制。"""
    suffix = f"__{phase}_{old_id}"
    return f"{canonical[:100 - len(suffix)]}{suffix}"


def snapshot_digest(refs: dict[str, str]) -> str:
    """按引用名排序并编码对象 ID 与引用名，便于在改名后核验同一份快照。"""
    digest = sha256()
    # Git 引用名不允许制表符和换行，分隔字段时不会产生歧义。
    for ref, oid in sorted(refs.items()):
        digest.update(f"{oid}\t{ref}\n".encode("utf-8"))
    return digest.hexdigest()


def rollover_description(source: Repository, old_id: int, snapshot: str | None = None) -> str:
    """描述保存源 ID、前代 ID；精确验证完暂存内容后，再附加快照摘要。"""
    base = f"{mirror_description(source.full_name)}; star-sync source={source.repository_id} previous={old_id}"
    return base if snapshot is None else f"{base} snapshot={snapshot}"


def _rollover_marker(repository: Repository, source: Repository) -> tuple[int, str | None] | None:
    """仅接受精确匹配当前源的换代描述，区分未验证与已验证的候选库。"""
    prefix = rollover_description(source, 0).removesuffix("0")
    previous, separator, digest = repository.description.removeprefix(prefix).partition(" snapshot=")
    if not previous.isascii() or not previous.isdecimal() or len(previous) > 20:
        return None
    if separator and (len(digest) != 64 or any(char not in hexdigits[:16] for char in digest)):
        return None
    old_id = int(previous)
    snapshot = digest if separator else None
    if old_id <= 0 or old_id == repository.repository_id or repository.description != rollover_description(source, old_id, snapshot):
        return None
    return old_id, snapshot


def rollover_parent(repository: Repository, source: Repository) -> int | None:
    """返回换代标记中的前代仓库 ID，无有效标记则返回空值。"""
    marker = _rollover_marker(repository, source)
    return marker[0] if marker is not None else None


def rollover_snapshot(repository: Repository, source: Repository) -> str | None:
    """返回已验证的暂存摘要，不把只有身份标记的候选仓当成已验证。"""
    marker = _rollover_marker(repository, source)
    return marker[1] if marker is not None else None


def managed_for_source(repository: Repository, source: Repository) -> bool:
    """判断标准描述、旧描述或换代描述是否精确声明其镜像归属。"""
    return repository.description in {
        mirror_description(source.full_name),
        legacy_mirror_description(source.full_name),
    } or rollover_parent(repository, source) is not None


def foreign_mirror_binding(
    source: Repository, owned_repositories: list[Repository], records: dict[int, MirrorRecord],
) -> str | None:
    """阻止同名重建的源借旧描述接管另一个不可变源 ID 的镜像。"""
    bound_ids = set()
    for source_id, record in records.items():
        if source_id != source.repository_id:
            bound_ids.add(record.mirror_repository_id)
            bound_ids.update(item.get("repository_id") for item in record.archived_mirrors)
    canonical = mirror_name(source.name).casefold()
    for repo in owned_repositories:
        if repo.repository_id in bound_ids and (repo.name.casefold() == canonical or managed_for_source(repo, source)):
            return f"mirror {repo.full_name} is already bound to another source repository ID"
    return None


def choose_mirror(
    source: Repository,
    owned_repositories: list[Repository],
    records: dict[int, MirrorRecord],
) -> NamingDecision:
    """解析可写目标；历史归档和暂存镜像永远不参与普通同步。"""
    by_id = {repository.repository_id: repository for repository in owned_repositories}
    by_name = {repository.name.casefold(): repository for repository in owned_repositories}
    record = records.get(source.repository_id)
    desired_name = mirror_name(source.name)
    occupied = by_name.get(desired_name.casefold())

    # 已完成的索引绑定可直接用；滞后或不存在的索引必须由归档前代证明接管已完成。
    if occupied and not occupied.archived and (parent_id := rollover_parent(occupied, source)) is not None:
        if record and occupied.repository_id == record.mirror_repository_id:
            return NamingDecision(occupied, None, "prefix", None)
        predecessor = by_id.get(parent_id)
        if (predecessor and predecessor.archived and managed_for_source(predecessor, source)
                and predecessor.name.casefold() == rollover_name(desired_name, "archive", parent_id).casefold()
                and rollover_snapshot(occupied, source) is not None):
            return NamingDecision(occupied, None, "prefix", None)
        return NamingDecision(None, None, None, "mirror rollover needs recovery before synchronization")

    # 优先校验索引绑定的不可变 ID；非受管、归档或换代中的目标不允许普通强推。
    if record and record.mirror_repository_id in by_id:
        mirror = by_id[record.mirror_repository_id]
        if not managed_for_source(mirror, source):
            return NamingDecision(None, None, None, "indexed repository is unmanaged for this source")
        if mirror.archived or mirror.name.casefold() == rollover_name(desired_name, "archive", mirror.repository_id).casefold():
            return NamingDecision(None, None, None, "indexed mirror is archived or awaits rollover recovery")
        if rollover_parent(mirror, source) is not None:
            return NamingDecision(None, None, None, "indexed replacement is not at the canonical name")
        return NamingDecision(mirror, None, record.name_strategy or "prefix", None)

    # 索引可能晚于新仓库创建；仅复用精确匹配的非归档、非暂存仓库。
    described_mirrors = [
        repository for repository in owned_repositories
        if not repository.archived and repository.description in {
            mirror_description(source.full_name), legacy_mirror_description(source.full_name),
        } and repository.name.casefold() != rollover_name(desired_name, "archive", repository.repository_id).casefold()
    ]
    if described_mirrors:
        if len(described_mirrors) != 1:
            return NamingDecision(None, None, None, "multiple writable repositories claim this source")
        return NamingDecision(described_mirrors[0], None, record.name_strategy if record else "prefix", None)

    if occupied is not None:
        return NamingDecision(None, None, None, f"mirror name {occupied.full_name} is occupied by another repository")
    # 改名中断时为旧源保留标准名，不让另一个同名 Star 抢占切换中的名称。
    if any(not repo.archived and repo.name.casefold() == rollover_name(desired_name, "archive", repo.repository_id).casefold()
           for repo in owned_repositories):
        return NamingDecision(None, None, None, "mirror name is reserved by an unfinished rollover")
    if any(rollover_parent(repo, source) is not None for repo in owned_repositories):
        return NamingDecision(None, None, None, "existing rollover requires recovery; refusing to create another mirror")
    return NamingDecision(None, desired_name, "prefix", None)
