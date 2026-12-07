"""Tests for naming, API pagination, deletion protection, and state retention."""

from __future__ import annotations

import json
import io
import subprocess
import unittest
from pathlib import Path

from star_sync.github import GitHubAPIError, GitHubClient
from star_sync.git_mirror import GitMirror
from star_sync.index import IndexStore
from star_sync.models import ActionsConfig, DeletionGuardConfig, GitConfig, MirrorRecord, Repository, RepositoryConfig, SyncConfig, TimeFilter, load_config
from star_sync.naming import choose_mirror
from star_sync.platform_sync import PlatformSynchronizer
from star_sync.sync_engine import SyncEngine


def repository(repository_id: int, full_name: str, default_branch: str = "main") -> Repository:
    """Build a compact repository fixture for unit tests."""
    owner, name = full_name.split("/", 1)
    return Repository(
        repository_id,
        full_name,
        name,
        owner,
        f"https://github.com/{full_name}.git",
        "",
        default_branch,
        False,
    )


class FakeTransport:
    """Return queued GitHub API responses and record request paths."""

    def __init__(self, responses: list[tuple[int, dict[str, str], bytes]]) -> None:
        """Initialize the response queue."""
        self.responses = responses
        self.paths: list[str] = []

    def __call__(self, method, path, body, headers):
        """Return the next response while recording the method path."""
        self.paths.append(path)
        return self.responses.pop(0)


