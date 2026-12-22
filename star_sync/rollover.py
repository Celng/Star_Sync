"""删除保护命中后的镜像换代、远端状态恢复和归档链校验。"""

from __future__ import annotations

# replace 用于构造仅供身份校验的仓库副本，不改变真实元数据。
from dataclasses import replace

# GitHub 客户端执行管理操作，Git 适配器准备快照，模型保存配置与仓库身份。
from .github import GitHubClient
from .git_mirror import GitMirror, PublishedHeads, uses_content_snapshots
from .models import Repository, SyncConfig
from .naming import (
    archive_names, archive_origin, managed_for_source, mirror_name, rollover_description, rollover_name,
    rollover_origin, rollover_parent, rollover_snapshot, snapshot_digest, source_at_path,
)

# 写在活动镜像的描述内，先于解档持久化，不依赖本轮控制索引成功提交。
ARCHIVE_RENAME_INTENT = "; star-sync reopen-archive="


class MirrorRollover:
    """按稳定 ID 管理旧库和新库，不依赖索引是否已提交来恢复换代。"""

    def __init__(self, client: GitHubClient, git: GitMirror, config: SyncConfig) -> None:
        """接收本轮引擎共享的 API、Git 适配器和配置。"""
        self.client = client
        self.git = git
        self.config = config

    @staticmethod
    def _by_name(owned: list[Repository], name: str) -> Repository | None:
        """按 GitHub 不区分大小写的仓库名查找目标。"""
        return next((repo for repo in owned if repo.name.casefold() == name.casefold()), None)

    @staticmethod
    def _remember(owned: list[Repository], repository: Repository) -> Repository:
        """将成功写入的响应合并到本轮仓库列表，避免继续使用旧名。"""
        owned[:] = [repo for repo in owned if repo.repository_id != repository.repository_id]
        owned.append(repository)
        return repository

    def require_source(self, source: Repository) -> Repository:
        """建库或继续切换之前，确认源仍可读且没有被同名仓库替换。"""
        current = self.client.get_repository(source.full_name)
        if current.repository_id != source.repository_id or current.full_name.casefold() != source.full_name.casefold():
            raise RuntimeError("source identity changed; mirror left unchanged")
        return current

    def _fresh(self, expected: Repository, source: Repository) -> Repository:
        """修改镜像前复核不可变 ID、当前路径和管理标记，拒绝误跟随重定向。"""
        current = self.client.get_repository(expected.full_name)
        if (current.repository_id != expected.repository_id
                or current.full_name.casefold() != expected.full_name.casefold()
                or current.description != expected.description
                or not managed_for_source(current, source)):
            raise RuntimeError(f"mirror identity changed: {expected.full_name}")
        return current

    def require_writable(self, expected: Repository, source: Repository) -> Repository:
        """拒绝写入已归档目标，或将当前私有源写入公开镜像。"""
        current = self._fresh(expected, source)
        if current.archived or (source.private and not current.private):
            raise RuntimeError(f"mirror is archived or has unsafe visibility: {expected.full_name}")
        return current

    def _rename(self, owned: list[Repository], source: Repository, repo: Repository, name: str) -> Repository:
        """验证当前库仍是可写的受管库，再改名并核对响应身份。"""
        repo = self._fresh(repo, source)
        if repo.archived:
            raise RuntimeError(f"cannot rename archived mirror: {repo.full_name}")
        updated = self.client.rename_repository(repo, name)
        if (updated.repository_id != repo.repository_id or updated.name.casefold() != name.casefold()
                or updated.owner.casefold() != repo.owner.casefold()
                or updated.description != repo.description or updated.private != repo.private or updated.archived):
            raise RuntimeError(f"GitHub did not confirm mirror rename to {name}")
        return self._remember(owned, updated)

    def _archive(self, owned: list[Repository], source: Repository, repo: Repository,
                 *, live_source: Repository | None = None) -> None:
        """已归档库不重复操作；源路径变更时用实时路径核对源、旧路径核对归属。"""
        repo = self._fresh(repo, source)
        if not repo.archived:
            if live_source is not None:
                self.require_source(live_source)
            archived = self.client.archive_repository(repo)
            if (archived.repository_id != repo.repository_id or not archived.archived
                    or archived.full_name.casefold() != repo.full_name.casefold()):
                raise RuntimeError(f"GitHub did not confirm archival of {repo.full_name}")
            repo = archived
        self._remember(owned, repo)

    def rename_active(self, source: Repository, repo: Repository, owned: list[Repository], name: str) -> Repository:
        """同名分流只原地改名；目标重名时既不接管也不新建。"""
        self.require_source(source)
        if repo.name.casefold() == name.casefold():
            return repo
        if self._by_name(owned, name) is not None:
            raise RuntimeError(f"mirror name {name} is occupied")
        return self._rename(owned, source, repo, name)

    def _write_description(self, host: Repository, description: str, owned: list[Repository]) -> Repository:
        """校验描述写入返回的身份与路径，不把未经确认的响应当作持久记录。"""
        updated = self.client.set_repository_description(host, description)
        if (updated.repository_id != host.repository_id or updated.full_name.casefold() != host.full_name.casefold()
                or updated.archived or updated.private != host.private or updated.description != description):
            raise RuntimeError(f"GitHub did not confirm archive intent on {host.full_name}")
        return self._remember(owned, updated)

    def recover_archive_rename(self, host: Repository, owned: list[Repository]) -> Repository | None:
        """按持久意图恢复只读，不要求上游可访问，也不校验活动库的旧 Git 快照。"""
        description, separator, ids = host.description.rpartition(ARCHIVE_RENAME_INTENT)
        if not separator:
            return None
        source_id, slash, archive_id = ids.partition("/")
        path = description.removeprefix("Private ").removeprefix("Git mirror of ").split(";", 1)[0]
        if (not slash or path.count("/") != 1 or not all(path.split("/"))
                or not all(value.isascii() and value.isdecimal() and 0 < len(value) <= 20 for value in (source_id, archive_id))):
            raise RuntimeError(f"invalid archive rename intent on {host.full_name}")
        source = source_at_path(replace(host, repository_id=int(source_id)), path)
        archive_id = int(archive_id)
        if (not source.repository_id or not archive_id or archive_id == host.repository_id
                or not managed_for_source(replace(host, description=description), source)
                or host.name.casefold() not in {mirror_name(source.name).casefold(), mirror_name(source.name, source.owner).casefold()}):
            raise RuntimeError(f"unverified archive rename intent on {host.full_name}")
        fresh = self.client.get_repository_by_id(host.repository_id)
        current = self.client.get_repository_by_id(archive_id)
        origin = archive_origin(current, source)
        if (fresh.full_name.casefold() != host.full_name.casefold() or fresh.description != host.description
                or fresh.archived or current.owner.casefold() != fresh.owner.casefold() or origin is None):
            raise RuntimeError(f"archive rename identity changed on {host.full_name}")
        self._archive(owned, origin, current)
        self._write_description(fresh, description, owned)
        return next(item for item in owned if item.repository_id == archive_id)

    def suffix_archive(self, source: Repository, active: Repository, repo: Repository, owned: list[Repository],
                       indexed_name: str, indexed_source_path: str) -> Repository:
        """先记录历史改名意图，再解档及改名；只在确认恢复只读后清除意图。"""
        origin = archive_origin(repo, source)
        names = archive_names(origin, repo.repository_id) if origin is not None else ()
        if (origin is None or origin.full_name.casefold() != indexed_source_path.casefold()
                or indexed_name.casefold() not in {f"{repo.owner}/{name}".casefold() for name in names}):
            raise RuntimeError(f"cannot verify historical mirror {repo.full_name}")
        current = self._fresh(repo, origin)
        if not current.archived:
            raise RuntimeError(f"historical mirror is writable without a verified archive rename intent: {repo.full_name}")
        _, desired = names
        if current.name.casefold() == desired.casefold():
            return current
        if self._by_name(owned, desired) is not None:
            raise RuntimeError(f"archive name {desired} is occupied")
        active = self.require_writable(active, source)
        description = f"{active.description}{ARCHIVE_RENAME_INTENT}{source.repository_id}/{repo.repository_id}"
        host = self._write_description(active, description, owned)
        try:
            opened = self.client.unarchive_repository(current)
            if (opened.repository_id != current.repository_id or opened.archived
                    or opened.full_name.casefold() != current.full_name.casefold()
                    or opened.description != current.description or opened.private != current.private):
                raise RuntimeError(f"GitHub did not confirm unarchive of {current.full_name}")
            self._rename(owned, origin, self._remember(owned, opened), desired)
        except (RuntimeError, OSError):
            # 即使写调用返回错误，也可能已生效；尝试按 ID 修复，失败时保留持久意图。
            self.recover_archive_rename(host, owned)
            raise
        repaired = self.recover_archive_rename(host, owned)
        if repaired is None:
            raise RuntimeError(f"archive rename intent was lost on {host.full_name}")
        return repaired

    @staticmethod
    def _validate_candidate(candidate: Repository, source: Repository, old: Repository) -> None:
        """仅允许同一账号、同一换代标记且可见性不宽于旧库的新库。"""
        if (candidate.archived or rollover_parent(candidate, source) != old.repository_id
                or candidate.owner.casefold() != old.owner.casefold()
                or ((old.private or source.private) and not candidate.private)):
            raise RuntimeError(f"replacement name {candidate.full_name} is occupied by an unsafe repository")

    def _stage(self, source: Repository, old: Repository, owned: list[Repository], name: str,
               old_source: Repository) -> Repository:
        """按固定名字创建或复用暂存库，并在写入 Git 代码前禁用 Actions。"""
        # Git 抓取可能耗时；分配候选库前重新检查源与前代，不沿用抓取开始时的元数据。
        source = self.require_source(source)
        old = self._fresh(old, old_source)
        candidate = self._by_name(owned, name)
        if source.full_name.casefold() != old_source.full_name.casefold():
            # 每个可复用候选必须有同源 ID、同前代的历史标记，并且位于其历史或当前暂存槽位。
            historical = [(repo, origin) for repo in owned if (origin := rollover_origin(repo, source)) is not None
                          and origin.full_name.casefold() != source.full_name.casefold()
                          and rollover_parent(repo, origin) == old.repository_id
                          and repo.name.casefold() in {name.casefold(),
                              rollover_name(mirror_name(origin.name), "stage", old.repository_id).casefold()}]
            if len(historical) > 1 or historical and candidate is not None and candidate.repository_id != historical[0][0].repository_id:
                raise RuntimeError("multiple staged candidates exist after source move")
            if historical:
                repo, origin = historical[0]
                repo = self.require_writable(repo, origin)
                self._validate_candidate(repo, origin, old)
                if repo.name.casefold() != name.casefold():
                    repo = self._rename(owned, origin, repo, name)
                # 旧路径的快照凭据不用于新接管；清除后由 seed 重新比对并记录。
                candidate = self._write_description(repo, rollover_description(source, old.repository_id), owned)
        if candidate is None:
            candidate = self.client.create_repository(
                name, rollover_description(source, old.repository_id),
                private=old.private or source.private or self.config.repository.visibility == "private",
            )
            self._remember(owned, candidate)
        self._validate_candidate(candidate, source, old)
        candidate = self._fresh(candidate, source)
        self._validate_candidate(candidate, source, old)
        if candidate.name.casefold() != name.casefold():
            raise RuntimeError(f"GitHub did not confirm replacement creation at {name}")
        self.client.set_actions_enabled(candidate, enabled=False)
        return candidate

    def _finish(
        self, source: Repository, old: Repository, candidate: Repository, owned: list[Repository],
        old_source: Repository, source_heads: dict[str, str] | None = None, *, candidate_path: str | None = None,
    ) -> tuple[Repository, dict[str, str], str | None]:
        """接管后用持久化凭据验证完整快照；源移动后仍用候选库当时的源路径验标记。"""
        source = self.require_source(source)
        origin = source_at_path(source, candidate_path) if candidate_path is not None else source
        candidate = self.require_writable(candidate, origin)
        self._validate_candidate(candidate, origin, old)
        receipt = rollover_snapshot(candidate, origin)
        refs, head = self.git.verify_ready(source, candidate)
        if receipt is None or snapshot_digest(refs) != receipt:
            raise RuntimeError("promoted mirror does not match the verified staging snapshot")
        source = self.require_source(source)
        candidate = self.require_writable(candidate, source_at_path(source, origin.full_name))
        if not self.config.actions.disabled:
            # 只在接管且确认证明后恢复显式启用设置，不重新推送来触发工作流。
            self.client.set_actions_enabled(candidate, enabled=True)
        self._archive(owned, old_source, old, live_source=source)
        heads = {ref: oid for ref, oid in refs.items() if ref.startswith("refs/heads/")}
        if uses_content_snapshots(self.config.git):
            # 在接管后重跑时只有镜像快照凭据，不能用镜像提交伪造当时的源 SHA。
            return candidate, PublishedHeads(heads, source_heads or {}), head
        return candidate, heads, head

    def finish_before_source_move(self, source: Repository, previous_source: Repository, old: Repository,
                                  owned: list[Repository]) -> tuple[Repository, Repository]:
        """先完成已提升的一代；即使源连续移动，也用带不可变 ID 的候选标记发现中间路径。"""
        promoted = [(repo, origin) for repo in owned if (origin := rollover_origin(repo, source)) is not None
                    and origin.full_name.casefold() != source.full_name.casefold()
                    and rollover_parent(repo, origin) == old.repository_id
                    and repo.name.casefold() in {mirror_name(origin.name).casefold(),
                                                 mirror_name(origin.name, origin.owner).casefold()}]
        if not promoted:
            return old, previous_source
        if len(promoted) != 1 or archive_origin(old, previous_source) is None or not managed_for_source(old, previous_source):
            raise RuntimeError("cannot verify the previous promoted mirror before source move")
        candidate, origin = promoted[0]
        if old.archived:
            # 前代已归档证明交接完成；活动库后续推进不必再匹配旧暂存提交。
            live = self.require_source(source)
            origin = source_at_path(live, origin.full_name)
            candidate = self.require_writable(candidate, origin)
            self._validate_candidate(candidate, origin, old)
            if rollover_snapshot(candidate, origin) is None:
                raise RuntimeError("previous replacement has no verified staging receipt")
            return candidate, origin
        result, _, _ = self._finish(source, old, candidate, owned, previous_source, candidate_path=origin.full_name)
        return result, origin

    def complete(
        self, source: Repository, old: Repository, owned: list[Repository],
        expected_refs: dict[str, str] | None = None, *, canonical: str | None = None,
        old_source: Repository | None = None, old_suffixed: bool | None = None,
    ) -> tuple[Repository, dict[str, str], str | None]:
        """用独立的新活动名和旧源归属恢复换代，包含同 ID 改名或转移。"""
        source = self.require_source(source)
        old_source = old_source or source
        old = self._fresh(old, old_source)
        canonical = canonical or mirror_name(source.name)
        if old_suffixed is None:
            old_suffixed = canonical.casefold() != mirror_name(source.name).casefold()
        archive_name = archive_names(old_source, old.repository_id)[int(old_suffixed)]
        # 暂存名以源短名和前代 ID 固定，不因新出现的同名组改变。
        stage_name = rollover_name(mirror_name(source.name), "stage", old.repository_id)
        current = self._by_name(owned, canonical)
        archival_slot = self._by_name(owned, archive_name)
        if archival_slot is not None and archival_slot.repository_id != old.repository_id:
            raise RuntimeError(f"archive name {archival_slot.full_name} is already occupied")
        # 新镜像已接管时不重写其 Git 内容，防止归档失败后的重跑覆盖已有内容。
        if current is not None and current.repository_id != old.repository_id:
            if old.name.casefold() not in {name.casefold() for name in archive_names(old_source, old.repository_id)}:
                raise RuntimeError("canonical mirror occupied before the old mirror was moved")
            return self._finish(source, old, current, owned, old_source)

        if old.archived:
            raise RuntimeError(f"cannot start rollover from archived mirror: {old.full_name}")

        def writable(repo: Repository) -> Repository:
            """每次写暂存库前重新确认当前源、前代和候选库的身份及可见性。"""
            fresh_source = self.require_source(source)
            current_old = self._fresh(old, old_source)
            repo = self.require_writable(repo, fresh_source)
            self._validate_candidate(repo, fresh_source, current_old)
            return repo

        def save_receipt(repo: Repository, snapshot: dict[str, str]) -> Repository:
            """完整验证后保存快照摘要，要求 GitHub 确认后才允许后续改名。"""
            repo = writable(repo)
            description = rollover_description(source, old.repository_id, snapshot_digest(snapshot))
            if repo.description == description:
                return repo
            updated = self.client.set_repository_description(repo, description)
            if (updated.repository_id != repo.repository_id or updated.description != description
                    or updated.full_name.casefold() != repo.full_name.casefold()):
                raise RuntimeError(f"GitHub did not confirm the staging snapshot for {repo.full_name}")
            return self._remember(owned, updated)

        # Git 先读取非空源快照，才允许分配暂存库；失败不会覆盖旧库。
        candidate, staged_heads, _ = self.git.seed(
            source, self.config.git, lambda: self._stage(source, old, owned, stage_name, old_source), expected_refs,
            exact=True, before_push=writable,
            switch_default=lambda repo, branch: self.client.update_default_branch(writable(repo), branch),
            record_snapshot=save_receipt,
        )
        candidate = writable(candidate)
        if old.name.casefold() != archive_name.casefold():
            old = self._rename(owned, old_source, old, archive_name)
        candidate = self.require_writable(candidate, self.require_source(source))
        candidate = self._rename(owned, source, candidate, canonical)
        source_heads = staged_heads.source_refs if isinstance(staged_heads, PublishedHeads) else staged_heads
        return self._finish(source, old, candidate, owned, old_source, source_heads)

    def find_pending(self, source: Repository, owned: list[Repository], active_id: int | None,
                     canonical: str | None = None, *, historical_ids: set[int] | None = None) -> Repository | None:
        """发现未归档的前代；同名迁移时临时解档的历史库不参与换代。"""
        canonical = canonical or mirror_name(source.name)
        history = historical_ids or set()
        current = self._by_name(owned, canonical)
        if current is not None and (parent_id := rollover_parent(current, source)) is not None:
            if current.repository_id == active_id or parent_id in history:
                return None
            old = next((repo for repo in owned if repo.repository_id == parent_id), None)
            if old is None or archive_origin(old, source) is None:
                raise RuntimeError("replacement does not have a verified predecessor")
            return None if old.archived else old

        # 旧库已改名、未归档但活动名空缺时，仅匹配的暂存库可以接管。
        pending = [repo for repo in owned if not repo.archived and repo.repository_id not in history
                   and managed_for_source(repo, source) and archive_origin(repo, source) is not None]
        if not pending:
            return None
        if len(pending) != 1 or current is not None:
            raise RuntimeError("unfinished mirror rollover has ambiguous repository ownership")
        old = pending[0]
        candidate = self._by_name(owned, rollover_name(mirror_name(source.name), "stage", old.repository_id))
        if candidate is None:
            raise RuntimeError("staged mirror is missing; existing mirror kept without creating another")
        self._validate_candidate(candidate, source, old)
        return old

    @staticmethod
    def archived_chain(source: Repository, current: Repository, owned: list[Repository]) -> list[dict[str, int | str]]:
        """按描述回溯归档链；身份不一致或重复 ID 时终止，防止循环。"""
        by_id = {repo.repository_id: repo for repo in owned}
        seen = {current.repository_id}
        history: list[dict[str, int | str]] = []
        # 每一代使用自己的历史源路径解析上一代的标记，转移不截断归档链。
        while (previous_id := rollover_parent(current, source)) is not None and previous_id not in seen:
            previous = by_id.get(previous_id)
            if previous is None or not previous.archived or (origin := archive_origin(previous, source)) is None:
                break
            history.append({"repository_id": previous_id, "full_name": previous.full_name})
            seen.add(previous_id)
            current, source = previous, origin
        return list(reversed(history))
