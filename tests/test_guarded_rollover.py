"""验证删除保护、镜像换代和失败恢复，不接触真实 GitHub 仓库。"""

from __future__ import annotations

# 标准库提供可替换的冻结模型、测试、临时目录和测试用 Git 进程。
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest
from unittest.mock import patch

# 运行真实同步引擎和 Git 适配器；仅替换 GitHub 网络或指定失败边界。
from star_sync.github import GitHubAPIError, GitHubClient
from star_sync.git_mirror import GitMirror
from star_sync.index import IndexStore
from star_sync.models import DeletionGuardConfig, DeletionReport, GitConfig, MirrorRecord, Repository, SyncConfig, TimeFilter
from star_sync.sync_engine import SyncEngine


# 测试源、旧镜像和预期快照均固定，断言不使用生产代码反算预期名称。
SOURCE = Repository(11, "upstream/project", "project", "upstream", "", "", "main", False)
OLD = Repository(22, "me/MIRROR_project", "MIRROR_project", "me", "", "", "main", True, "Git mirror of upstream/project")
REFS = {"refs/heads/main": "new-tip"}


class MirrorAPI:
    """内存 GitHub：改名保留 ID，归档只读，名称冲突直接失败。"""

    def __init__(self):
        self.repositories = {22: OLD}
        self.events = []
        self.source_error = None
        self.archive_error = False
        self.promotion_error = False
        self.sources = [(SOURCE, None)]

    def list_starred(self):
        return self.sources

    def list_owned_repositories(self):
        return list(self.repositories.values())

    def get_repository(self, full_name):
        if full_name == SOURCE.full_name:
            if self.source_error:
                raise GitHubAPIError(self.source_error, "unavailable", full_name)
            return SOURCE
        return next(repo for repo in self.repositories.values() if repo.full_name == full_name)

    def create_repository(self, name, description, private=True):
        self.events.append(("create", name, private))
        target = replace(OLD, repository_id=max(self.repositories) + 1, name=name,
                         full_name=f"me/{name}", description=description, private=private)
        self.repositories[target.repository_id] = target
        return target

    def set_actions_enabled(self, repository, enabled):
        self.events.append(("actions", repository.repository_id, enabled))

    def rename_repository(self, repository, name):
        if self.promotion_error and name == "MIRROR_project":
            raise GitHubAPIError(503, "promotion failed", repository.full_name)
        assert not any(repo.name == name for repo in self.repositories.values())
        target = replace(repository, name=name, full_name=f"me/{name}")
        self.repositories[target.repository_id] = target
        self.events.append(("rename", target.repository_id, name))
        return target

    def archive_repository(self, repository):
        if self.archive_error:
            raise GitHubAPIError(503, "archive failed", repository.full_name)
        target = replace(repository, archived=True)
        self.repositories[target.repository_id] = target
        self.events.append(("archive", target.repository_id))
        return target

    def update_default_branch(self, repository, branch):
        self.repositories[repository.repository_id] = replace(repository, default_branch=branch)
        self.events.append(("default", repository.repository_id, branch))

    def set_repository_description(self, repository, description):
        """更新当前库的描述，模拟持久化快照凭据而不改变其他字段。"""
        target = replace(self.repositories[repository.repository_id], description=description)
        self.repositories[target.repository_id] = target
        self.events.append(("receipt", target.repository_id))
        return target


