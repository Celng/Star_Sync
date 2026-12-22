"""删除保护命中后的镜像换代、远端状态恢复和归档链校验。"""

from __future__ import annotations

# GitHub 客户端执行管理操作，Git 适配器准备快照，模型保存配置与仓库身份。
from .github import GitHubClient
from .git_mirror import GitMirror
from .models import Repository, SyncConfig
from .naming import (
    managed_for_source, mirror_name, rollover_description, rollover_name, rollover_parent,
    rollover_snapshot, snapshot_digest,
)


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

    def _archive(self, owned: list[Repository], source: Repository, repo: Repository) -> None:
        """旧库已改名且新库就位后才归档；已经只读时不重复写请求。"""
        repo = self._fresh(repo, source)
        if not repo.archived:
            self.require_source(source)
            archived = self.client.archive_repository(repo)
            if (archived.repository_id != repo.repository_id or not archived.archived
                    or archived.full_name.casefold() != repo.full_name.casefold()):
                raise RuntimeError(f"GitHub did not confirm archival of {repo.full_name}")
            repo = archived
        self._remember(owned, repo)

    @staticmethod
    def _validate_candidate(candidate: Repository, source: Repository, old: Repository) -> None:
        """仅允许同一账号、同一换代标记且可见性不宽于旧库的新库。"""
        if (candidate.archived or rollover_parent(candidate, source) != old.repository_id
                or candidate.owner.casefold() != old.owner.casefold()
                or ((old.private or source.private) and not candidate.private)):
            raise RuntimeError(f"replacement name {candidate.full_name} is occupied by an unsafe repository")

    def _stage(self, source: Repository, old: Repository, owned: list[Repository], name: str) -> Repository:
        """按固定名字创建或复用暂存库，并在写入 Git 代码前禁用 Actions。"""
        # Git 抓取可能耗时；分配候选库前重新检查源与前代，不沿用抓取开始时的元数据。
        source = self.require_source(source)
        old = self._fresh(old, source)
        candidate = self._by_name(owned, name)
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
    ) -> tuple[Repository, dict[str, str], str | None]:
        """接管后用持久化凭据验证完整快照；任一校验失败则不归档前代。"""
        source = self.require_source(source)
        candidate = self.require_writable(candidate, source)
        self._validate_candidate(candidate, source, old)
        receipt = rollover_snapshot(candidate, source)
        refs, head = self.git.verify_ready(source, candidate)
        if receipt is None or snapshot_digest(refs) != receipt:
            raise RuntimeError("promoted mirror does not match the verified staging snapshot")
        candidate = self.require_writable(candidate, self.require_source(source))
        if not self.config.actions.disabled:
            # 只在接管且确认证明后恢复显式启用设置，不重新推送来触发工作流。
            self.client.set_actions_enabled(candidate, enabled=True)
        self._archive(owned, source, old)
        heads = {ref: oid for ref, oid in refs.items() if ref.startswith("refs/heads/")}
        return candidate, heads, head

    def complete(
        self, source: Repository, old: Repository, owned: list[Repository],
        expected_refs: dict[str, str] | None = None,
    ) -> tuple[Repository, dict[str, str], str | None]:
        """从当前已完成的步骤继续：准备新库、接管标准名称、归档旧库。"""
        source = self.require_source(source)
        old = self._fresh(old, source)
        canonical = mirror_name(source.name)
        archive_name = rollover_name(canonical, "archive", old.repository_id)
        stage_name = rollover_name(canonical, "stage", old.repository_id)
        current = self._by_name(owned, canonical)
        archival_slot = self._by_name(owned, archive_name)
        if archival_slot is not None and archival_slot.repository_id != old.repository_id:
            raise RuntimeError(f"archive name {archival_slot.full_name} is already occupied")
        # 新镜像已接管时不重写其 Git 内容，防止归档失败后的重跑覆盖已有内容。
        if current is not None and current.repository_id != old.repository_id:
            if old.name.casefold() != archive_name.casefold():
                raise RuntimeError("canonical mirror occupied before the old mirror was moved")
            return self._finish(source, old, current, owned)

        if old.archived:
            raise RuntimeError(f"cannot start rollover from archived mirror: {old.full_name}")

        def writable(repo: Repository) -> Repository:
            """每次写暂存库前重新确认当前源、前代和候选库的身份及可见性。"""
            fresh_source = self.require_source(source)
            current_old = self._fresh(old, fresh_source)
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
        candidate, _, _ = self.git.seed(
            source, self.config.git, lambda: self._stage(source, old, owned, stage_name), expected_refs,
            exact=True, before_push=writable,
            switch_default=lambda repo, branch: self.client.update_default_branch(writable(repo), branch),
            record_snapshot=save_receipt,
        )
        candidate = writable(candidate)
        if old.name.casefold() != archive_name.casefold():
            old = self._rename(owned, source, old, archive_name)
        candidate = self.require_writable(candidate, self.require_source(source))
        candidate = self._rename(owned, source, candidate, canonical)
        return self._finish(source, old, candidate, owned)

    def find_pending(self, source: Repository, owned: list[Repository], active_id: int | None) -> Repository | None:
        """发现已改名但未归档的前代；索引确认过的活动 ID 不依赖历史库在线。"""
        canonical = mirror_name(source.name)
        current = self._by_name(owned, canonical)
        if current is not None and (parent_id := rollover_parent(current, source)) is not None:
            if current.repository_id == active_id:
                return None
            old = next((repo for repo in owned if repo.repository_id == parent_id), None)
            if (old is None or not managed_for_source(old, source)
                    or old.name.casefold() != rollover_name(canonical, "archive", parent_id).casefold()):
                raise RuntimeError("replacement does not have a verified predecessor")
            return None if old.archived else old

        # 旧库已改名、未归档但标准名空缺时，只允许匹配的暂存库接管。
        pending = [repo for repo in owned if not repo.archived and managed_for_source(repo, source)
                   and repo.name.casefold() == rollover_name(canonical, "archive", repo.repository_id).casefold()]
        if not pending:
            return None
        if len(pending) != 1 or current is not None:
            raise RuntimeError("unfinished mirror rollover has ambiguous repository ownership")
        old = pending[0]
        candidate = self._by_name(owned, rollover_name(canonical, "stage", old.repository_id))
        if candidate is None:
            raise RuntimeError("staged mirror is missing; existing mirror kept without creating another")
        self._validate_candidate(candidate, source, old)
        return old

    @staticmethod
    def archived_chain(source: Repository, current: Repository, owned: list[Repository]) -> list[dict[str, int | str]]:
        """按描述回溯归档链；身份不一致或重复 ID 时终止，防止循环。"""
        canonical = mirror_name(source.name)
        by_id = {repo.repository_id: repo for repo in owned}
        seen = {current.repository_id}
        history: list[dict[str, int | str]] = []
        while (previous_id := rollover_parent(current, source)) is not None and previous_id not in seen:
            previous = by_id.get(previous_id)
            if (previous is None or not previous.archived or not managed_for_source(previous, source)
                    or previous.name.casefold() != rollover_name(canonical, "archive", previous_id).casefold()):
                break
            history.append({"repository_id": previous_id, "full_name": previous.full_name})
            seen.add(previous_id)
            current = previous
        return list(reversed(history))
