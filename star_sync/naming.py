"""镜像仓库命名、归属识别与冲突决策。"""

from __future__ import annotations

# dataclass 表示命名决策；sha256 用于保存确定顺序的 Git 引用快照摘要。
from dataclasses import dataclass, replace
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


def mirror_name(source_name: str, owner: str | None = None, *, archive_id: int | None = None) -> str:
    """只截断短名，保留前缀、归档 ID 以及可选的所有者后缀。"""
    archive = f"__archive_{archive_id}" if archive_id is not None else ""
    suffix = f"_{owner}" if owner is not None else ""
    available_source_length = 100 - len(MIRROR_PREFIX) - len(archive) - len(suffix)
    if available_source_length < 1:
        raise RuntimeError("mirror name has no room for the source name")
    return f"{MIRROR_PREFIX}{source_name[:available_source_length]}{archive}{suffix}"


def plan_names(
    sources: list[Repository], records: dict[int, MirrorRecord], owned: list[Repository],
) -> dict[int, str]:
    """对所有冲突统一分流；同一完整路径的不同源 ID 仍是身份冲突。"""
    groups: dict[str, set[str]] = {}
    bound_ids = {repo.repository_id for repo in owned}
    # 加入仍有镜像的历史源；已改名或转移的当前源使用实时完整路径。
    current = {source.repository_id: source.full_name for source in sources}
    for record in records.values():
        if record.mirror_repository_id in bound_ids:
            current.setdefault(record.source_repository_id, record.source_full_name)
    for path in current.values():
        if "/" in path:
            _, name = path.split("/", 1)
            groups.setdefault(mirror_name(name).casefold(), set()).add(path.casefold())
    result = {}
    for source_id, path in current.items():
        if "/" not in path:
            continue
        owner, name = path.split("/", 1)
        source = next((item for item in sources if item.repository_id == source_id), None)
        base = mirror_name(name)
        record = records.get(source_id)
        suffix_name = mirror_name(name, owner)
        # 即使索引未及时保存，也可从精确归属的现有带后缀仓库恢复命名。
        sticky = record is not None and record.name_strategy == "owner_suffix"
        observed = source is not None and any(repo.name.casefold() == suffix_name.casefold()
                                              and managed_for_source(repo, source) for repo in owned)
        result[source_id] = suffix_name if len(groups[base.casefold()]) > 1 or sticky or observed else base
    return result


def archive_names(source: Repository, old_id: int) -> tuple[str, str]:
    """识别同一个历史仓库的无后缀旧名与带作者的迁移名。"""
    return (mirror_name(source.name, archive_id=old_id),
            mirror_name(source.name, source.owner, archive_id=old_id))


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
    if not repository.description.casefold().startswith(prefix.casefold()):
        return None
    previous, separator, digest = repository.description[len(prefix):].partition(" snapshot=")
    if not previous.isascii() or not previous.isdecimal() or len(previous) > 20:
        return None
    if separator and (len(digest) != 64 or any(char not in hexdigits[:16] for char in digest)):
        return None
    old_id = int(previous)
    snapshot = digest if separator else None
    if (old_id <= 0 or old_id == repository.repository_id
            or repository.description.casefold() != rollover_description(source, old_id, snapshot).casefold()):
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
    return repository.description.casefold() in {
        mirror_description(source.full_name).casefold(),
        legacy_mirror_description(source.full_name).casefold(),
    } or rollover_parent(repository, source) is not None


def source_at_path(source: Repository, path: str) -> Repository:
    """用当前不可变源 ID 表示历史路径；该对象仅供本地归属校验。"""
    owner, name = path.split("/", 1)
    return replace(source, full_name=path, owner=owner, name=name)


def rollover_origin(repo: Repository, source: Repository) -> Repository | None:
    """仅从携带同一不可变源 ID 的换代标记解析历史路径，不接受普通描述。"""
    prefix = "Git mirror of "
    path, separator, _ = repo.description.removeprefix(prefix).partition("; star-sync source=")
    if not repo.description.startswith(prefix) or not separator or path.count("/") != 1 or not all(path.split("/")):
        return None
    origin = source_at_path(source, path)
    return origin if rollover_parent(repo, origin) is not None else None


def archive_origin(repo: Repository, source: Repository) -> Repository | None:
    """仅对已知前代 ID 使用：核对历史描述及带自身 ID 的迁移前后名称。"""
    description = repo.description.removeprefix("Private ")
    path = description.removeprefix("Git mirror of ").split(";", 1)[0]
    # GitHub 路径只需要一个所有者分隔符，避免从任意描述推断来源。
    if not description.startswith("Git mirror of ") or path.count("/") != 1 or not all(path.split("/")):
        return None
    origin = source_at_path(source, path)
    if not managed_for_source(repo, origin):
        return None
    return origin if repo.name.casefold() in {name.casefold() for name in archive_names(origin, repo.repository_id)} else None