class GitBoundary:
    """替代网络 Git，分别模拟旧库达到阈值、快照和后续普通同步。"""

    def __init__(self, api):
        self.api = api
        self.seed_error = None
        self.remote_snapshot = REFS

    def sync(self, source, target, *, existing, guard, git_config, before_push):
        self.api.events.append(("sync", target.repository_id, existing))
        if target.repository_id == 22:
            return "deletion_guarded", DeletionReport(101, 200, 0.505, ("refs/heads/main",)), REFS, "new-tip"
        if before_push is not None:
            before_push()
        self.api.events.append(("push", target.repository_id))
        return "updated", DeletionReport(0, 0, 0.0, ()), REFS, "new-tip"

    def seed(self, source, git_config, open_target, expected_refs=None, *, exact=False,
             before_push=None, switch_default=None, record_snapshot=None):
        """模拟抓取、写入、默认分支更新与精确校验的顺序。"""
        if self.seed_error == "fetch":
            raise RuntimeError("source fetch failed")
        target = open_target()
        if before_push is not None:
            before_push(target)
        if switch_default is not None:
            switch_default(target, "main")
        if self.seed_error == "verify":
            raise RuntimeError("target verification failed")
        self.api.events.append(("verified", target.repository_id))
        if record_snapshot is not None:
            target = record_snapshot(target, REFS)
        return target, REFS, "new-tip"

    def verify_ready(self, source, target):
        if self.seed_error:
            raise RuntimeError("source fetch failed")
        self.api.events.append(("verified", target.repository_id))
        return self.remote_snapshot, self.remote_snapshot.get("refs/heads/main")


