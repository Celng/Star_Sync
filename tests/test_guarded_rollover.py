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
from star_sync.naming import mirror_name, plan_names
from star_sync.platform_sync import PlatformSynchronizer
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
        self.guarded_ids = {22}
        self.sources = [(SOURCE, None)]

    def list_starred(self):
        return self.sources

    def list_owned_repositories(self):
        return list(self.repositories.values())

    def get_repository(self, full_name):
        # 返回当前 Star 对象，允许测试同一仓库 ID 改名或转移后的新路径。
        for source, _ in self.sources:
            if source.full_name == full_name:
                if self.source_error:
                    raise GitHubAPIError(self.source_error, "unavailable", full_name)
                return source
        if full_name == SOURCE.full_name and self.source_error:
            raise GitHubAPIError(self.source_error, "unavailable", full_name)
        if full_name == SOURCE.full_name:
            return SOURCE
        for repo in self.repositories.values():
            if repo.full_name == full_name:
                return repo
        raise GitHubAPIError(404, "unavailable", full_name)

    def get_repository_by_id(self, repository_id):
        """按稳定 ID 查询，模拟 GitHub 在改名后返回实际现名。"""
        if repository_id not in self.repositories:
            raise GitHubAPIError(404, 'unavailable', f'/repositories/{repository_id}')
        return self.repositories[repository_id]

    def create_repository(self, name, description, private=True):
        self.events.append(("create", name, private))
        target = replace(OLD, repository_id=max(self.repositories) + 1, name=name,
                         full_name=f"me/{name}", description=description, private=private)
        self.repositories[target.repository_id] = target
        return target

    def set_actions_enabled(self, repository, enabled):
        self.events.append(("actions", repository.repository_id, enabled))

    def rename_repository(self, repository, name):
        assert not self.repositories[repository.repository_id].archived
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

    def unarchive_repository(self, repository):
        """模拟只读库临时恢复可写，保留 ID 与描述。"""
        target = replace(self.repositories[repository.repository_id], archived=False)
        self.repositories[target.repository_id] = target
        self.events.append(("unarchive", target.repository_id))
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
        if target.repository_id in self.api.guarded_ids:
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

    def test_unchanged_mirror_still_honors_actions_disabled(self):
        """即使文件不变且不推送，也要应用明确要求的 Actions 禁用策略。"""
        unchanged = ("unchanged", DeletionReport(0, 0, 0.0, ()), REFS, "new-tip")
        with patch.object(self.git, "sync", return_value=unchanged):
            self.assertEqual(self.run_sync(), 0)
        self.assertIn(("actions", 22, False), self.api.events)
        self.assertNotIn(("push", 22), self.api.events)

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

    def test_two_rollovers_keep_distinct_archive_ids(self):
        """连续换代保留两个不同的只读仓库，索引按 ID 区分。"""
        self.assertEqual(self.run_sync(), 0)
        self.api.guarded_ids.add(23)
        self.assertEqual(self.run_sync(), 0)
        record = self.store.load()[11]
        self.assertEqual(record.mirror_repository_id, 24)
        self.assertEqual(record.archived_mirrors, [
            {"repository_id": 22, "full_name": "me/MIRROR_project__archive_22"},
            {"repository_id": 23, "full_name": "me/MIRROR_project__archive_23"},
        ])
        self.assertTrue(all(self.api.repositories[repo_id].archived for repo_id in (22, 23)))

    def test_collision_renames_active_and_both_archives(self):
        """同名分流保留已有活动 ID 和两代归档 ID，归档名仍能区分。"""
        self.assertEqual(self.run_sync(), 0)
        self.api.guarded_ids.add(23)
        self.assertEqual(self.run_sync(), 0)
        other = replace(SOURCE, repository_id=12, owner="team", full_name="team/project")
        self.api.sources = [(other, None), (SOURCE, None)]
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        saved = self.store.load()
        self.assertEqual(saved[11].mirror_repository_id, 24)
        self.assertEqual(saved[11].mirror_full_name, "me/MIRROR_project_upstream")
        self.assertEqual(saved[12].mirror_full_name, "me/MIRROR_project_team")
        self.assertEqual(saved[11].archived_mirrors, [
            {"repository_id": 22, "full_name": "me/MIRROR_project__archive_22_upstream"},
            {"repository_id": 23, "full_name": "me/MIRROR_project__archive_23_upstream"},
        ])
        for repo_id in (22, 23):
            self.assertTrue(self.api.repositories[repo_id].archived)
            self.assertNotIn(("push", repo_id), self.api.events)
        self.api.sources.reverse()
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0)
        self.assertFalse(any(event[0] in {"create", "rename", "unarchive"} for event in self.api.events))

    def test_incumbent_vacates_claimed_slot_before_new_name_is_allocated(self):
        """同名分流后的目标恰好是另一个待分流镜像的旧名，先让位再创建。"""
        alice = replace(SOURCE, owner='alice', name='project_team', full_name='alice/project_team')
        bob = replace(alice, repository_id=12, owner='bob', full_name='bob/project_team')
        team = replace(SOURCE, repository_id=13, owner='team', full_name='team/project')
        carol = replace(team, repository_id=14, owner='carol', full_name='carol/project')
        self.api.repositories[22] = replace(OLD, name='MIRROR_project_team', full_name='me/MIRROR_project_team',
                                            description='Git mirror of alice/project_team')
        self.store.save({11: MirrorRecord(11, alice.full_name, '', 'main', 22, 'me/MIRROR_project_team')})
        self.api.sources = [(item, None) for item in (team, bob, carol, alice)]
        self.api.guarded_ids.clear()
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        records = self.store.load()
        self.assertEqual(records[11].mirror_full_name, 'me/MIRROR_project_team_alice')
        self.assertEqual(records[13].mirror_full_name, 'me/MIRROR_project_team')
        self.assertLess(self.api.events.index(('rename', 22, 'MIRROR_project_team_alice')),
                        self.api.events.index(('create', 'MIRROR_project_team', True)))

    def test_deleted_source_does_not_reserve_a_suffix_it_cannot_use(self):
        """不可读旧源保留实际仓库，不能用尚未发生的改名阻塞另一个合法源。"""
        dead = replace(SOURCE, owner='foo', full_name='foo/project')
        same_short = replace(SOURCE, repository_id=12, owner='live', full_name='live/project')
        same_suffix = replace(SOURCE, repository_id=13, owner='x', name='project_foo', full_name='x/project_foo')
        self.api.repositories[22] = replace(OLD, description='Git mirror of foo/project')
        self.store.save({11: MirrorRecord(11, dead.full_name, '', 'main', 22, OLD.full_name)})
        self.api.sources = [(same_suffix, None), (same_short, None)]
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        saved = self.store.load()
        self.assertEqual(saved[11].status, 'source_deleted')
        self.assertEqual(saved[12].mirror_full_name, 'me/MIRROR_project_live')
        self.assertEqual(saved[13].mirror_full_name, 'me/MIRROR_project_foo')
        self.assertEqual(self.api.repositories[22].full_name, OLD.full_name)

    def test_archive_with_conflicting_source_provenance_is_never_reopened(self):
        """即使无后缀的历史库名称不变，归属与已记录源路径冲突时也不能解档。"""
        self.assertEqual(self.run_sync(), 0)
        self.api.repositories[22] = replace(self.api.repositories[22], description='Git mirror of impostor/project')
        other = replace(SOURCE, repository_id=12, owner='team', full_name='team/project')
        self.api.sources.append((other, None))
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 1)
        self.assertTrue(self.api.repositories[22].archived)
        self.assertNotIn(('unarchive', 22), self.api.events)

    def test_observed_skills_and_agent_skills_conflicts_split_all_owners(self):
        """复现线上两个短名组，旧活动库保留 ID，三个新增源各使用自己的所有者后缀。"""
        originals = [('vuejs-ai', 'skills'), ('addyosmani', 'agent-skills')]
        additions = [('trailofbits', 'skills'), ('mattpocock', 'skills'), ('vercel-labs', 'agent-skills')]
        sources = [replace(SOURCE, repository_id=11 + i, owner=owner, name=name, full_name=f'{owner}/{name}')
                   for i, (owner, name) in enumerate(originals + additions)]
        self.api.repositories = {22 + i: replace(OLD, repository_id=22 + i, name=f'MIRROR_{source.name}',
                                                 full_name=f'me/MIRROR_{source.name}',
                                                 description=f'Git mirror of {source.full_name}')
                                 for i, source in enumerate(sources[:2])}
        self.store.save({11 + i: MirrorRecord(11 + i, source.full_name, '', 'main', 22 + i,
                                             f'me/MIRROR_{source.name}') for i, source in enumerate(sources[:2])})
        self.api.guarded_ids.clear()
        self.api.sources = [(source, None) for source in sources[2:] + sources[:2]]
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        records = self.store.load()
        self.assertEqual([records[i].mirror_full_name for i in range(11, 16)], [
            'me/MIRROR_skills_vuejs-ai', 'me/MIRROR_agent-skills_addyosmani',
            'me/MIRROR_skills_trailofbits', 'me/MIRROR_skills_mattpocock', 'me/MIRROR_agent-skills_vercel-labs',
        ])
        self.assertEqual([records[i].mirror_repository_id for i in (11, 12)], [22, 23])

    def test_unstarred_already_renamed_recovers_stale_index(self):
        """远端已改名但索引没落盘时，下一轮仍记录已验证的新活动名。"""
        self.api.repositories[22] = replace(OLD, name='MIRROR_project_upstream',
                                            full_name='me/MIRROR_project_upstream')
        other = replace(SOURCE, repository_id=12, owner='team', full_name='team/project')
        self.api.sources = [(other, None)]
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        record = self.store.load()[11]
        self.assertEqual((record.mirror_full_name, record.name_strategy), ('me/MIRROR_project_upstream', 'owner_suffix'))
        self.assertNotIn(('rename', 22, 'MIRROR_project_upstream'), self.api.events)

    def test_former_source_path_can_get_fresh_mirror_after_transfer(self):
        """不同 ID 的源可用已让出的活动名，但不会继承同路径的前代归档。"""
        transferred = replace(SOURCE, name='toolkit', full_name='upstream/toolkit')
        self.api.sources = [(transferred, None)]
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        restored = replace(SOURCE, repository_id=99)
        self.api.sources.insert(0, (restored, None))
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        records = self.store.load()
        self.assertEqual(records[99].mirror_full_name, OLD.full_name)
        self.assertNotEqual(records[99].mirror_repository_id, 22)
        self.assertEqual(records[99].archived_mirrors, [])
        self.assertTrue(self.api.repositories[22].archived)

    def test_readable_unstarred_incumbent_gets_suffix_without_git_sync(self):
        """仍可读且有历史绑定的取消 Star 镜像也分流，但不重新同步 Git。"""
        self.api.guarded_ids.clear()
        other = replace(SOURCE, repository_id=12, owner="team", full_name="team/project")
        self.api.sources = [(other, None)]
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertEqual(self.api.repositories[22].name, "MIRROR_project_upstream")
        self.assertEqual(self.store.load()[11].status, "unstarred")
        self.assertFalse(any(event[:2] in {("sync", 22), ("push", 22)} for event in self.api.events))

    def test_suffix_archive_retry_rearchives_only_the_history_id(self):
        """重新归档失败后，下一轮不会用可写的历史库替代活动镜像。"""
        self.assertEqual(self.run_sync(), 0)
        other = replace(SOURCE, repository_id=12, owner="team", full_name="team/project")
        self.api.sources.append((other, None))
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories[22].name, "MIRROR_project__archive_22_upstream")
        self.assertFalse(self.api.repositories[22].archived)
        self.api.events.clear()
        self.api.archive_error = False
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertTrue(self.api.repositories[22].archived)
        self.assertEqual(self.store.load()[11].mirror_repository_id, 23)
        self.assertNotIn(("push", 22), self.api.events)
        self.assertFalse(any(event[0] == "unarchive" for event in self.api.events))

    def test_ambiguous_unarchive_response_restores_read_only_before_retry(self):
        """解档实际完成但 REST 报错时，重读不可变 ID 并立即恢复只读，不继续改名。"""
        self.assertEqual(self.run_sync(), 0)
        other = replace(SOURCE, repository_id=12, owner='team', full_name='team/project')
        self.api.sources.append((other, None))
        real_unarchive = self.api.unarchive_repository

        def lost_response(repository):
            """模拟写入已经完成但服务端响应未返回给调用方。"""
            real_unarchive(repository)
            raise GitHubAPIError(503, 'unarchive response lost', repository.full_name)

        self.api.events.clear()
        with patch.object(self.api, 'unarchive_repository', side_effect=lost_response):
            self.assertEqual(self.run_sync(), 1)
        self.assertTrue(self.api.repositories[22].archived)
        self.assertEqual(self.api.repositories[22].name, 'MIRROR_project__archive_22')
        self.assertIn(('archive', 22), self.api.events)
        self.assertNotIn(('push', 22), self.api.events)
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertTrue(self.api.repositories[22].archived)
        self.assertEqual(self.api.repositories[22].name, 'MIRROR_project__archive_22_upstream')

    def test_archive_rename_restores_read_only_even_if_source_is_now_missing(self):
        """已开始历史改名后源消失，仍必须按历史库 ID 恢复只读。"""
        self.assertEqual(self.run_sync(), 0)
        other = replace(SOURCE, repository_id=12, owner='team', full_name='team/project')
        self.api.sources.append((other, None))
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.assertFalse(self.api.repositories[22].archived)
        self.api.archive_error = False
        self.api.sources = []
        self.api.source_error = 404
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertTrue(self.api.repositories[22].archived)
        self.assertIn(('archive', 22), self.api.events)
        self.assertFalse(any(event[0] in ('create', 'push', 'rename', 'unarchive') for event in self.api.events))

    def test_unrelated_advanced_active_does_not_block_archive_rename_recovery(self):
        """索引仍指向前代时，恢复历史改名不把已推进的活动 HEAD 当成暂存树校验。"""
        self.assertEqual(self.run_sync(), 0)
        other = replace(SOURCE, repository_id=12, owner='team', full_name='team/project')
        self.api.sources.append((other, None))
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.store.save({11: self.initial})
        self.git.remote_snapshot = {'refs/heads/main': 'advanced-after-promotion'}
        self.api.archive_error = False
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertTrue(self.api.repositories[22].archived)
        self.assertEqual(self.store.load()[11].mirror_repository_id, 23)
        self.assertNotIn(('verified', 23), self.api.events)

    def test_new_collision_while_rollover_waits_for_promotion_reuses_stage(self):
        """前代已移走后出现同名源，同一暂存仓直接提升至带后缀的活动名。"""
        self.api.promotion_error = True
        self.assertEqual(self.run_sync(), 1)
        self.api.promotion_error = False
        other = replace(SOURCE, repository_id=12, owner="team", full_name="team/project")
        self.api.sources.insert(0, (other, None))
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertEqual(self.api.repositories[23].name, "MIRROR_project_upstream")
        self.assertEqual(len(self.api.repositories), 3)
        self.assertTrue(self.api.repositories[22].archived)

    def test_new_collision_after_promotion_recovers_same_active_id(self):
        """未归档时发生碰撞，不重写快照；补归档后原地给接管库改名。"""
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.api.archive_error = False
        other = replace(SOURCE, repository_id=12, owner="team", full_name="team/project")
        self.api.sources.append((other, None))
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertEqual(self.api.repositories[23].name, "MIRROR_project_upstream")
        self.assertTrue(self.api.repositories[22].archived)
        self.assertEqual(len(self.api.repositories), 3)

    def test_case_only_source_path_change_keeps_existing_mirror(self):
        """GitHub 路径仅大小写变化不触发换代，也不丢失现有绑定。"""
        self.api.guarded_ids.clear()
        self.api.sources = [(replace(SOURCE, owner="Upstream", full_name="Upstream/project"), None)]
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertEqual(self.store.load()[11].mirror_repository_id, 22)
        self.assertFalse(any(event[0] in {"create", "rename", "archive"} for event in self.api.events))

    def test_source_rename_rolls_over_without_pushing_old_mirror(self):
        """同一个源 ID 改了短名，新镜像用新名，旧镜像归档并保留原历史。"""
        renamed = replace(SOURCE, name="toolkit", full_name="upstream/toolkit")
        self.api.sources = [(renamed, None)]
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertTrue(self.api.repositories[22].archived)
        self.assertEqual(self.api.repositories[22].full_name, "me/MIRROR_project__archive_22")
        self.assertEqual(self.store.load()[11].mirror_full_name, "me/MIRROR_toolkit")
        self.assertFalse(any(event[:2] == ("push", 22) for event in self.api.events))
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertEqual(len(self.api.repositories), 2)

    def test_source_transfer_recovers_after_promotion_on_same_target_name(self):
        """转移所有者但不改短名时可以换代，归档失败后不再新建。"""
        transferred = replace(SOURCE, owner="team", full_name="team/project")
        self.api.sources = [(transferred, None)]
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories[23].full_name, OLD.full_name)
        self.assertFalse(self.api.repositories[22].archived)
        self.api.archive_error = False
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertEqual(self.store.load()[11].mirror_repository_id, 23)
        self.assertTrue(self.api.repositories[22].archived)
        self.assertEqual(len(self.api.repositories), 2)

    def test_owner_transfer_recovers_stage_created_before_promotion(self):
        """旧路径的暂存库已建但没提升时，转移所有者后核对同一 ID 并重建凭据。"""
        self.git.seed_error = 'verify'
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories[23].name, 'MIRROR_project__stage_22')
        self.assertFalse(self.api.repositories[22].archived)
        self.git.seed_error = None
        moved = replace(SOURCE, owner='team', full_name='team/project')
        self.api.sources = [(moved, None)]
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertFalse(any(event[0] == 'create' for event in self.api.events))
        self.assertTrue(self.api.repositories[22].archived)
        saved = self.store.load()[11]
        self.assertEqual((saved.source_full_name, saved.mirror_repository_id), ('team/project', 23))

    def test_second_source_transfer_recovers_intermediate_promoted_generation(self):
        """索引仍指向 A，B 已接管但未归档，源再转移到 C 时按不可变 ID 恢复 B。"""
        intermediate = replace(SOURCE, owner='team', full_name='team/project')
        self.api.sources = [(intermediate, None)]
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.api.archive_error = False
        current = replace(SOURCE, owner='another', full_name='another/project')
        self.api.sources = [(current, None)]
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        saved = self.store.load()[11]
        self.assertEqual((saved.source_full_name, saved.mirror_repository_id), ('another/project', 24))
        self.assertEqual([item['repository_id'] for item in saved.archived_mirrors], [22, 23])
        self.assertEqual(saved.archived_source_paths, {'22': 'upstream/project', '23': 'team/project'})

    def test_source_move_finishes_previously_promoted_generation_before_replacement(self):
        """源在上一代已提升、尚未归档时改名，按旧标记补交接再创建新名镜像。"""
        self.api.archive_error = True
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.repositories[23].full_name, OLD.full_name)
        self.api.archive_error = False
        moved = replace(SOURCE, name='toolkit', full_name='upstream/toolkit')
        self.api.sources = [(moved, None)]
        self.api.events.clear()
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())
        self.assertIn(('create', 'MIRROR_toolkit__stage_23', True), self.api.events)
        self.assertLess(self.api.events.index(('archive', 22)), self.api.events.index(('create', 'MIRROR_toolkit__stage_23', True)))
        saved = self.store.load()[11]
        self.assertEqual((saved.mirror_repository_id, saved.mirror_full_name), (24, 'me/MIRROR_toolkit'))
        self.assertEqual([item['repository_id'] for item in saved.archived_mirrors], [22, 23])

    def test_unreadable_renamed_source_does_not_create_or_archive(self):
        """源新路径不可读时，保留旧绑定供下一轮复查。"""
        self.api.sources = [(replace(SOURCE, name="toolkit", full_name="upstream/toolkit"), None)]
        self.api.source_error = 404
        self.assertEqual(self.run_sync(), 1)
        self.assertEqual(self.api.events, [])
        self.assertEqual(self.api.repositories, {22: OLD})
        self.api.source_error = None
        self.assertEqual(self.run_sync(), 0, self.output.getvalue())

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


