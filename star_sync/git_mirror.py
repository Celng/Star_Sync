"""Git operations for complete, authenticated mirror synchronization."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .models import DeletionGuardConfig, DeletionReport, GitConfig, Repository, TimeFilter


class GitCommandError(RuntimeError):
    """Represent a failed Git command without exposing credentials."""

    def __init__(self, command: list[str], output: str) -> None:
        """Store a safe command display and truncated output."""
        display = " ".join(command[:3])
        super().__init__(f"Git command failed: {display}: {output[:300]}")
        self.command = command
        self.output = output


CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


class GitMirror:
    """Clone, compare, and push complete Git mirrors using temporary directories."""

    def __init__(
        self,
        token: str,
        command_runner: CommandRunner | None = None,
        temp_directory_factory=None,
        command_timeout_seconds: int = 600,
    ) -> None:
        """Initialize the Git adapter with a token-backed credential helper."""
        if not token:
            raise ValueError("Git token must not be empty")
        if command_timeout_seconds <= 0:
            raise ValueError("Git command timeout must be positive")
        self.token = token
        self._run = command_runner or subprocess.run
        self._temporary_directory = temp_directory_factory or tempfile.TemporaryDirectory
        self.command_timeout_seconds = command_timeout_seconds
    def _environment(self) -> dict[str, str]:
        """Build a Git environment whose credential helper reads the token at runtime."""
        environment = os.environ.copy()
        environment["STAR_SYNC_TOKEN"] = self.token
        environment["GIT_TERMINAL_PROMPT"] = "0"
        # These transport limits convert a stalled GitHub transfer into a bounded failure.
        # GitHub can deliver large shallow packs below 1 KiB/s for longer than one minute.
        # Keep a very low abort threshold and let the command timeout handle a genuinely stalled transfer.
        environment["GIT_HTTP_LOW_SPEED_LIMIT"] = "1"
        environment["GIT_HTTP_LOW_SPEED_TIME"] = "600"
        environment["GIT_CONFIG_COUNT"] = "4"
        environment["GIT_CONFIG_KEY_0"] = "credential.helper"
        environment[
            "GIT_CONFIG_VALUE_0"
        ] = '!f() { echo username=x-access-token; echo password="$STAR_SYNC_TOKEN"; }; f'
        environment["GIT_CONFIG_KEY_1"] = "http.lowSpeedLimit"
        environment["GIT_CONFIG_VALUE_1"] = "1"
        environment["GIT_CONFIG_KEY_2"] = "http.lowSpeedTime"
        environment["GIT_CONFIG_VALUE_2"] = "600"
        environment["GIT_CONFIG_KEY_3"] = "http.version"
        environment["GIT_CONFIG_VALUE_3"] = "HTTP/1.1"
        return environment

    def _command(self, args: list[str], cwd: Path | None = None) -> str:
        """Run one Git command with captured output and a sanitized failure path."""
        try:
            completed = self._run(
                ["git", *args],
                cwd=str(cwd) if cwd else None,
                env=self._environment(),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=self.command_timeout_seconds,
            )
        except subprocess.TimeoutExpired as error:
            output = error.output or error.stdout or "command timed out"
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            raise GitCommandError(args, f"timed out after {self.command_timeout_seconds}s: {output}") from error
        if completed.returncode != 0:
            raise GitCommandError(args, completed.stdout or "no output")
        return completed.stdout or ""

    @staticmethod
    def _remote_url(repository: Repository) -> str:
        """Return the public Git URL while leaving authentication to Git's helper."""
        return repository.clone_url or f"https://github.com/{repository.full_name}.git"

    def clone_mirror(self, repository: Repository, destination: Path) -> None:
        """Clone all refs from a source or target repository into a bare mirror directory."""
        self._command(["clone", "--mirror", self._remote_url(repository), str(destination)])

    def _source_branches(self, repository: Repository, config: GitConfig) -> list[str]:
        """Resolve the configured branch selector against the source repository's refs."""
        if isinstance(config.branches, tuple):
            return list(config.branches)
        if config.branches == "default":
            return [repository.default_branch]
        if config.branches == "all":
            output = self._command(["ls-remote", "--heads", self._remote_url(repository)])
            return [line.split("refs/heads/", 1)[1] for line in output.splitlines() if "refs/heads/" in line]
        return [str(config.branches)]

    def _fetch_source(self, repository: Repository, destination: Path, config: GitConfig | None) -> None:
        """Create a source bare repository and fetch only the configured refs when requested."""
        if config is None or (
            config.mode == "full_mirror"
            and config.branches == "all"
            and config.tags == "all"
        ):
            self.clone_mirror(repository, destination)
            return
        self._command(["init", "--bare", str(destination)])
        branches = self._source_branches(repository, config)
        depth = config.depth if config.depth != "full" else None
        for branch in branches:
            refspec = f"+refs/heads/{branch}:refs/heads/{branch}"
            fetch_args = ["fetch"]
            if config.tags == "none" or isinstance(config.tags, tuple):
                fetch_args.append("--no-tags")
            if depth is not None:
                fetch_args.extend(["--depth", str(depth)])
            fetch_args.extend([self._remote_url(repository), refspec])
            self._command(fetch_args, cwd=destination)
        if config.tags == "all":
            fetch_args = ["fetch"]
            if depth is not None:
                fetch_args.extend(["--depth", str(depth)])
            fetch_args.extend([self._remote_url(repository), "+refs/tags/*:refs/tags/*"])
            self._command(fetch_args, cwd=destination)
        elif isinstance(config.tags, tuple):
            for tag in config.tags:
                self._command(
                    ["fetch", self._remote_url(repository), f"+refs/tags/{tag}:refs/tags/{tag}"],
                    cwd=destination,
                )

    def push_mirror(
        self,
        source_directory: Path,
        mirror: Repository,
        source: Repository | None = None,
        git_config: GitConfig | None = None,
    ) -> None:
        """Push every source ref and recover shallow-pack object failures before retrying."""
        push_args = ["push", "--mirror", "--no-thin", self._remote_url(mirror)]
        try:
            self._push_with_transport_retries(push_args, source_directory)
        except GitCommandError as first_error:
            # A shallow source can contain a tip commit whose parents are absent locally.
            # GitHub may reject that pack with an expected-object/index-pack error.
            if source is not None and self._is_missing_object_failure(first_error):
                self._complete_shallow_source(source_directory, source, git_config)
                self._push_with_transport_retries(push_args, source_directory)
                return

            self._command(
                [
                    "fetch",
                    "--prune",
                    "--no-tags",
                    self._remote_url(mirror),
                    "+refs/heads/*:refs/remotes/target/*",
                ],
                cwd=source_directory,
            )
            self._remove_refs(source_directory, "refs/remotes/target/")
            try:
                self._push_with_transport_retries(push_args, source_directory)
            except GitCommandError:
                raise first_error

    def _push_with_transport_retries(self, push_args: list[str], source_directory: Path) -> None:
        """Retry transient low-speed HTTP failures before returning a push error."""
        attempts = 3
        for attempt in range(attempts):
            try:
                self._command(push_args, cwd=source_directory)
                return
            except GitCommandError as error:
                if attempt == attempts - 1 or not self._is_transient_push_failure(error):
                    raise
                time.sleep(5 * (attempt + 1))

    @staticmethod
    def _is_transient_push_failure(error: GitCommandError) -> bool:
        """Identify HTTP transport failures that can succeed on a fresh pack upload."""
        output = error.output.lower()
        return any(
            marker in output
            for marker in (
                "curl 28",
                "rpc failed",
                "unexpected disconnect",
                "sideband packet",
                "connection reset",
            )
        )

    @staticmethod
    def _is_missing_object_failure(error: GitCommandError) -> bool:
        """Identify the remote receive-pack failures caused by an incomplete object set."""
        output = error.output.lower()
        return (
            "did not receive expected object" in output
            or "index-pack failed" in output
            or "shallow update not allowed" in output
        )

    def _complete_shallow_source(
        self,
        source_directory: Path,
        source: Repository,
        git_config: GitConfig | None,
    ) -> None:
        """Complete selected shallow refs so GitHub receives every parent object it needs."""
        shallow_state = self._command(["rev-parse", "--is-shallow-repository"], cwd=source_directory).strip()
        if shallow_state != "true":
            raise RuntimeError("remote rejected a complete Git repository with a missing-object error")

        if git_config is None:
            branches = [source.default_branch]
            tag_refspecs: list[str] = []
        else:
            branches = self._source_branches(source, git_config)
            if git_config.tags == "all":
                tag_refspecs = ["+refs/tags/*:refs/tags/*"]
            elif isinstance(git_config.tags, tuple):
                tag_refspecs = [f"+refs/tags/{tag}:refs/tags/{tag}" for tag in git_config.tags]
            else:
                tag_refspecs = []

        refspecs = [f"+refs/heads/{branch}:refs/heads/{branch}" for branch in branches]
        self._command(
            ["fetch", "--unshallow", "--no-tags", self._remote_url(source), *refspecs, *tag_refspecs],
            cwd=source_directory,
        )

    def ref_summary(self, source_directory: Path, default_branch: str) -> tuple[dict[str, str], str | None]:
        """Return branch heads and the default branch head from a mirror directory."""
        output = self._command(
            ["for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/"],
            cwd=source_directory,
        )
        refs: dict[str, str] = {}
        for line in output.splitlines():
            ref_name, object_name = line.split(" ", 1)
            refs[ref_name] = object_name
        head = refs.get(f"refs/heads/{default_branch}")
        return refs, head

    def deletion_report(self, source_directory: Path, target_directory: Path) -> DeletionReport:
        """Compare changed branch trees and count deleted files while honoring renames."""
        source_refs = self._branch_refs(source_directory)
        target_refs = self._branch_refs(target_directory)
        deleted_files = 0
        old_files = 0
        affected_refs: list[str] = []

        # This loop examines each branch that exists in both mirrors and changed since the last push.
        for ref_name, source_object in source_refs.items():
            target_object = target_refs.get(ref_name)
            if not target_object or target_object == source_object:
                continue
            diff_output = self._command(
                ["diff", "--name-status", "-M", "-z", target_object, source_object],
                cwd=source_directory,
            )
            branch_deleted = self._count_deleted_paths(diff_output)
            branch_old_files = self._file_count(source_directory, target_object)
            if branch_deleted:
                affected_refs.append(ref_name)
            deleted_files += branch_deleted
            old_files += branch_old_files

        ratio = deleted_files / old_files if old_files else 0.0
        return DeletionReport(
            deleted_files=deleted_files,
            old_files=old_files,
            deleted_ratio=ratio,
            affected_refs=tuple(affected_refs),
        )

    def _branch_refs(self, directory: Path) -> dict[str, str]:
        """Read branch names and object IDs from a bare mirror."""
        output = self._command(
            ["for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/"],
            cwd=directory,
        )
        refs: dict[str, str] = {}
        for line in output.splitlines():
            if line.strip():
                ref_name, object_name = line.split(" ", 1)
                refs[ref_name] = object_name
        return refs

    @staticmethod
    def _count_deleted_paths(diff_output: str) -> int:
        """Count only deletion records in Git's NUL-delimited name-status output."""
        parts = diff_output.split("\0")
        deleted = 0
        index = 0
        # This loop consumes each status record and its path fields without counting rename destinations as deletions.
        while index < len(parts):
            status = parts[index]
            index += 1
            if not status:
                continue
            if status.startswith("D"):
                deleted += 1
                index += 1
            elif status.startswith("R") or status.startswith("C"):
                index += 2
            else:
                index += 1
        return deleted

    def _file_count(self, directory: Path, object_name: str) -> int:
        """Count files in one Git tree for deletion-ratio calculation."""
        output = self._command(["ls-tree", "-r", "--name-only", object_name], cwd=directory)
        return sum(1 for line in output.splitlines() if line)
    def _remove_refs(self, directory: Path, prefix: str) -> None:
        """Remove temporary comparison refs before a mirror push can enumerate them."""
        output = self._command(
            ["for-each-ref", "--format=%(refname)", prefix],
            cwd=directory,
        )
        for ref_name in output.splitlines():
            if ref_name:
                self._command(["update-ref", "-d", ref_name], cwd=directory)

    def sync(
        self,
        source: Repository,
        mirror: Repository,
        existing: bool,
        guard: DeletionGuardConfig,
        git_config: GitConfig | None = None,
        before_push: Callable[[], None] | None = None,
    ) -> tuple[str, DeletionReport, dict[str, str], str | None]:
        """Prepare, guard, and push one configured mirror update."""
        with self._temporary_directory(prefix="star-sync-") as temporary_directory:
            root = Path(temporary_directory)
            source_directory = root / "source.git"
            target_directory = root / "target.git"
            self._fetch_source(source, source_directory, git_config)
            report = DeletionReport(0, 0, 0.0, ())
            if existing:
                self.clone_mirror(mirror, target_directory)
                self._command(
                    [
                        "fetch",
                        "--no-tags",
                        self._remote_url(mirror),
                        "+refs/heads/*:refs/remotes/target/*",
                    ],
                    cwd=source_directory,
                )
                report = self.deletion_report(source_directory, target_directory)
                self._remove_refs(source_directory, "refs/remotes/target/")
                if guard.enabled and (
                    report.deleted_files >= guard.max_deleted_files
                    or report.deleted_ratio >= guard.max_deleted_ratio
                ):
                    refs, head = self.ref_summary(source_directory, source.default_branch)
                    return "deletion_guarded", report, refs, head
            if before_push is not None:
                before_push()
            self.push_mirror(source_directory, mirror, source, git_config)
            refs, head = self.ref_summary(source_directory, source.default_branch)
            return "updated", report, refs, head

    def sync_wiki(self, source: Repository, mirror: Repository, existing: bool, time_filter: TimeFilter) -> str:
        """Copy the dedicated Wiki Git repository while retaining selected revision history."""
        with self._temporary_directory(prefix="star-sync-wiki-") as temporary_directory:
            root = Path(temporary_directory)
            source_directory = root / "source.wiki.git"
            target_directory = root / "target.wiki.git"
            wiki_config = GitConfig(mode="full_mirror", branches=("master",), depth="full", tags="all")
            self._fetch_source(source, source_directory, wiki_config)
            # Wiki history is retained in full. The time filter is evaluated by the caller
            # for reporting, because truncating the Git ref would destroy older revisions.
            if time_filter.mode != "all":
                revision_times = self._command(["log", "--format=%cI", "refs/heads/master"], cwd=source_directory)
                if not any(
                    time_filter.matches({"updated_at": value})
                    for value in revision_times.splitlines()
                    if value.strip()
                ):
                    return "skipped"
            if existing:
                self.clone_mirror(mirror, target_directory)
            self.push_mirror(source_directory, mirror, source, git_config)
            return "updated"
