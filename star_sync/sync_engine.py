"""Synchronization orchestration and GitHub Actions reporting."""

from __future__ import annotations

# os 读取 GitHub Actions 步骤输出和摘要的文件路径。
import os
import sys
import time
# Counter 以不区分大小写的方式检测截断后仍然重复的计划名称。
from collections import Counter
from datetime import datetime, timezone
from typing import Callable

from .github import GitHubClient, GitHubAPIError
# 发布映射区分上游 SHA 和镜像合成 SHA；平台对象用镜像端实际分支。
from .git_mirror import PublishedHeads
from .index import IndexStore
from .models import MirrorRecord, Repository, SyncConfig, SyncResult
from .naming import (
    archive_origin, choose_mirror, foreign_mirror_binding, mirror_description, mirror_name, plan_names,
    rollover_parent, source_at_path,
)
from .platform_sync import PlatformSynchronizer
# 换代协调器封装可续跑的远端改名、归档和来源校验。
from .rollover import MirrorRollover


class SyncEngine:
    """Coordinate API discovery, mirror updates, index persistence, and summaries."""

    def __init__(
        self,
        client: GitHubClient,
        git_mirror,
        index_store: IndexStore,
        config: SyncConfig,
        now_function: Callable[[], str] | None = None,
        output = None,
    ) -> None:
        """Initialize the engine with injectable collaborators for unit tests."""
        self.client = client
        self.git_mirror = git_mirror
        self.index_store = index_store
        self.config = config
        self.platform = PlatformSynchronizer(client, git_mirror)
        self.rollover = MirrorRollover(client, git_mirror, config)
        self.now = now_function or self._utc_now
        self.output = output or sys.stdout
        self.results: list[SyncResult] = []
        self.guard_triggered = False
        self.failures = 0

    @staticmethod
    def _utc_now() -> str:
        """Return an ISO-8601 UTC timestamp for the remote index."""
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    def run(self) -> int:
        """Process all current stars, preserve unstarred mirrors, and save the index."""
        records = self.index_store.load()
        starred = self._deduplicate_starred(self.client.list_starred())
        owned = self.client.list_owned_repositories()
        # 即使源已删除或转移，也先恢复因上次中断而暂时可写的历史库，再安排本轮名称。
        for repository in tuple(owned):
            try:
                self.rollover.recover_archive_rename(repository, owned)
            except (RuntimeError, OSError) as error:
                self._log(f"::error::{repository.full_name}: archive rename recovery failed: {error}")
                return 1  # 已确认有未修复的历史变更，不继续任何仓库写入。
        by_source = {source.repository_id: (source, starred_at) for source, starred_at in starred}
        starred_ids = set(by_source)
        planned = plan_names([source for source, _ in starred], records, owned)
        idle = self._pin_idle_names(records, owned, planned, starred_ids)
        occupancy = Counter(name.casefold() for name in planned.values())
        idle_failed = set()

        # 只有目标名当前由计划迁移的仓库占用时才调整队列；原地保留 ID 并复查实际占位。
        for source_id in self._ordered_sync_ids(list(by_source) + idle, records, owned, planned):
            desired = planned[source_id]
            if source_id in starred_ids:
                source, starred_at = by_source[source_id]
                self._process_starred(source, starred_at, owned, records, desired, occupancy[desired.casefold()] > 1)
            elif occupancy[desired.casefold()] == 1 and not self._rename_unstarred(records[source_id], desired, owned):
                idle_failed.add(source_id)

        # 历史记录不在本轮 Star 列表时先检查源仓库是否仍存在，避免把删除源仓库误判成普通取消 Star。
        for source_id, record in records.items():
            if source_id in starred_ids or source_id in idle_failed:
                continue
            if record.status in {"unstarred", "source_deleted"} and not record.last_error:
                continue
            source_status = self._classify_missing_source(record)
            if source_status == "source_deleted":
                record.status = "source_deleted"
                record.last_error = None
                self.results.append(
                    SyncResult(record.source_full_name, record.mirror_full_name, "source_deleted", "mirror retained")
                )
                continue
            if source_status == "source_check_error":
                continue
            record.status = "unstarred"
            record.last_error = None
            self.results.append(
                SyncResult(record.source_full_name, record.mirror_full_name, "unstarred", "mirror retained")
            )

        self.index_store.save(records)
        # 必须在原子保存完成后才设置步骤输出；同步错误的退出码与索引是否可提交相互独立。
        if output_path := os.environ.get("GITHUB_OUTPUT"):
            with open(output_path, "a", encoding="utf-8") as step_output:
                step_output.write("index_saved=true\n")
        self._write_summary()
        if self.failures:
            return 1
        if self.guard_triggered and self.config.deletion_guard.fail_workflow:
            return 1
        return 0

    def _pin_idle_names(self, records: dict[int, MirrorRecord], owned: list[Repository],
                        planned: dict[int, str], starred_ids: set[int]) -> list[int]:
        """不可迁移的历史源仅占用库的实际名称，不预占无法落实的目标名。"""
        by_id = {repo.repository_id: repo for repo in owned}
        ready = []
        for source_id, record in records.items():
            if source_id in starred_ids or source_id not in planned:
                continue
            repo = by_id.get(record.mirror_repository_id)
            if repo is None or "/" not in record.source_full_name:
                planned.pop(source_id)
                continue
            name = record.source_full_name.split("/", 1)[1]
            desired = planned[source_id]
            if (not repo.archived and record.status != "source_deleted" and desired.casefold() != mirror_name(name).casefold()
                    and repo.name.casefold() in {mirror_name(name).casefold(), desired.casefold()}):
                try:
                    source = self.client.get_repository(record.source_full_name)
                except GitHubAPIError:
                    pass  # 缺席源分类步骤单独区分不可访问和已删除。
                else:
                    if source.repository_id == source_id and source.full_name.casefold() == record.source_full_name.casefold():
                        ready.append(source_id)
                        continue
            planned[source_id] = repo.name
        return ready

    @staticmethod
    def _ordered_sync_ids(pending: list[int], records: dict[int, MirrorRecord], owned: list[Repository],
                          planned: dict[int, str]) -> list[int]:
        """目标名被另一个计划移走的活动库占用时先处理占用者；环形冲突保持原顺序并拒绝占用。"""
        by_id = {repo.repository_id: repo for repo in owned if not repo.archived}
        departing = {}
        for source_id in pending:
            record = records.get(source_id)
            repo = by_id.get(record.mirror_repository_id) if record is not None else None
            if repo is not None and repo.name.casefold() != planned[source_id].casefold():
                departing[repo.name.casefold()] = source_id
        result = []
        remaining = set(pending)
        while pending:
            position = next((i for i, source_id in enumerate(pending)
                             if departing.get(planned[source_id].casefold()) not in remaining), 0)
            source_id = pending.pop(position)
            remaining.remove(source_id)
            result.append(source_id)
        return result

    def _rename_unstarred(self, record: MirrorRecord, desired: str, owned: list[Repository]) -> bool:
        """同名组可原地重命名仍可读的历史绑定，但不为取消 Star 的源建库或推送。"""
        if "/" not in record.source_full_name or record.status == "source_deleted":
            return True
        _, short_name = record.source_full_name.split("/", 1)
        if desired.casefold() == mirror_name(short_name).casefold():
            return True
        repo = next((item for item in owned if item.repository_id == record.mirror_repository_id), None)
        active_names = {mirror_name(short_name).casefold(), desired.casefold()}
        if repo is None or repo.archived or repo.name.casefold() not in active_names:
            return True
        try:
            source = self.client.get_repository(record.source_full_name)
        except GitHubAPIError:
            return True  # 交给既有缺席源分类逻辑；不修改远端。
        if (source.repository_id != record.source_repository_id
                or source.full_name.casefold() != record.source_full_name.casefold()):
            return True
        try:
            # 远端先改名、本地索引滞后的情况下仍核对真实归属，再恢复记录。
            if repo.name.casefold() == desired.casefold():
                if record.mirror_full_name == repo.full_name and record.name_strategy == "owner_suffix" and not record.archived_mirrors:
                    return True
                renamed = self.rollover.require_writable(repo, source)
            else:
                renamed = self.rollover.rename_active(source, repo, owned, desired)
            self._bind_mirror(record, renamed, "owner_suffix")
            self._suffix_archives(source, record, owned)
        except (GitHubAPIError, RuntimeError, OSError) as error:
            record.status = "error"
            record.last_error = str(error)[:500]
            self.failures += 1
            self.results.append(SyncResult(record.source_full_name, record.mirror_full_name, "error", record.last_error))
            self._log(f"::error::{record.source_full_name}: {record.last_error}")
            return False
        return True

    def _classify_missing_source(self, record: MirrorRecord) -> str:
        """读取缺席 Star 列表的历史源仓库，并返回生命周期状态。"""
        get_repository = getattr(self.client, "get_repository", None)
        if get_repository is None:
            # 兼容没有新查询方法的测试替身，旧行为只能安全地归类为取消 Star。
            return "unstarred"
        try:
            get_repository(record.source_full_name)
        except GitHubAPIError as error:
            if error.status == 404:
                return "source_deleted"
            record.status = "source_check_error"
            record.last_error = str(error)[:500]
            self.failures += 1
            self.results.append(
                SyncResult(record.source_full_name, record.mirror_full_name, "source_check_error", record.last_error)
            )
            self._log(f"::error::{record.source_full_name}: {record.last_error}")
            return "source_check_error"
        return "unstarred"

    @staticmethod
    def _deduplicate_starred(starred: list[tuple[Repository, str | None]]) -> list[tuple[Repository, str | None]]:
        """Keep the first API entry for each source repository while preserving star order."""
        unique = []
        seen_ids = set()
        seen_names = set()
        for source, starred_at in starred:
            name_key = source.full_name.casefold()
            if source.repository_id in seen_ids or name_key in seen_names:
                continue
            seen_ids.add(source.repository_id)
            seen_names.add(name_key)
            unique.append((source, starred_at))
        return unique

    def _process_starred(
        self,
        source: Repository,
        starred_at: str | None,
        owned: list[Repository],
        records: dict[int, MirrorRecord],
        desired: str,
        duplicate_name: bool,
    ) -> None:
        """Create or update one source mirror and write its state into the index."""
        timestamp = self.now()
        record = records.get(source.repository_id)
        if record is None:
            record = MirrorRecord(
                source_repository_id=source.repository_id,
                source_full_name=source.full_name,
                source_url=source.html_url,
                source_default_branch=source.default_branch,
                first_linked_at=timestamp,
            )
            records[source.repository_id] = record
        elif record.mirror_repository_id is None:
            record.source_full_name = source.full_name
            record.source_url = source.html_url
            record.source_default_branch = source.default_branch
        record.last_seen_starred_at = starred_at or timestamp
        record.status = "starred"
        record.last_error = None

        started = time.monotonic()
        self._log(f"sync-start: {source.full_name}")
        try:
            # 以已设置的源路径为旧身份，成功接管前不覆盖，保证下一轮能恢复。
            suffixed = desired.casefold() != mirror_name(source.name).casefold()
            strategy = "owner_suffix" if suffixed else "prefix"
            foreign = foreign_mirror_binding(source, owned, records, desired)
            if duplicate_name or foreign:
                self._name_conflict(source, record, foreign or f"multiple sources resolve to {desired}")
                return
            historical_ids = {item["repository_id"] for item in record.archived_mirrors if "repository_id" in item}
            # 若换代已接管先前的无后缀名称，先完成它，再原地改成同名分流后的名称。
            bare = mirror_name(source.name)
            promoted_at_bare = suffixed and any(
                repo.name.casefold() == bare.casefold() and not repo.archived
                and rollover_parent(repo, source) is not None for repo in owned
            )
            recovery_name = bare if promoted_at_bare else desired
            if record.mirror_repository_id is not None and record.source_full_name.casefold() != source.full_name.casefold():
                old = next((repo for repo in owned if repo.repository_id == record.mirror_repository_id), None)
                if old is None or "/" not in record.source_full_name:
                    raise RuntimeError("source path changed but the old mirror binding cannot be verified")
                old_source = source_at_path(source, record.source_full_name)
                previous_id = old.repository_id
                old, old_source = self.rollover.finish_before_source_move(source, old_source, old, owned)
                old_suffixed = old.name.casefold() == mirror_name(old_source.name, old_source.owner).casefold()
                if old.repository_id == previous_id:
                    old_suffixed = old_suffixed or record.name_strategy == "owner_suffix"
                else:
                    # 已完成中间一代，先保存前代来源和中间绑定，第二次换代失败也可继续。
                    record.archived_source_paths.setdefault(str(previous_id), record.source_full_name)
                    self._bind_mirror(record, old, "owner_suffix" if old_suffixed else "prefix")
                    record.source_full_name = old_source.full_name
                mirror, refs, head = self.rollover.complete(
                    source, old, owned, canonical=recovery_name, old_source=old_source, old_suffixed=old_suffixed,
                )
                status = "rolled_over"
            elif pending := self.rollover.find_pending(source, owned, record.mirror_repository_id, recovery_name,
                                                        historical_ids=historical_ids):
                self.guard_triggered = True
                mirror, refs, head = self.rollover.complete(source, pending, owned, canonical=recovery_name)
                status = "rolled_over"
                self._warn(f"{source.full_name}: completed pending mirror rollover to {mirror.full_name}")
            else:
                decision = choose_mirror(source, owned, records, recovery_name)
                if decision.conflict:
                    self._name_conflict(source, record, decision.conflict)
                    return
                mirror = decision.mirror
                if mirror is None:
                    # 源和快照均可用才创建普通镜像，避免在源删除或不可访问时留下空仓。
                    if decision.name is None:
                        raise RuntimeError("mirror name was not resolved")
                    source = self.rollover.require_source(source)
                    mirror, refs, head = self.git_mirror.seed(
                        source, self.config.git,
                        lambda: self._create_mirror(source, decision.name, owned, record),
                        before_push=lambda target: self._prepare_push(source, target),
                    )
                    status = "created"
                else:
                    if suffixed:
                        mirror = self.rollover.rename_active(source, mirror, owned, desired)
                    self._bind_mirror(record, mirror, strategy)
                    status, report, refs, head = self.git_mirror.sync(
                        source, mirror, existing=True, guard=self.config.deletion_guard,
                        git_config=self.config.git,
                        before_push=lambda: self._prepare_push(source, mirror),
                    )
                    if status == "deletion_guarded":
                        self.guard_triggered = True
                        warning = (
                            f"{source.full_name} -> {mirror.full_name}: deletion guard blocked old mirror update, "
                            f"deleted={report.deleted_files}, old_files={report.old_files}, "
                            f"ratio={report.deleted_ratio:.2%}, refs={','.join(report.affected_refs)}, "
                            f"removed_refs={','.join(report.deleted_refs)}"
                        )
                        record.last_warning = warning
                        self._warn(warning)
                        # 新库不再进入原镜像保护分支，单轮不会递归创建下一代。
                        mirror, refs, head = self.rollover.complete(source, mirror, owned, refs, canonical=desired)
                        status = "rolled_over"

            if suffixed and mirror.name.casefold() != desired.casefold():
                mirror = self.rollover.rename_active(source, mirror, owned, desired)
            self._bind_mirror(record, mirror, strategy)
            bound_path = record.source_full_name
            record.source_full_name = source.full_name
            record.source_url = source.html_url
            record.source_default_branch = source.default_branch
            # 按 ID 合并已证实的归档路径，即使旧索引未跟上远端改名也不会多出一代。
            history = {item["repository_id"]: item for item in record.archived_mirrors if "repository_id" in item}
            historical_repos = {repo.repository_id: repo for repo in owned}
            for archived in self.rollover.archived_chain(source, mirror, owned):
                archive_id = archived["repository_id"]
                history.setdefault(archive_id, archived)
                archive = historical_repos[archive_id]
                origin = archive_origin(archive, source)
                # 保留此前确认的路径；旧版无来源记录时只接受已知绑定或包含相同源 ID 的标记。
                if origin is not None and (origin.full_name.casefold() in {bound_path.casefold(), source.full_name.casefold()}
                                           or rollover_parent(archive, origin) is not None):
                    record.archived_source_paths.setdefault(str(archive_id), origin.full_name)
            record.archived_mirrors = list(history.values())
            if suffixed:
                self._suffix_archives(source, record, owned)
            record.last_synced_at = timestamp
            record.last_source_refs = refs.source_refs if isinstance(refs, PublishedHeads) else refs
            record.last_source_head = record.last_source_refs.get(f"refs/heads/{source.default_branch}")
            if status != "rolled_over":
                record.last_warning = None

            mirror = self.rollover.require_writable(mirror, self.rollover.require_source(source))
            # 无 Git 变化时不会执行推送前钩子；Actions 禁用设置仍需生效。
            if status == "unchanged" and self.config.actions.disabled:
                self.client.set_actions_enabled(mirror, enabled=False)
            platform = self.config.platform
            features = {}
            if platform.pull_requests.enabled or platform.issues.enabled:
                features["has_issues"] = True
            if platform.wiki.enabled:
                features["has_wiki"] = True
            if features:
                self.client.update_repository_features(mirror, **features)
            platform_report = self.platform.sync(source, mirror, record, platform, refs)
            if status != "rolled_over" and f"refs/heads/{source.default_branch}" in refs:
                self.client.update_default_branch(mirror, source.default_branch)
            record.status = "starred"
            self.results.append(
                SyncResult(
                    source.full_name,
                    mirror.full_name,
                    status,
                    f"mirror synchronized; {platform_report.summary()}",
                )
            )
            self._log(f"sync-done: {source.full_name} -> {mirror.full_name} ({time.monotonic() - started:.1f}s)")
        except (GitHubAPIError, RuntimeError, OSError) as error:
            record.status = "error"
            record.last_error = str(error)[:500]
            self.failures += 1
            self.results.append(SyncResult(source.full_name, record.mirror_full_name, "error", record.last_error))
            self._log(f"::error::{source.full_name}: {record.last_error}")
            self._log(f"sync-failed: {source.full_name} ({time.monotonic() - started:.1f}s)")

    def _name_conflict(self, source: Repository, record: MirrorRecord, conflict: str) -> None:
        """记录可采取行动的命名冲突；不创建仓库或吞掉失败。"""
        record.status = "name_conflict"
        record.last_error = conflict
        self.failures += 1
        self.results.append(SyncResult(source.full_name, record.mirror_full_name, "name_conflict", conflict))
        self._log(f"::error::{source.full_name}: {conflict}")

    def _suffix_archives(self, source: Repository, record: MirrorRecord, owned: list[Repository]) -> None:
        """按索引的历史 ID 执行原地迁移；从未找到记录的库不解档。"""
        by_id = {repo.repository_id: repo for repo in owned}
        active = by_id.get(record.mirror_repository_id)
        if active is None:
            return
        for item in record.archived_mirrors:
            historical = by_id.get(item.get("repository_id"))
            if historical is not None and historical.repository_id != active.repository_id:
                known_path = record.archived_source_paths.get(str(historical.repository_id), source.full_name)
                historical = self.rollover.suffix_archive(source, active, historical, owned,
                                                          str(item.get("full_name", "")), known_path)
                item["full_name"] = historical.full_name

    @staticmethod
    def _bind_mirror(record: MirrorRecord, mirror: Repository, strategy: str | None = None) -> None:
        """绑定活动仓库，换 ID 后绝不复用旧库特有的 Issue、PR 和 Release 等映射。"""
        if record.mirror_repository_id != mirror.repository_id:
            record.platform_objects = {}
            record.last_synced_at = None
            record.last_source_refs = {}
            record.last_source_head = None
        record.mirror_repository_id = mirror.repository_id
        record.mirror_full_name = mirror.full_name
        if strategy is not None:
            record.name_strategy = strategy

    def _prepare_push(self, source: Repository, mirror: Repository) -> None:
        """每次 Git 写入前确认源与目标 ID，并按配置关闭目标 Actions。"""
        fresh_source = self.rollover.require_source(source)
        target = self.rollover.require_writable(mirror, fresh_source)
        if self.config.actions.disabled:
            self.client.set_actions_enabled(target, enabled=False)

    def _create_mirror(
        self, source: Repository, name: str, owned: list[Repository], record: MirrorRecord,
    ) -> Repository:
        """源快照抓取后复核元数据，再分配普通镜像并登记身份。"""
        source = self.rollover.require_source(source)
        private = source.private or self.config.repository.visibility == "private"
        description = mirror_description(source.full_name)
        mirror = self.client.create_repository(name, description, private=private)
        if (mirror.name.casefold() != name.casefold() or mirror.description != description
                or mirror.archived or (private and not mirror.private)):
            raise RuntimeError("GitHub did not confirm the requested mirror identity or visibility")
        owned.append(mirror)
        self._bind_mirror(record, mirror, "prefix")
        return mirror

    def _warn(self, message: str) -> None:
        """Emit a GitHub Actions warning annotation and ordinary log line."""
        safe_message = message.replace("\n", " ")
        self._log(f"::warning::{safe_message}")

    def _log(self, message: str) -> None:
        """Write one line to the configured output stream."""
        print(message, file=self.output, flush=True)

    def _write_summary(self) -> None:
        """Write a compact run summary when GitHub exposes the summary file path."""
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        lines = ["## GitHub Star mirror sync", "", "| Source | Mirror | Status | Message |", "|---|---|---|---|"]
        for result in self.results:
            message = result.message.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {result.source_full_name} | {result.mirror_full_name or '-'} | {result.status} | {message} |")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8-sig") as summary_file:
                summary_file.write("\n".join(lines) + "\n")
        self._log(f"summary: total={len(self.results)} failures={self.failures} guarded={self.guard_triggered}")

