"""Tests for naming, API pagination, deletion protection, and state retention."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from star_sync.github import GitHubClient
from star_sync.git_mirror import GitMirror
from star_sync.index import IndexStore
from star_sync.models import DeletionGuardConfig, MirrorRecord, Repository, SyncConfig
from star_sync.naming import choose_mirror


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

    def test_owner_prefixed_name_is_used_for_non_tool_collision(self):
        """A repository already using the plain suffix gets a safe fallback name."""
        source = repository(1, "alice/project")
        occupied = repository(2, "me/project_mirror")
        decision = choose_mirror(source, [occupied], {})
        self.assertEqual(decision.name, "alice_project_mirror")
        self.assertEqual(decision.strategy, "owner_prefixed")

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

    def test_long_generated_names_keep_mirror_suffix(self):
        """Long source names are shortened without dropping the required suffix."""
        source = repository(1, f"alice/{'x' * 100}")
        decision = choose_mirror(source, [], {})
        self.assertEqual(len(decision.name), 100)
        self.assertTrue(decision.name.endswith("_mirror"))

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


if __name__ == "__main__":
    unittest.main()

