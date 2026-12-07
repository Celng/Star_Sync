"""镜像仓库命名、归属识别与冲突决策。"""

from __future__ import annotations

from dataclasses import dataclass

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


def _managed_for_source(repository: Repository, source: Repository) -> bool:
    """判断目标仓库描述是否精确声明它镜像当前源仓库。"""
    return repository.description in {
        mirror_description(source.full_name),
        legacy_mirror_description(source.full_name),
    }


def choose_mirror(
    source: Repository,
    owned_repositories: list[Repository],
    records: dict[int, MirrorRecord],
) -> NamingDecision:
    """解析一个源仓库的安全目标，禁止把普通自有仓库当作镜像写入。"""
    by_id = {repository.repository_id: repository for repository in owned_repositories}
    record = records.get(source.repository_id)

    # 索引中的仓库 ID 是历史绑定的唯一身份，先验证目标描述，阻止旧索引误指向导入仓库。
    if record and record.mirror_repository_id in by_id:
        mirror = by_id[record.mirror_repository_id]
        if not _managed_for_source(mirror, source):
            return NamingDecision(None, None, None, "indexed repository is unmanaged for this source")
        return NamingDecision(mirror, None, record.name_strategy or "prefix", None)

    # 索引提交可能晚于 GitHub 仓库创建，按精确描述恢复本次运行刚创建的镜像。
    expected_descriptions = {
        mirror_description(source.full_name),
        legacy_mirror_description(source.full_name),
    }
    described_mirrors = [
        repository
        for repository in owned_repositories
        if repository.description in expected_descriptions
    ]
    if described_mirrors:
        mirror = sorted(described_mirrors, key=lambda repository: repository.repository_id)[0]
        return NamingDecision(mirror, None, record.name_strategy if record else "prefix", None)

    desired_name = mirror_name(source.name)
    by_name = {repository.name.casefold(): repository for repository in owned_repositories}
    occupied = by_name.get(desired_name.casefold())
    if occupied is not None:
        # 任何非当前绑定的同名仓库都必须停在冲突状态，不能通过作者名前缀或其他名称继续写入它。
        return NamingDecision(None, None, None, "mirror name is occupied by another repository")

    # 目标不存在时只返回统一命名规则，创建动作由同步引擎执行。
    return NamingDecision(None, desired_name, "prefix", None)