def foreign_mirror_binding(
    source: Repository, owned_repositories: list[Repository], records: dict[int, MirrorRecord],
    desired_name: str | None = None,
) -> str | None:
    """阻止同名重建的源借旧描述接管另一个不可变源 ID 的镜像。"""
    bound_ids = set()
    history_ids = set()
    for source_id, record in records.items():
        if source_id != source.repository_id:
            bound_ids.add(record.mirror_repository_id)
            history_ids.update(item.get("repository_id") for item in record.archived_mirrors)
    canonical = (desired_name or mirror_name(source.name)).casefold()
    for repo in owned_repositories:
        # 已确认归档且不占目标名的前代不能被接管，也不应阻止新 ID 在空位创建。
        if repo.archived and repo.repository_id in history_ids and repo.name.casefold() != canonical:
            continue
        if repo.repository_id in bound_ids | history_ids and (repo.name.casefold() == canonical or managed_for_source(repo, source)):
            return f"mirror {repo.full_name} is already bound to another source repository ID"
    return None


def choose_mirror(
    source: Repository,
    owned_repositories: list[Repository],
    records: dict[int, MirrorRecord],
    desired_name: str | None = None,
) -> NamingDecision:
    """解析可写目标；历史归档和暂存镜像永远不参与普通同步。"""
    by_id = {repository.repository_id: repository for repository in owned_repositories}
    by_name = {repository.name.casefold(): repository for repository in owned_repositories}
    record = records.get(source.repository_id)
    desired_name = desired_name or mirror_name(source.name)
    strategy = "prefix" if desired_name.casefold() == mirror_name(source.name).casefold() else "owner_suffix"
    occupied = by_name.get(desired_name.casefold())
    historical = {item.get("repository_id") for item in record.archived_mirrors} if record else set()

    def is_history(repo: Repository) -> bool:
        """归档 ID 或历史命名优先于可写状态，避免临时解档被接管。"""
        return repo.repository_id in historical or repo.name.casefold() in {
            name.casefold() for name in archive_names(source, repo.repository_id)
        }

    # 已完成的索引绑定可直接用；滞后或不存在的索引必须由归档前代证明接管已完成。
    if occupied and not occupied.archived and not is_history(occupied) and (parent_id := rollover_parent(occupied, source)) is not None:
        if record and occupied.repository_id == record.mirror_repository_id:
            return NamingDecision(occupied, None, strategy)
        predecessor = by_id.get(parent_id)
        if (predecessor and predecessor.archived and archive_origin(predecessor, source) is not None
                and rollover_snapshot(occupied, source) is not None):
            return NamingDecision(occupied, None, strategy)
        return NamingDecision(None, None, None, "mirror rollover needs recovery before synchronization")

    # 优先校验索引绑定的不可变 ID；已归档或迁移中的历史库不能被强推。
    if record and record.mirror_repository_id in by_id:
        mirror = by_id[record.mirror_repository_id]
        if not managed_for_source(mirror, source):
            return NamingDecision(None, None, None, "indexed repository is unmanaged for this source")
        if mirror.archived or is_history(mirror):
            return NamingDecision(None, None, None, "indexed mirror is archived or awaits rollover recovery")
        active_names = {name.casefold() for name in (mirror_name(source.name), mirror_name(source.name, source.owner))}
        if rollover_parent(mirror, source) is not None and mirror.name.casefold() not in active_names:
            return NamingDecision(None, None, None, "indexed replacement is not at the canonical name")
        return NamingDecision(mirror, None, strategy)

    # 索引可能晚于新仓创建；仅复用精确匹配的非归档、非暂存仓库。
    described_mirrors = [repo for repo in owned_repositories if not repo.archived and not is_history(repo)
                         and (managed_for_source(repo, source) and rollover_parent(repo, source) is None)]
    if described_mirrors:
        if len(described_mirrors) != 1:
            return NamingDecision(None, None, None, "multiple writable repositories claim this source")
        return NamingDecision(described_mirrors[0], None, strategy)

    if occupied is not None:
        return NamingDecision(None, None, None, f"mirror name {occupied.full_name} is occupied by another repository")
    # 尚未接管的任何确切阶段标记均需恢复，不另建一个竞争镜像。
    if strategy == "prefix" and any(not repo.archived and is_history(repo) and repo.repository_id not in historical
                                    for repo in owned_repositories):
        return NamingDecision(None, None, None, "mirror name is reserved by an unfinished rollover")
    if any(rollover_parent(repo, source) is not None for repo in owned_repositories):
        return NamingDecision(None, None, None, "existing rollover requires recovery; refusing to create another mirror")
    return NamingDecision(None, desired_name, strategy)