class RolloverTests(unittest.TestCase):
    """真实索引和同步引擎验证各个可中断的 GitHub 操作边界。"""

    def setUp(self):
        # 临时索引让两轮同步读取同一份持久化数据，避免污染实际控制仓库。
        directory = self.enterContext(TemporaryDirectory())
        self.store = IndexStore(Path(directory) / "index.json")
        self.initial = MirrorRecord(11, SOURCE.full_name, "", "main", 22, OLD.full_name,
                                    last_synced_at="2026-12-01", platform_objects={"issue:7": {"target_id": 1}})
        self.store.save({11: self.initial})
        self.api = MirrorAPI()
        self.git = GitBoundary(self.api)
        self.output = StringIO()

    def run_sync(self, config=None):
        # 每次都新建引擎，模拟全新的 Action 进程。
        return SyncEngine(self.api, self.git, self.store, config or SyncConfig(), output=self.output).run()

    def test_verified_replacement_takes_canonical_name_and_next_sync_target(self):
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.api.events, [
            ("sync", 22, True), ("create", "MIRROR_project__stage_22", True),
            ("actions", 23, False), ("default", 23, "main"), ("verified", 23), ("receipt", 23),
            ("rename", 22, "MIRROR_project__archive_22"),
            ("rename", 23, "MIRROR_project"), ("verified", 23), ("archive", 22),
        ])
        self.assertTrue(self.api.repositories[22].archived)
        saved = self.store.load()[11]
        self.assertEqual((saved.mirror_repository_id, saved.mirror_full_name), (23, OLD.full_name))
        self.assertEqual(saved.archived_mirrors, [{"repository_id": 22, "full_name": "me/MIRROR_project__archive_22"}])
        self.assertEqual(saved.platform_objects, {})
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.api.events[0], ("sync", 23, True))
        self.assertEqual(len(self.api.repositories), 2)

    def test_recreated_source_cannot_adopt_old_mirror(self):
        """同名的不同源 ID 不继承旧源的目标及其历史。"""
        recreated = replace(SOURCE, repository_id=99)
        self.api.sources = [(recreated, None)]
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.events, [])
        self.assertEqual(self.store.load()[99].status, "name_conflict")
        self.assertEqual(self.api.repositories, {22: OLD})

    def test_target_id_rechecked_even_when_disabling_actions_is_not_requested(self):
        """同步前列出的目标与实际写入前读取的仓库不是一个 ID 时，拒绝推送。"""
        self.assertEqual(self.run_sync(), 0)
        self.api.events.clear()
        real_lookup = self.api.get_repository
        # 保留首次扫描的旧列表，但在写入边界模拟同名目标已换仓。
        self.api.get_repository = lambda name: (replace(real_lookup(name), repository_id=100)
                                                if name == OLD.full_name else real_lookup(name))
        cfg = replace(SyncConfig(), actions=replace(SyncConfig().actions, disabled=False))
        self.assertEqual(self.run_sync(cfg), 1)
        self.assertNotIn(("push", 23), self.api.events)

    def test_source_deleted_after_promotion_does_not_archive_old(self):
        """源在提升请求返回后变为不可用时，旧库应维持未归档以便续跑。"""
        rename = self.api.rename_repository

        def rename_then_lose_source(repository, name):
            updated = rename(repository, name)
            if name == OLD.name:
                self.api.source_error = 404
            return updated

        self.api.rename_repository = rename_then_lose_source
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories[23].full_name, OLD.full_name)
        self.assertFalse(self.api.repositories[22].archived)

    def test_promoted_refs_must_match_verified_stage_on_retry(self):
        """归档重试时，即使新仓还有分支，也不能接受替换后的不同快照。"""
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.api.archive_error = False
        self.git.remote_snapshot = {"refs/heads/unrelated": "wrong-tip"}
        self.assertEqual(self.run_sync(), 1)
        self.assertFalse(self.api.repositories[22].archived)
        self.assertEqual(self.store.load()[11].mirror_repository_id, 22)

    def test_rollover_restores_explicit_actions_enable_after_publication(self):
        """暂存写入时始终关闭 Actions；单次显式允许的配置在换代后恢复。"""
        cfg = replace(SyncConfig(), actions=replace(SyncConfig().actions, disabled=False))
        self.assertEqual(self.run_sync(cfg), 0)
        self.assertLess(self.api.events.index(("actions", 23, False)), self.api.events.index(("verified", 23)))
        self.assertLess(self.api.events.index(("rename", 23, OLD.name)), self.api.events.index(("actions", 23, True)))

    def test_private_old_mirror_stays_private_after_rollover(self):
        cfg = replace(SyncConfig(), repository=replace(SyncConfig().repository, visibility="public"))
        self.assertEqual(self.run_sync(cfg), 0)
        self.assertTrue(self.api.repositories[23].private)

    def test_removed_archive_does_not_block_bound_active_mirror(self):
        self.assertEqual(self.run_sync(), 0)
        del self.api.repositories[22]
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.api.events[0], ("sync", 23, True))
        self.assertEqual(self.store.load()[11].mirror_repository_id, 23)

    def test_promoted_candidate_is_not_archived_when_source_becomes_unavailable(self):
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.api.archive_error = False
        self.api.source_error = 503
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.events, [])
        self.assertFalse(self.api.repositories[22].archived)

    def test_nonavailable_source_never_creates_or_renames(self):
        # 逐一模拟上游删除、无权限和服务不可用，旧库和原索引绑定必须保持。
        for status in (404, 403, 503):
            with self.subTest(status=status):
                self.api.events.clear()
                self.api.source_error = status
                self.run_sync()
                self.assertEqual(self.api.events, [("sync", 22, True)])
                self.assertEqual(self.store.load()[11].mirror_repository_id, 22)
                self.assertEqual(self.api.repositories, {22: OLD})

    def test_missing_star_preserves_old_mirror_without_creating(self):
        self.api.sources.clear()
        self.api.source_error = 404
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.store.load()[11].status, "source_deleted")
        self.assertEqual(self.api.events, [])

    def test_fetch_failure_before_creation_keeps_old_mirror(self):
        self.git.seed_error = "fetch"
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories, {22: OLD})

    def test_new_source_fetch_failure_creates_no_repository(self):
        self.store.save({})
        self.api.repositories.clear()
        self.git.seed_error = "fetch"
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.events, [])

    def test_failed_verification_reuses_staging_without_renaming_old(self):
        self.git.seed_error = "verify"
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories[22], OLD)
        self.git.seed_error = None
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(len([e for e in self.api.events if e[0] == "create"]), 1)

    def test_archive_failure_recovers_promoted_repository_even_with_stale_index(self):
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories[23].full_name, OLD.full_name)
        self.store.save({11: self.initial})
        self.api.archive_error = False
        self.assertEqual(self.run_sync(), 0)
        self.assertTrue(self.api.repositories[22].archived)
        self.assertEqual(self.store.load()[11].mirror_repository_id, 23)
        self.assertEqual(len([e for e in self.api.events if e[0] == "create"]), 1)

    def test_promotion_failure_recovers_staged_repository_after_old_rename(self):
        self.api.promotion_error = True
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories[22].name, "MIRROR_project__archive_22")
        self.assertFalse(self.api.repositories[22].archived)
        self.api.promotion_error = False
        self.assertEqual(self.run_sync(), 0)
        self.assertEqual(self.store.load()[11].mirror_repository_id, 23)
        self.assertEqual(len([e for e in self.api.events if e[0] == "create"]), 1)

    def test_unmanaged_staging_name_is_not_overwritten(self):
        name = "MIRROR_project__stage_22"
        self.api.repositories[23] = replace(OLD, repository_id=23, name=name,
                                            full_name=f"me/{name}", description="unrelated")
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.events, [("sync", 22, True)])

    def test_index_saved_marker_survives_per_repository_failure(self):
        # 工作流只回写已保存的索引；源失败仍保留返回码 1。
        self.git.seed_error = "fetch"
        with TemporaryDirectory() as directory:
            output_path = Path(directory) / "step-output"
            with patch.dict("os.environ", {"GITHUB_OUTPUT": str(output_path)}):
                self.assertEqual(self.run_sync(), 1)
            self.assertEqual(output_path.read_text().splitlines(), ["index_saved=true"])
        self.assertEqual(self.store.load()[11].status, "error")

    def test_index_save_failure_emits_no_success_marker(self):
        with TemporaryDirectory() as directory:
            output_path = Path(directory) / "step-output"
            with patch.dict("os.environ", {"GITHUB_OUTPUT": str(output_path)}), patch.object(self.store, "save", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    self.run_sync()
            self.assertFalse(output_path.exists())


class RepositoryMutationTests(unittest.TestCase):
    """远端写操作得到不完整或不确定响应时，向同步引擎报告受控 API 错误。"""

    def test_rename_does_not_retry_mutable_path_after_ambiguous_failure(self):
        calls = []

        def transport(method, path, body, headers):
            calls.append((method, path))
            if len(calls) == 1:
                return 503, {}, b'{"message":"uncertain result"}'
            return 301, {}, b'{"message":"moved"}'

        client = GitHubClient("test", request_function=transport, sleep_function=lambda _: None)
        with self.assertRaises(GitHubAPIError) as error:
            client.rename_repository(OLD, "archive")
        self.assertEqual(error.exception.status, 503)
        self.assertEqual(calls, [("PATCH", "/repos/me/MIRROR_project")])

    def test_rename_rejects_invalid_success_response(self):
        client = GitHubClient("test", request_function=lambda *_: (200, {}, b'{}'))
        with self.assertRaises(GitHubAPIError):
            client.rename_repository(OLD, "archive")


class GitScopeTests(unittest.TestCase):
    """用本地 Git 仓库验证真实推送语义，不访问网络。"""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.work = self.root / "working"
        self.destination = self.root / "mirror.git"
        self.git = GitMirror("test-token")
        self.run_git("init", "-q", "-b", "main", str(self.work))
        self.run_git("-C", str(self.work), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "initial")
        self.run_git("-C", str(self.work), "branch", "legacy")
        self.run_git("-C", str(self.work), "tag", "v1")
        self.run_git("clone", "-q", "--bare", str(self.work), str(self.destination))
        self.source = replace(SOURCE, clone_url=str(self.work))
        self.mirror = replace(OLD, clone_url=str(self.destination))

    def run_git(self, *args):
        # 固定 Git 进程只操作测试用的本地路径。
        return subprocess.run(["git", *args], capture_output=True, check=True, text=True).stdout

    def refs(self):
        return self.run_git("-C", str(self.destination), "for-each-ref", "--format=%(refname)").splitlines()

    def test_filtered_sync_preserves_unselected_branch_and_tag(self):
        cfg = GitConfig(branches="default", tags="none", depth="full")
        status, _, _, _ = self.git.sync(self.source, self.mirror, True, DeletionGuardConfig(), cfg)
        self.assertEqual(status, "updated")
        self.assertEqual(self.refs(), ["refs/heads/legacy", "refs/heads/main", "refs/tags/v1"])

    def test_deleted_in_scope_refs_block_push(self):
        self.run_git("-C", str(self.work), "branch", "-D", "legacy")
        self.run_git("-C", str(self.work), "tag", "-d", "v1")
        cfg = GitConfig(branches="all", tags="all", depth="full")
        status, report, _, _ = self.git.sync(self.source, self.mirror, True, DeletionGuardConfig(), cfg)
        self.assertEqual(status, "deletion_guarded")
        self.assertEqual(report.deleted_refs, ("refs/heads/legacy", "refs/tags/v1"))
        self.assertEqual(self.refs(), ["refs/heads/legacy", "refs/heads/main", "refs/tags/v1"])

    def test_disabled_guard_allows_deletion_of_in_scope_refs(self):
        self.run_git("-C", str(self.work), "branch", "-D", "legacy")
        self.run_git("-C", str(self.work), "tag", "-d", "v1")
        cfg = GitConfig(branches="all", tags="all", depth="full")
        status, _, _, _ = self.git.sync(self.source, self.mirror, True, DeletionGuardConfig(enabled=False), cfg)
        self.assertEqual(status, "updated")
        self.assertEqual(self.refs(), ["refs/heads/main"])

    def test_selected_disappeared_refs_are_protected_with_other_readable_refs(self):
        # 配置按名称列出分支和标签；其中部分真的从上游消失时不能被误当成整个源不可用。
        self.run_git("-C", str(self.work), "branch", "-D", "legacy")
        self.run_git("-C", str(self.work), "tag", "-d", "v1")
        cfg = GitConfig(branches=("main", "legacy"), tags=("v1",), depth="full")
        status, report, _, _ = self.git.sync(self.source, self.mirror, True, DeletionGuardConfig(), cfg)
        self.assertEqual(status, "deletion_guarded")
        self.assertEqual(report.deleted_refs, ("refs/heads/legacy", "refs/tags/v1"))

    def test_empty_existing_target_can_be_synchronized(self):
        # 保存索引前中断可能留下空目标；后续按现有目标恢复，不需要再建库。
        target = self.root / "unused.git"
        self.run_git("init", "-q", "--bare", str(target))
        cfg = GitConfig(branches="default", tags="none", depth="full")
        status, _, refs, _ = self.git.sync(self.source, replace(self.mirror, clone_url=str(target)), True, DeletionGuardConfig(), cfg)
        self.assertEqual(status, "updated")
        self.assertIn("refs/heads/main", refs)

    def test_empty_source_does_not_call_target_allocator(self):
        empty = self.root / "empty.git"
        self.run_git("init", "-q", "--bare", str(empty))
        allocated = []
        with self.assertRaises(RuntimeError):
            self.git.seed(replace(SOURCE, clone_url=str(empty)), GitConfig(branches="all"), lambda: allocated.append(True))
        self.assertEqual(allocated, [])

    def test_seed_verifies_branch_and_tag_on_new_remote(self):
        target = self.root / "stage.git"
        self.run_git("init", "-q", "--bare", str(target))
        tip = self.run_git("-C", str(self.work), "rev-parse", "refs/heads/main").strip()
        cfg = GitConfig(branches="default", tags=("v1",), depth=1)
        mirror = replace(self.mirror, clone_url=str(target))
        saved, refs, head = self.git.seed(self.source, cfg, lambda: mirror, {"refs/heads/main": tip})
        self.assertEqual((saved, refs, head), (mirror, {"refs/heads/main": tip}, tip))
        self.assertEqual(self.run_git("-C", str(target), "for-each-ref", "--format=%(refname)").splitlines(),
                         ["refs/heads/main", "refs/tags/v1"])

    def test_seed_does_not_allocate_when_guard_snapshot_changes(self):
        allocated = []
        with self.assertRaisesRegex(RuntimeError, "changed after the deletion check"):
            self.git.seed(self.source, GitConfig(depth="full"), lambda: allocated.append(True), REFS)
        self.assertEqual(allocated, [])

    def test_stage_reseed_prunes_refs_left_by_previous_snapshot(self):
        """重新写入暂存仓时，先前选中的旧分支与标签不应随新快照上线。"""
        self.run_git("-C", str(self.work), "branch", "-D", "legacy")
        self.run_git("-C", str(self.work), "tag", "-d", "v1")
        cfg = GitConfig(branches="all", tags="all", depth="full")
        self.git.seed(self.source, cfg, lambda: self.mirror, exact=True)
        self.assertEqual(self.refs(), ["refs/heads/main"])

    def test_shallow_recovery_uses_only_refs_in_the_snapshot(self):
        """指定分支列表里的已删除引用不应使浅仓补全失败。"""
        self.run_git("-C", str(self.work), "branch", "-D", "legacy")
        self.run_git("-C", str(self.work), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "second")
        target = self.root / "shallow-stage.git"
        self.run_git("init", "-q", "--bare", str(target))
        cfg = GitConfig(branches=("main", "legacy"), tags="none", depth=1)
        self.git.seed(self.source, cfg, lambda: replace(self.mirror, clone_url=str(target)))
        self.assertEqual(self.run_git("-C", str(target), "rev-list", "--count", "main").strip(), "2")

    def test_full_mirror_preserves_writable_non_branch_refs(self):
        """完整模式应复制普通 Git 自定义引用，例如 notes。"""
        self.run_git("-C", str(self.work), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "notes", "add", "-m", "source note")
        cfg = GitConfig(mode="full_mirror", branches="all", tags="all", depth="full")
        self.git.sync(self.source, self.mirror, True, DeletionGuardConfig(), cfg)
        self.assertIn("refs/notes/commits", self.refs())

    def test_guard_disabled_can_push_new_branch_before_default_switch(self):
        """不能在同一次推送中删掉目标当前默认分支，必须先保留它。"""
        self.run_git("-C", str(self.work), "branch", "-m", "main", "next")
        cfg = GitConfig(branches="all", tags="all", depth="full")
        source = replace(self.source, default_branch="next")
        self.git.sync(source, self.mirror, True, DeletionGuardConfig(enabled=False), cfg)
        self.assertIn("refs/heads/next", self.refs())
        self.assertIn("refs/heads/main", self.refs())
        self.run_git("-C", str(self.destination), "symbolic-ref", "HEAD", "refs/heads/next")
        self.git.sync(source, replace(self.mirror, default_branch="next"), True, DeletionGuardConfig(enabled=False), cfg)
        self.assertNotIn("refs/heads/main", self.refs())

    def test_git_lease_rejects_target_ref_change_after_comparison(self):
        """比较后目标被写入新的提交时，不能用过期的比较结果强推。"""
        self.run_git("-C", str(self.work), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "second")
        new = self.run_git("-C", str(self.work), "rev-parse", "refs/heads/main").strip()

        def write_competing_ref():
            self.run_git("-C", str(self.work), "push", "-q", str(self.destination), "main:refs/heads/parallel")
            self.run_git("-C", str(self.destination), "update-ref", "-d", "refs/heads/main")

        cfg = GitConfig(branches="default", depth="full")
        with self.assertRaises(RuntimeError):
            self.git.sync(self.source, self.mirror, True, DeletionGuardConfig(), cfg, write_competing_ref)
        self.assertNotIn("refs/heads/main", self.refs())
        self.assertEqual(self.run_git("-C", str(self.destination), "rev-parse", "parallel").strip(), new)

    def test_wiki_sync_uses_defined_config(self):
        # 本地裸仓替代 Wiki 端点；GitHub Wiki 默认为 master。
        self.run_git("-C", str(self.work), "branch", "master")
        status = self.git.sync_wiki(self.source, self.mirror, False, TimeFilter())
        self.assertEqual(status, "updated")
        self.assertIn("refs/heads/master", self.refs())