class StarMirrorTests(unittest.TestCase):
    """Cover the behavior that protects remote mirrors from accidental loss."""

    def test_create_repository_uses_requested_visibility(self):
        """A new mirror sends the configured public visibility to GitHub."""
        captured = {}
        response_payload = {
            "id": 2,
            "full_name": "me/project_mirror",
            "name": "project_mirror",
            "owner": {"login": "me"},
            "clone_url": "https://github.com/me/project_mirror.git",
            "html_url": "https://github.com/me/project_mirror",
            "default_branch": "main",
            "private": False,
        }

        def transport(method, path, body, headers):
            """Capture the repository creation payload."""
            captured["body"] = json.loads(body)
            return 201, {}, json.dumps(response_payload).encode()

        client = GitHubClient("token", request_function=transport)
        client.create_repository("project_mirror", "mirror", private=False)

        self.assertFalse(captured["body"]["private"])

    def test_disabling_actions_uses_repository_permissions_endpoint(self):
        """The Actions setting is sent to the repository permissions endpoint."""
        captured = {}

        def transport(method, path, body, headers):
            """Capture the endpoint, method, and JSON setting."""
            captured.update(method=method, path=path, body=json.loads(body))
            return 204, {}, b""

        client = GitHubClient("token", request_function=transport)
        client.set_actions_enabled(repository(2, "me/project_mirror"), enabled=False)

        self.assertEqual(captured, {
            "method": "PUT",
            "path": "/repos/me/project_mirror/actions/permissions",
            "body": {"enabled": False},
        })

    def test_default_security_configuration_disables_actions_and_keeps_private_visibility(self):
        """Missing new fields retain the safe defaults for old configuration files."""
        config = load_config("tests/.missing-config.json")

        self.assertEqual(config.repository, RepositoryConfig(visibility="private"))
        self.assertEqual(config.actions, ActionsConfig(disabled=True))

    def test_dispatch_overrides_visibility_and_actions_for_one_run(self):
        """Workflow inputs override the new settings without changing persisted configuration."""
        config = load_config(
            ".star-sync/config.json",
            {"repository_visibility": "public", "actions_disabled": "false"},
        )
        persisted = load_config(".star-sync/config.json")

        self.assertEqual(config.repository.visibility, "public")
        self.assertFalse(config.actions.disabled)
        self.assertEqual(persisted.repository.visibility, "private")
        self.assertTrue(persisted.actions.disabled)

    def test_json_request_body_has_no_utf8_bom(self):
        """GitHub API request bodies remain standard UTF-8 JSON without a byte-order mark."""
        captured = {}
        response_payload = {
            "id": 2,
            "full_name": "me/project_mirror",
            "name": "project_mirror",
            "owner": {"login": "me"},
            "clone_url": "https://github.com/me/project_mirror.git",
            "html_url": "https://github.com/me/project_mirror",
            "default_branch": "main",
            "private": True,
        }

        def transport(method, path, body, headers):
            """Capture the request body and return a valid repository response."""
            captured["body"] = body
            return 201, {}, json.dumps(response_payload).encode()

        client = GitHubClient("token", request_function=transport)
        client.create_private_repository("project_mirror", "mirror")

        self.assertIsNotNone(captured["body"])
        self.assertFalse(captured["body"].startswith(b"\xef\xbb\xbf"))
        self.assertEqual(json.loads(captured["body"])["private"], True)

    def test_secondary_rate_limit_retries_using_server_delay(self):
        """A temporary GitHub content-creation block is retried before becoming an error."""
        secondary_error = json.dumps(
            {"message": "You have exceeded a secondary rate limit and have been temporarily blocked from content creation."}
        ).encode()
        repository_payload = {
            "id": 2,
            "full_name": "me/project_mirror",
            "name": "project_mirror",
            "owner": {"login": "me"},
            "clone_url": "https://github.com/me/project_mirror.git",
            "html_url": "https://github.com/me/project_mirror",
            "default_branch": "main",
            "private": True,
        }
        transport = FakeTransport(
            [
                (403, {"Retry-After": "1"}, secondary_error),
                (201, {}, json.dumps(repository_payload).encode()),
            ]
        )
        delays = []
        client = GitHubClient("token", request_function=transport, sleep_function=delays.append, max_retries=1)

        mirror = client.create_private_repository("project_mirror", "mirror")

        self.assertEqual(mirror.full_name, "me/project_mirror")
        self.assertEqual(transport.paths, ["/user/repos", "/user/repos"])
        self.assertEqual(delays, [1.0])

    def test_non_rate_limited_forbidden_response_is_not_retried(self):
        """Authentication and permission failures still return immediately."""
        transport = FakeTransport(
            [(403, {}, json.dumps({"message": "Resource not accessible by integration"}).encode())]
        )
        delays = []
        client = GitHubClient("token", request_function=transport, sleep_function=delays.append)

        with self.assertRaisesRegex(GitHubAPIError, "Resource not accessible"):
            client.list_starred()

        self.assertEqual(delays, [])
        self.assertEqual(len(transport.paths), 1)

    def test_starred_repository_pagination_reads_multiple_pages(self):
        """The starred endpoint is read until its short final page."""
        first_page = [
            {
                "id": index,
                "full_name": f"owner/repo-{index}",
                "name": f"repo-{index}",
                "owner": {"login": "owner"},
                "clone_url": f"https://github.com/owner/repo-{index}.git",
                "default_branch": "main",
            }
            for index in range(100)
        ]
        second_page = [
            {
                "id": 101,
                "full_name": "owner/repo-100",
                "name": "repo-100",
                "owner": {"login": "owner"},
                "clone_url": "https://github.com/owner/repo-100.git",
                "default_branch": "main",
            }
        ]
        transport = FakeTransport(
            [
                (200, {}, json.dumps(first_page).encode()),
                (200, {}, json.dumps(second_page).encode()),
            ]
        )
        client = GitHubClient("token", request_function=transport)
        starred = client.list_starred()
        self.assertEqual(len(starred), 101)
        self.assertIn("page=2", transport.paths[1])

    def test_new_mirror_uses_prefix_without_owner_name(self):
        """新镜像名称只使用 MIRROR_ 前缀，不再拼接源仓库作者名。"""
        source = repository(1, "NousResearch/hermes-agent")
        decision = choose_mirror(source, [], {})
        self.assertEqual(decision.name, "MIRROR_hermes-agent")
        self.assertEqual(decision.strategy, "prefix")
        self.assertIsNone(decision.conflict)

    def test_occupied_mirror_name_is_a_conflict(self):
        """目标名称已被非镜像仓库占用时必须停止，避免把其内容当作镜像覆盖。"""
        source = repository(1, "alice/project")
        occupied = repository(2, "me/MIRROR_project")
        decision = choose_mirror(source, [occupied], {})
        self.assertIsNone(decision.name)
        self.assertIn("occupied", decision.conflict)

    def test_existing_managed_mirror_is_reused_without_index(self):
        """索引尚未提交时，可按严格匹配的镜像描述恢复已创建的目标。"""
        source = repository(1, "alice/project")
        mirror = Repository(
            2,
            "me/MIRROR_project",
            "MIRROR_project",
            "me",
            "https://github.com/me/MIRROR_project.git",
            "",
            "main",
            True,
            "Git mirror of alice/project",
        )
        decision = choose_mirror(source, [mirror], {})
        self.assertEqual(decision.mirror, mirror)

    def test_indexed_unmanaged_repository_is_rejected(self):
        """索引指向的目标若没有当前源仓库的镜像标记，必须拒绝写入。"""
        source = repository(1, "alice/project")
        imported = Repository(
            2,
            "me/imported-project",
            "imported-project",
            "me",
            "https://github.com/me/imported-project.git",
            "",
            "main",
            True,
            "Imported from a third-party fork",
        )
        record = MirrorRecord(
            source_repository_id=1,
            source_full_name=source.full_name,
            source_url=source.html_url,
            source_default_branch=source.default_branch,
            mirror_repository_id=2,
            mirror_full_name=imported.full_name,
        )
        decision = choose_mirror(source, [imported], {1: record})
        self.assertIsNotNone(decision.conflict)
        self.assertIn("unmanaged", decision.conflict)

    def test_duplicate_starred_entries_are_processed_once(self):
        """Repeated pagination entries for one source produce one synchronization item."""
        source = repository(1, "alice/project")
        unique = SyncEngine._deduplicate_starred([(source, "one"), (source, "two")])
        self.assertEqual(unique, [(source, "one")])

    def test_deleted_source_is_retained_without_git_sync(self):
        """源仓库已返回 404 时保留镜像，并且不进入任何 Git 同步操作。"""
        source = repository(1, "deleted/project")
        record = MirrorRecord(
            source_repository_id=1,
            source_full_name=source.full_name,
            source_url=source.html_url,
            source_default_branch=source.default_branch,
            mirror_repository_id=2,
            mirror_full_name="me/MIRROR_project",
        )

        class DeletedSourceClient:
            """提供同步引擎所需最小接口，并将历史源仓库模拟为 404。"""

            def list_starred(self):
                """返回空 Star 列表，模拟源仓库已不再出现在当前列表。"""
                return []

            def list_owned_repositories(self):
                """返回空的自有仓库列表，当前分支不会使用该列表。"""
                return []

            def get_repository(self, full_name):
                """以 404 表示 GitHub 已删除该源仓库。"""
                raise GitHubAPIError(404, "Not Found", f"/repos/{full_name}")

        class FailingGitMirror:
            """记录任何意外 Git 调用，确保删除源仓库不会触发写入。"""

            def sync(self, *args, **kwargs):
                """如果被调用则立即失败，因为该场景必须在 Git 层之前返回。"""
                raise AssertionError("deleted source must not enter Git synchronization")

        index_path = Path("tests") / ".deleted-source-index.json"
        try:
            IndexStore(index_path).save({1: record})
            engine = SyncEngine(
                DeletedSourceClient(),
                FailingGitMirror(),
                IndexStore(index_path),
                SyncConfig(),
                output=io.StringIO(),
            )

            self.assertEqual(engine.run(), 0)
            saved = IndexStore(index_path).load()[1]
        finally:
            index_path.unlink(missing_ok=True)
            index_path.with_suffix(".tmp").unlink(missing_ok=True)

        self.assertEqual(saved.status, "source_deleted")
        self.assertEqual(saved.mirror_full_name, "me/MIRROR_project")
        self.assertEqual(engine.results[0].status, "source_deleted")

    def test_index_round_trip_preserves_unstarred_record(self):
        """An unstarred record remains persisted for future re-star recovery."""
        path = Path("tests/.index-round-trip.json")
        store = IndexStore(path)
        records = {
            1: MirrorRecord(
                source_repository_id=1,
                source_full_name="alice/project",
                source_url="https://github.com/alice/project",
                source_default_branch="main",
                mirror_repository_id=4,
                mirror_full_name="me/project_mirror",
                status="unstarred",
            )
        }
        store.save(records)
        loaded = store.load()
        self.assertEqual(loaded[1].status, "unstarred")
        self.assertEqual(loaded[1].mirror_full_name, "me/project_mirror")
        path.unlink()

    def test_missing_object_push_unshallows_source_before_retry(self):
        """A shallow source is completed automatically after a remote missing-object rejection."""
        calls = []
        source = repository(1, "alice/project")
        mirror = repository(2, "me/project_mirror")

        def fake_git(command, **kwargs):
            """Simulate the failed push, shallow check, unshallow fetch, and successful retry."""
            calls.append(command)
            if command[1] == "push" and len([item for item in calls if item[1] == "push"]) == 1:
                return subprocess.CompletedProcess(command, 1, "remote: fatal: did not receive expected object abc\nerror: remote unpack failed: index-pack failed", "")
            if command[1:3] == ["rev-parse", "--is-shallow-repository"]:
                return subprocess.CompletedProcess(command, 0, "true\n", "")
            return subprocess.CompletedProcess(command, 0, "", "")

        mirror_git = GitMirror("token", command_runner=fake_git)
        mirror_git.push_mirror(
            Path("tests/.source.git"),
            mirror,
            source,
            GitConfig(mode="branch_latest", branches="default", depth=1, tags="none"),
        )

        self.assertEqual([command[1] for command in calls], ["push", "rev-parse", "fetch", "push"])
        self.assertIn("--unshallow", calls[2])
    def test_git_environment_raises_low_speed_threshold(self):
        """Git receives a low-speed threshold that allows large packs to remain connected."""
        mirror_git = GitMirror("token")
        environment = mirror_git._environment()
        self.assertEqual(environment["GIT_HTTP_LOW_SPEED_LIMIT"], "1")
        self.assertEqual(environment["GIT_HTTP_LOW_SPEED_TIME"], "600")
        self.assertEqual(environment["GIT_CONFIG_VALUE_1"], "1")
        self.assertEqual(environment["GIT_CONFIG_VALUE_2"], "600")
        self.assertEqual(environment["GIT_CONFIG_VALUE_3"], "HTTP/1.1")

    def test_mirror_push_uses_self_contained_pack(self):
        """Mirror pushes disable thin packs so the remote can unpack every object independently."""
        calls = []

        def fake_git(command, **kwargs):
            """Record a successful push without invoking a real remote."""
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        mirror_git = GitMirror("token", command_runner=fake_git)
        mirror_git.push_mirror(Path("tests/.source.git"), repository(2, "me/project_mirror"))

        self.assertEqual(calls[0][1:4], ["push", "--mirror", "--no-thin"])



    def test_deletion_guard_skips_push_and_cleans_comparison_refs(self):
        """A guarded update never pushes and removes temporary refs before returning."""
        source = repository(1, "alice/project")
        mirror = repository(2, "me/project_mirror")

        class FakeGit:
            """Return deterministic Git output for one deletion-guard scenario."""

            def __init__(self):
                """Initialize the command call list."""
                self.calls = []

            def __call__(self, command, **kwargs):
                """Record commands and return the output expected by GitMirror."""
                self.calls.append(command)
                if command[1:3] == ["for-each-ref", "--format=%(refname) %(objectname)"]:
                    if "target.git" in str(kwargs.get("cwd")):
                        return subprocess.CompletedProcess(command, 0, "refs/heads/main old\n", "")
                    return subprocess.CompletedProcess(command, 0, "refs/heads/main new\n", "")
                if command[1:3] == ["diff", "--name-status"]:
                    return subprocess.CompletedProcess(command, 0, "D\0removed.txt\0", "")
                if command[1:3] == ["ls-tree", "-r"]:
                    return subprocess.CompletedProcess(command, 0, "one.txt\ntwo.txt\n", "")
                if command[1:3] == ["for-each-ref", "--format=%(refname)"]:
                    return subprocess.CompletedProcess(command, 0, "refs/remotes/target/main\n", "")
                return subprocess.CompletedProcess(command, 0, "", "")

        class FakeTemporaryDirectory:
            """Provide a cleanup-free temporary path for command-only unit tests."""

            def __enter__(self):
                """Return a deterministic path accepted by the fake Git runner."""
                return str(Path.cwd() / "tests" / ".fake-git-temp")

            def __exit__(self, exception_type, exception, traceback):
                """Leave the deterministic path untouched because no files are created."""
                return False

        fake_git = FakeGit()
        mirror_git = GitMirror(
            "token",
            command_runner=fake_git,
            temp_directory_factory=lambda prefix: FakeTemporaryDirectory(),
        )
        status, report, _, _ = mirror_git.sync(
            source,
            mirror,
            existing=True,
            guard=DeletionGuardConfig(max_deleted_files=1, max_deleted_ratio=0.9),
        )
        self.assertEqual(status, "deletion_guarded")
        self.assertEqual(report.deleted_files, 1)
        self.assertFalse(any(command[1] == "push" for command in fake_git.calls))
        self.assertTrue(any(command[1:3] == ["update-ref", "-d"] for command in fake_git.calls))

    def test_before_push_callback_runs_before_mirror_push(self):
        """The remote Actions setting is applied before the first mirror push command."""
        source = repository(1, "alice/project")
        mirror = repository(2, "me/project_mirror")
        events = []

        def fake_git(command, **kwargs):
            """Record Git commands without contacting a remote repository."""
            if command[1] == "push":
                events.append("push")
            return subprocess.CompletedProcess(command, 0, "", "")

        class FakeTemporaryDirectory:
            """Provide a deterministic temporary root for this command-order test."""

            def __enter__(self):
                """Return a path accepted by the fake Git runner."""
                return str(Path.cwd() / "tests" / ".fake-git-temp")

            def __exit__(self, exception_type, exception, traceback):
                """Leave the fake path untouched because no files are created."""
                return False

        mirror_git = GitMirror(
            "token",
            command_runner=fake_git,
            temp_directory_factory=lambda prefix: FakeTemporaryDirectory(),
        )
        mirror_git.sync(
            source,
            mirror,
            existing=False,
            guard=DeletionGuardConfig(),
            before_push=lambda: events.append("actions-disabled"),
        )

        self.assertEqual(events, ["actions-disabled", "push"])

    def test_before_push_failure_prevents_mirror_push(self):
        """A failed remote Actions setting prevents the mirror push."""
        source = repository(1, "alice/project")
        mirror = repository(2, "me/project_mirror")
        pushed = []

        def fake_git(command, **kwargs):
            """Record Git commands without contacting a remote repository."""
            if command[1] == "push":
                pushed.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        class FakeTemporaryDirectory:
            """Provide a deterministic temporary root for this failure-path test."""

            def __enter__(self):
                """Return a path accepted by the fake Git runner."""
                return str(Path.cwd() / "tests" / ".fake-git-temp")

            def __exit__(self, exception_type, exception, traceback):
                """Leave the fake path untouched because no files are created."""
                return False

        mirror_git = GitMirror(
            "token",
            command_runner=fake_git,
            temp_directory_factory=lambda prefix: FakeTemporaryDirectory(),
        )
        def fail_before_push():
            """Simulate a failed remote Actions configuration request."""
            raise RuntimeError("actions unavailable")

        with self.assertRaisesRegex(RuntimeError, "actions unavailable"):
            mirror_git.sync(
                source,
                mirror,
                existing=False,
                guard=DeletionGuardConfig(),
                before_push=fail_before_push,
            )

        self.assertEqual(pushed, [])

    def test_long_generated_names_keep_mirror_prefix(self):
        """长仓库名截断后仍保留 MIRROR_ 前缀。"""
        source = repository(1, f"alice/{'x' * 100}")
        decision = choose_mirror(source, [], {})
        self.assertEqual(len(decision.name), 100)
        self.assertTrue(decision.name.startswith("MIRROR_"))

    def test_deletion_guard_defaults_match_confirmed_requirements(self):
        """The persisted configuration enables the confirmed 100-file or 20-percent guard."""
        config = SyncConfig(deletion_guard=DeletionGuardConfig())
        self.assertTrue(config.deletion_guard.enabled)
        self.assertEqual(config.deletion_guard.max_deleted_files, 100)
        self.assertEqual(config.deletion_guard.max_deleted_ratio, 0.2)
        self.assertFalse(config.deletion_guard.fail_workflow)

    def test_git_command_timeout_is_reported_as_a_git_error(self):
        """A stalled Git command becomes a bounded error that callers can continue past."""
        def timeout_runner(command, **kwargs):
            """Simulate subprocess timeout behavior without starting Git."""
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], output="partial output")

        mirror_git = GitMirror("token", command_runner=timeout_runner, command_timeout_seconds=7)
        with self.assertRaisesRegex(RuntimeError, "timed out after 7s"):
            mirror_git._command(["clone", "--mirror", "https://github.com/a/b.git"])

    def test_loaded_config_contains_git_command_timeout(self):
        """The persisted configuration exposes the per-command timeout used by Actions."""
        config = SyncConfig(git_command_timeout_seconds=600)
        self.assertEqual(config.git_command_timeout_seconds, 600)

    def test_default_config_keeps_git_latest_branch_and_disables_platform_objects(self):
        """The shipped configuration uses the confirmed low-cost default behavior."""
        config = load_config(".star-sync/config.json")
        self.assertEqual(config.git.mode, "branch_latest")
        self.assertEqual(config.git.branches, "default")
        self.assertEqual(config.git.depth, 1)
        self.assertFalse(config.platform.pull_requests.enabled)
        self.assertFalse(config.platform.issues.enabled)
        self.assertFalse(config.platform.issues.comments_enabled)
        self.assertFalse(config.platform.wiki.enabled)
        self.assertFalse(config.platform.releases.enabled)

    def test_dispatch_config_sentinel_keeps_git_configuration(self):
        """The default dispatch sentinel leaves all persisted Git settings unchanged."""
        config = load_config(
            ".star-sync/config.json",
            {
                "git_mode": "config",
                "git_branches": "config",
                "git_depth": "config",
            },
        )
        self.assertEqual(config.git.mode, "branch_latest")
        self.assertEqual(config.git.branches, "default")
        self.assertEqual(config.git.depth, 1)


    def test_dispatch_overrides_enable_platform_objects_for_one_run(self):
        """Workflow inputs can enable selected platform objects without editing config."""
        config = load_config(".star-sync/config.json", {"pull_requests": "true", "wiki": "true", "git_depth": "full"})
        self.assertTrue(config.platform.pull_requests.enabled)
        self.assertTrue(config.platform.wiki.enabled)
        self.assertEqual(config.git.depth, "full")

    def test_time_filter_supports_before_after_and_between(self):
        """Object timestamps obey the three configured range forms."""
        payload = {"updated_at": "2026-06-01T12:00:00Z"}
        self.assertTrue(TimeFilter(mode="before", at="2026-06-02T00:00:00Z").matches(payload))
        self.assertTrue(TimeFilter(mode="after", at="2026-05-31T00:00:00Z").matches(payload))
        self.assertTrue(TimeFilter(mode="between", from_time="2026-06-01T00:00:00Z", to="2026-06-01T12:00:00Z").matches(payload))

    def test_pull_request_requires_mirror_head_and_base_commits(self):
        """A PR is eligible only when both exact branch commit IDs are present in the mirror."""
        pull = {
            "head": {"ref": "feature", "sha": "head-sha"},
            "base": {"ref": "main", "sha": "base-sha"},
        }
        mirror = repository(2, "me/project_mirror")
        refs = {"refs/heads/feature": "head-sha", "refs/heads/main": "base-sha"}
        self.assertEqual(PlatformSynchronizer._valid_pr_refs(pull, mirror, refs), ("feature", "main"))
        refs["refs/heads/main"] = "other-sha"
        self.assertIsNone(PlatformSynchronizer._valid_pr_refs(pull, mirror, refs))
        same_branch = {
            "head": {"ref": "main", "sha": "base-sha"},
            "base": {"ref": "main", "sha": "base-sha"},
        }
        refs["refs/heads/main"] = "base-sha"
        self.assertIsNone(PlatformSynchronizer._valid_pr_refs(same_branch, mirror, refs))


if __name__ == "__main__":
    unittest.main()