class OwnerNamingTests(unittest.TestCase):
    """验证整个同名组的命名稳定性及 GitHub 长度约束。"""

    def test_owner_suffix_is_order_independent_and_sticks_after_conflict_disappears(self):
        others = [replace(SOURCE, repository_id=repo_id, owner=owner, full_name=f"{owner}/project")
                  for repo_id, owner in ((12, "team"), (13, "another"))]
        expected = {11: "MIRROR_project_upstream", 12: "MIRROR_project_team", 13: "MIRROR_project_another"}
        self.assertEqual(plan_names([SOURCE, *others], {}, []), expected)
        self.assertEqual(plan_names([*reversed(others), SOURCE], {}, []), expected)
        record = MirrorRecord(11, SOURCE.full_name, "", "main", name_strategy="owner_suffix")
        self.assertEqual(plan_names([SOURCE], {11: record}, []), {11: "MIRROR_project_upstream"})

    def test_length_limit_preserves_owner_and_generation_id(self):
        for old_id in (123, 456):
            name = mirror_name("x" * 100, "upstream", archive_id=old_id)
            self.assertEqual(len(name), 100)
            self.assertTrue(name.startswith("MIRROR_"))
            self.assertTrue(name.endswith(f"__archive_{old_id}_upstream"))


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


class ReleaseSnapshotTests(unittest.TestCase):
    """配置开启 Release 时，不从默认分支伪造缺失的标签。"""

    def test_snapshot_skip_does_not_forget_previously_migrated_pull_request(self):
        """在快照模式暂时跳过 PR 时，保留显式历史模式曾记录的目标编号。"""
        class PullAPI:
            """没有真实匹配分支时只能读取 PR，不能伪造链接或创建目标对象。"""
            def list_pull_requests(self, source):
                return [{"id": 12, "head": {"ref": "topic", "sha": "upstream-sha"},
                         "base": {"ref": "main", "sha": "upstream-main"}}]

        cfg = SyncConfig().platform
        cfg = replace(cfg, pull_requests=replace(cfg.pull_requests, enabled=True))
        record = MirrorRecord(11, SOURCE.full_name, '', 'main',
                              platform_objects={'pr:12': {'target_id': 34, 'status': 'migrated'}})
        PlatformSynchronizer(PullAPI()).sync(SOURCE, OLD, record, cfg, REFS)
        saved = record.platform_objects['pr:12']
        self.assertEqual((saved['status'], saved.get('target_id')), ('skipped_invalid_code_relation', 34))

    def test_tag_lookup_uses_exact_encoded_ref_and_rejects_other_refs(self):
        """附注标签使用标签对象 ID；同前缀的引用不能冒充完整标签名。"""
        calls = []
        oid = 'a' * 40
        ref = 'refs/tags/release/v1'

        def request(method, path, body, headers):
            """替换 REST 传输，捕获请求路径并返回标签对象。"""
            calls.append((method, path))
            payload = f'{{"ref":"{ref}","object":{{"type":"tag","sha":"{oid}"}}}}'
            return 200, {}, payload.encode('utf-8')

        client = GitHubClient('test', request_function=request)
        self.assertEqual(client.tag_object_id(OLD, 'release/v1'), oid)
        self.assertEqual(calls, [('GET', '/repos/me/MIRROR_project/git/ref/tags/release%2Fv1')])
        ref = 'refs/tags/release/v12'
        with self.assertRaisesRegex(GitHubAPIError, 'invalid Git tag reference response'):
            client.tag_object_id(OLD, 'release/v1')

    def test_failed_tag_lookup_retains_existing_release_binding(self):
        """标签查询暂时失败时保留原映射，恢复后更新原 Release，而不是重新创建。"""
        class ReleaseAPI:
            """只模拟本轮标签读取失败；本轮不应调用任何写方法。"""
            def list_releases(self, source):
                return [{"id": 101, "tag_name": "v1"}]

            def tag_object_id(self, repository, tag):
                raise GitHubAPIError(503, "temporarily unavailable", "/git/ref/tags/v1")

        cfg = SyncConfig().platform
        cfg = replace(cfg, releases=replace(cfg.releases, enabled=True))
        record = MirrorRecord(11, SOURCE.full_name, "", "main",
                              platform_objects={"release:101": {"target_id": 102, "status": "migrated"}})
        PlatformSynchronizer(ReleaseAPI()).sync(SOURCE, OLD, record, cfg, REFS)
        saved = record.platform_objects["release:101"]
        self.assertEqual((saved["status"], saved.get("target_id")), ("error", 102))

    def test_missing_or_different_mirror_tag_does_not_create_release(self):
        class ReleaseAPI:
            """模拟源标签存在而镜像可能缺失或指向另一对象。"""
            def __init__(self, mirror_tag):
                self.mirror_tag = mirror_tag
                self.created = []

            def list_releases(self, source):
                return [{"id": 101, "tag_name": "release/v1", "target_commitish": "main"}]

            def tag_object_id(self, repository, tag):
                return "source-tag" if repository.repository_id == 11 else self.mirror_tag

            def create_release(self, target, payload):
                self.created.append(payload)
                return {"id": 102}

        cfg = SyncConfig().platform
        cfg = replace(cfg, releases=replace(cfg.releases, enabled=True))
        for tag in (None, "different-tag", "source-tag"):
            with self.subTest(tag=tag):
                api = ReleaseAPI(tag)
                record = MirrorRecord(11, SOURCE.full_name, "", "main")
                PlatformSynchronizer(api).sync(SOURCE, OLD, record, cfg, REFS)
                if tag == "source-tag":
                    self.assertEqual(len(api.created), 1)
                    self.assertEqual(api.created[0]["tag_name"], "release/v1")
                    self.assertEqual(record.platform_objects["release:101"]["status"], "migrated")
                else:
                    self.assertEqual(api.created, [])
                    self.assertEqual(record.platform_objects["release:101"]["status"], "skipped_unverified_tag")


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

    def test_mirror_git_clears_control_checkout_authorization_header(self):
        """控制仓保留自身认证配置，但镜像 Git 命令覆盖它，不改写控制仓配置。"""
        header = "http.https://github.com/.extraheader"
        checkout_header = "AUTHORIZATION: basic checkout-token"
        self.run_git("-C", str(self.work), "config", "--local", header, checkout_header)
        values = self.git._command(["config", "--get-all", header], cwd=self.work).splitlines()
        self.assertEqual(values[-1], "")
        self.assertEqual(self.run_git("-C", str(self.work), "config", "--local", header).strip(), checkout_header)

    def test_exact_history_keeps_upstream_tip_and_skips_unchanged_push(self):
        """历史模式首次保留源提交；第二次完全相同时不调用任何推送。"""
        self.run_git("-C", str(self.work), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                     "commit", "--allow-empty", "-qm", "upstream history")
        tip = self.run_git("-C", str(self.work), "rev-parse", "main").strip()
        config = GitConfig(mode="branch_history", depth="full", tags="all")
        self.git.sync(self.source, self.mirror, True, DeletionGuardConfig(), config)
        self.assertEqual(self.run_git("-C", str(self.destination), "rev-parse", "main").strip(), tip)
        with patch.object(self.git, "push_mirror", side_effect=AssertionError("unchanged refs were pushed")):
            status, _, _, head = self.git.sync(self.source, self.mirror, True, DeletionGuardConfig(), config)
        self.assertEqual((status, head), ("unchanged", tip))

    def test_depth_one_updates_changed_files_in_a_mirror_owned_commit(self):
        """默认更新整份替换变化的二进制和子目录，保留镜像原历史。"""
        self.run_git('-C', str(self.work), 'config', 'user.name', 'Test')
        self.run_git('-C', str(self.work), 'config', 'user.email', 'test@example.invalid')
        (self.work / 'module').mkdir()
        (self.work / 'module' / 'data.bin').write_bytes(b'\0old\xff')
        (self.work / 'stable.txt').write_bytes(b'unchanged')
        self.run_git('-C', str(self.work), 'add', '.')
        self.run_git('-C', str(self.work), 'commit', '-qm', 'baseline')
        old = self.run_git('-C', str(self.work), 'rev-parse', 'main').strip()
        self.run_git('-C', str(self.work), 'push', '-q', str(self.destination), 'main')
        # 源连续推进两次；深度 1 快照仅发布最终树，不补全中间的源提交。
        self.run_git('-C', str(self.work), 'commit', '--allow-empty', '-qm', 'source history')
        intermediate = self.run_git('-C', str(self.work), 'rev-parse', 'main').strip()
        (self.work / 'module' / 'data.bin').write_bytes(b'\0replacement\xfe')
        (self.work / 'module' / 'new.txt').write_bytes(b'new')
        self.run_git('-C', str(self.work), 'add', '.')
        self.run_git('-C', str(self.work), 'commit', '-qm', 'new source tree')
        remote = replace(self.source, clone_url=self.work.as_uri())
        mirror = replace(self.mirror, clone_url=self.destination.as_uri())
        cfg = GitConfig()
        self.git.sync(remote, mirror, True, DeletionGuardConfig(), cfg)
        published = self.run_git('-C', str(self.destination), 'rev-parse', 'main', 'main^', 'main^{tree}').splitlines()
        source_head, source_tree = self.run_git('-C', str(self.work), 'rev-parse', 'main', 'main^{tree}').splitlines()
        self.assertNotEqual(published[0], source_head)
        self.assertEqual(published[1:], [old, source_tree])
        self.assertNotIn(intermediate, self.run_git('-C', str(self.destination), 'rev-list', 'main').splitlines())
        # 源 SHA 推进而树不变时，不生成镜像提交或发起推送，但仍返回最新源引用。
        self.run_git('-C', str(self.work), 'commit', '--allow-empty', '-qm', 'same source tree')
        next_tip = self.run_git('-C', str(self.work), 'rev-parse', 'main').strip()
        with patch.object(self.git, 'push_mirror', side_effect=AssertionError('unchanged tree was pushed')):
            status, _, refs, head = self.git.sync(remote, mirror, True, DeletionGuardConfig(), cfg)
        self.assertEqual((status, head), ('unchanged', published[0]))
        self.assertEqual(refs.source_refs, {'refs/heads/main': next_tip})
        # 上游再次修改文件时，镜像继续接在上一条合成提交之后。
        (self.work / 'module' / 'data.bin').write_bytes(b'\0next\xfd')
        self.run_git('-C', str(self.work), 'commit', '-qam', 'another source tree')
        self.assertEqual(self.git.sync(remote, mirror, True, DeletionGuardConfig(), cfg)[0], 'updated')
        self.assertEqual(self.run_git('-C', str(self.destination), 'rev-parse', 'main^').strip(), published[0])

    def test_unchanged_snapshot_branches_do_not_dilute_the_deletion_guard(self):
        """未变分支即使源与镜像 SHA 不同，也不能稀释实际变更分支的删除比例。"""
        self.run_git('-C', str(self.work), 'config', 'user.name', 'Test')
        self.run_git('-C', str(self.work), 'config', 'user.email', 'test@example.invalid')
        for i in range(6):
            (self.work / f'stable{i}').write_text('unchanged', encoding='utf-8')
        self.run_git('-C', str(self.work), 'add', '.')
        self.run_git('-C', str(self.work), 'commit', '-qm', 'large unchanged branch')
        self.run_git('-C', str(self.work), 'switch', '-q', 'legacy')
        (self.work / 'sole-file').write_text('to be removed', encoding='utf-8')
        self.run_git('-C', str(self.work), 'add', '.')
        self.run_git('-C', str(self.work), 'commit', '-qm', 'small branch')
        source = replace(self.source, clone_url=self.work.as_uri())
        mirror = replace(self.mirror, clone_url=self.destination.as_uri())
        config = GitConfig(branches='all')
        self.git.seed(source, config, lambda: mirror)
        self.run_git('-C', str(self.work), 'rm', '-q', 'sole-file')
        self.run_git('-C', str(self.work), 'commit', '-qm', 'delete sole file')
        status, report, _, _ = self.git.sync(source, mirror, True, DeletionGuardConfig(), config)
        self.assertEqual((status, report.deleted_files, report.old_files), ('deletion_guarded', 1, 1))
        self.assertEqual(report.affected_refs, ('refs/heads/legacy',))

    def test_depth_one_deletes_files_only_after_guard_allows(self):
        """真实文件删除过阈值时不写入；关闭保护后删除有效，未选中分支及标签保留。"""
        self.run_git('-C', str(self.work), 'config', 'user.name', 'Test')
        self.run_git('-C', str(self.work), 'config', 'user.email', 'test@example.invalid')
        (self.work / 'obsolete.txt').write_bytes(b'obsolete')
        self.run_git('-C', str(self.work), 'add', '.')
        self.run_git('-C', str(self.work), 'commit', '-qm', 'baseline with file')
        self.run_git('-C', str(self.work), 'push', '-q', str(self.destination), 'main')
        self.run_git('-C', str(self.work), 'rm', '-q', 'obsolete.txt')
        self.run_git('-C', str(self.work), 'commit', '-qm', 'remove file')
        source = replace(self.source, clone_url=self.work.as_uri())
        mirror = replace(self.mirror, clone_url=self.destination.as_uri())
        guard = DeletionGuardConfig(max_deleted_files=1)
        status, report, _, _ = self.git.sync(source, mirror, True, guard, GitConfig())
        self.assertEqual((status, report.deleted_files), ('deletion_guarded', 1))
        self.assertEqual(self.run_git('-C', str(self.destination), 'ls-tree', '--name-only', 'main').splitlines(), ['obsolete.txt'])
        status, _, _, _ = self.git.sync(source, mirror, True, replace(guard, enabled=False), GitConfig())
        self.assertEqual(status, 'updated')
        self.assertEqual(self.run_git('-C', str(self.destination), 'ls-tree', '--name-only', 'main'), '')
        self.assertEqual(self.refs(), ['refs/heads/legacy', 'refs/heads/main', 'refs/tags/v1'])

    def test_depth_one_seeds_only_the_current_tree(self):
        """首次创建的默认镜像提交没有上游历史父提交。"""
        self.run_git('-C', str(self.work), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                     'commit', '--allow-empty', '-qm', 'later source revision')
        target = self.root / 'snapshot.git'
        self.run_git('init', '-q', '--bare', '-b', 'main', str(target))
        cfg = GitConfig()
        source = replace(self.source, clone_url=self.work.as_uri())
        mirror = replace(self.mirror, clone_url=target.as_uri())
        _, _, head = self.git.seed(source, cfg, lambda: mirror)
        self.assertEqual(self.run_git('-C', str(target), 'rev-list', '--count', 'main').strip(), '1')
        self.assertNotEqual(head, self.run_git('-C', str(self.work), 'rev-parse', 'main').strip())
        self.assertEqual(self.run_git('-C', str(target), 'rev-parse', 'main^{tree}'),
                         self.run_git('-C', str(self.work), 'rev-parse', 'main^{tree}'))

    def test_filtered_sync_preserves_unselected_branch_and_tag(self):
        # 实际推进受选分支，确保未选中的名字是在有推送时仍被保留。
        self.run_git("-C", str(self.work), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                     "commit", "--allow-empty", "-qm", "selected main changed")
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

    def test_content_stage_reuses_verified_tree_and_records_published_not_source_sha(self):
        """真实浅仓重试复用暂存提交；凭据和索引分开使用镜像 SHA 与源 SHA。"""
        target = self.root / 'resumable-stage.git'
        self.run_git('init', '-q', '--bare', '-b', 'main', str(target))
        source = replace(self.source, clone_url=self.work.as_uri())
        mirror = replace(self.mirror, clone_url=target.as_uri())
        source_head = self.run_git('-C', str(self.work), 'rev-parse', 'main').strip()
        guard_refs = {'refs/heads/main': source_head}
        receipts = []

        def record_snapshot(candidate, refs):
            """记录生产适配器实际传给持久化步骤的引用。"""
            receipts.append(dict(refs))
            return candidate

        _, published, head = self.git.seed(source, GitConfig(), lambda: mirror, guard_refs,
                                           exact=True, record_snapshot=record_snapshot)
        self.assertNotEqual(head, source_head)
        self.assertEqual(published.source_refs, guard_refs)
        self.assertEqual(receipts, [{'refs/heads/main': head}])
        with patch.object(self.git, 'push_mirror', side_effect=AssertionError('verified stage was pushed again')):
            _, again, again_head = self.git.seed(source, GitConfig(), lambda: mirror, guard_refs,
                                               exact=True, record_snapshot=record_snapshot)
        self.assertEqual((again_head, again.source_refs, receipts[-1]), (head, guard_refs, receipts[0]))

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
        cfg = GitConfig(mode="branch_history", branches=("main", "legacy"), tags="none", depth=1)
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
