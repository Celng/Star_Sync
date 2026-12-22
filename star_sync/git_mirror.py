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
        environment["GIT_CONFIG_COUNT"] = "5"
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
        # 临时裸仓不需要后台维护；避免 fetch 返回后维护进程继续写 pack。
        environment["GIT_CONFIG_KEY_4"] = "maintenance.auto"
        environment["GIT_CONFIG_VALUE_4"] = "false"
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
        # 显式列表可能含有已从上游删除的分支或标签；先读取实际引用，
        # 再抓取仍可用的部分。若没有可用分支，由调用方保留当前镜像并拒绝推送。
        advertised = self._remote_refs(repository) if isinstance(config.branches, tuple) or isinstance(config.tags, tuple) else None
        branches = self._source_branches(repository, config)
        if advertised is not None and isinstance(config.branches, tuple):
            branches = [branch for branch in branches if f"refs/heads/{branch}" in advertised]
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
                ref = f"refs/tags/{tag}"
                if advertised is not None and ref in advertised:
                    self._command(["fetch", "--no-tags", self._remote_url(repository), f"+{ref}:{ref}"], cwd=destination)

    def push_mirror(
        self,
        source_directory: Path,
        mirror: Repository,
        source: Repository | None = None,
        git_config: GitConfig | None = None,
        *,
        refspecs: list[str] | None = None,
        expected_target: dict[str, str] | None = None,
        before_push: Callable[[], None] | None = None,
    ) -> None:
        """以已比较的目标对象 ID 为租约；每次真实推送前都复核身份。"""
        if refspecs is None:
            push_args = ["push", "--mirror", "--no-thin", self._remote_url(mirror)]
        else:
            if not refspecs:
                raise RuntimeError("no refs selected for push")
            push_args = ["push", "--atomic", "--no-thin"]
            # 租约的空期望值代表引用必须不存在；不用 `+`，避免覆盖租约。
            if expected_target is not None:
                destinations = [spec.rsplit(":", 1)[1] for spec in refspecs]
                push_args.extend(f"--force-with-lease={ref}:{expected_target.get(ref, '')}" for ref in destinations)
                refspecs = [spec.removeprefix("+") for spec in refspecs]
                push_args[:0] = ["-c", "http.followRedirects=false"]
            push_args.extend([self._remote_url(mirror), *refspecs])
        try:
            self._push_with_transport_retries(push_args, source_directory, before_push)
        except GitCommandError as first_error:
            # A shallow source can contain a tip commit whose parents are absent locally.
            # GitHub may reject that pack with an expected-object/index-pack error.
            if source is not None and self._is_missing_object_failure(first_error):
                selected = [spec.rsplit(":", 1)[1] for spec in refspecs if not spec.startswith(":")] if refspecs else None
                self._complete_shallow_source(source_directory, source, git_config, selected)
                self._push_with_transport_retries(push_args, source_directory, before_push)
                return
            # 目标租约冲突等非传输错误必须重做比较，不能用新目标状态掩盖旧判断。
            if expected_target is not None:
                raise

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
                self._push_with_transport_retries(push_args, source_directory, before_push)
            except GitCommandError:
                raise first_error

    def _push_with_transport_retries(
        self, push_args: list[str], source_directory: Path, before_push: Callable[[], None] | None,
    ) -> None:
        """仅重试瞬态 Git 传输错误；重试前重新执行目标校验。"""
        attempts = 3
        for attempt in range(attempts):
            if before_push is not None:
                before_push()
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
        selected: list[str] | None,
    ) -> None:
        """补全实际选中的浅仓引用，不再次请求已从源删除的分支或标签。"""
        shallow_state = self._command(["rev-parse", "--is-shallow-repository"], cwd=source_directory).strip()
        if shallow_state != "true":
            raise RuntimeError("remote rejected a complete Git repository with a missing-object error")

        if selected is not None:
            refspecs = [f"+{ref}:{ref}" for ref in selected]
        elif git_config is None:
            ref = f"refs/heads/{source.default_branch}"
            refspecs = [f"+{ref}:{ref}"]
        else:
            refspecs = [f"+refs/heads/{branch}:refs/heads/{branch}" for branch in self._source_branches(source, git_config)]
            if git_config.tags == "all":
                refspecs.append("+refs/tags/*:refs/tags/*")
            elif isinstance(git_config.tags, tuple):
                refspecs.extend(f"+refs/tags/{tag}:refs/tags/{tag}" for tag in git_config.tags)
        self._command(
            ["fetch", "--unshallow", "--no-tags", self._remote_url(source), *refspecs],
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

    @staticmethod
    def _writable_ref(ref: str) -> bool:
        """完整镜像也不推送 GitHub 保留的 PR 引用或内部比较引用。"""
        return ref.startswith("refs/") and not ref.startswith(("refs/pull/", "refs/remotes/target/"))

    def _published_refs(self, directory: Path) -> dict[str, str]:
        """从本地已抓取的范围中读取可发布引用，包括完整模式下的自定义引用。"""
        output = self._command(["for-each-ref", "--format=%(refname) %(objectname)"], cwd=directory)
        return {ref: oid for ref, oid in (line.split(" ", 1) for line in output.splitlines() if line)
                if self._writable_ref(ref)}

    def _remote_refs(self, repository: Repository) -> dict[str, str]:
        """查询全部可写引用，不读取伪 HEAD 或解引用标签。"""
        output = self._command(["ls-remote", "--refs", self._remote_url(repository)])
        # Git 的每行格式是对象 ID、制表符、引用；顺序反转用于按引用查询。
        return {ref: oid for oid, ref in (line.split("\t", 1) for line in output.splitlines() if line)
                if self._writable_ref(ref)}

    @staticmethod
    def _head_refs(refs: dict[str, str]) -> dict[str, str]:
        """只把当前分支引用交给平台对象同步和控制索引。"""
        return {ref: oid for ref, oid in refs.items() if ref.startswith("refs/heads/")}

    @staticmethod
    def _in_scope(ref: str, config: GitConfig | None, default_branch: str) -> bool:
        """判断目标引用是否由当前分支或标签选择策略管理。"""
        if config is None:
            return True
        if ref.startswith("refs/heads/"):
            name = ref.removeprefix("refs/heads/")
            if config.branches == "default":
                return name == default_branch
            if isinstance(config.branches, tuple):
                return name in config.branches
            return config.branches == "all" or name == config.branches
        if not ref.startswith("refs/tags/"):
            return config.mode == "full_mirror" and config.branches == "all" and config.tags == "all"
        name = ref.removeprefix("refs/tags/")
        return config.tags == "all" or isinstance(config.tags, tuple) and name in config.tags

    def _deleted_refs(
        self, source: Repository, mirror: Repository, config: GitConfig | None,
        current: dict[str, str], target: dict[str, str],
    ) -> tuple[str, ...]:
        """查证当前范围中缺失的引用在上游确实不存在；未选中不视为删除。"""
        candidates = {
            ref for ref in target.keys() - current.keys()
            if self._in_scope(ref, config, source.default_branch)
            or (config is not None and config.branches == "default" and ref == f"refs/heads/{mirror.default_branch}")
        }
        if not candidates:
            return ()
        upstream = self._remote_refs(source)
        return tuple(sorted(candidates - upstream.keys()))

    @staticmethod
    def _push_specs(refs: dict[str, str], deleted: tuple[str, ...] = ()) -> list[str]:
        """用已比较的对象 ID 固定推送内容，防止补全浅仓时意外推进被检查的引用。"""
        return [f"+{oid}:{ref}" for ref, oid in sorted(refs.items())] + [f":{ref}" for ref in deleted]

    def seed(
        self, source: Repository, git_config: GitConfig, open_target: Callable[[], Repository],
        expected_refs: dict[str, str] | None = None, *, exact: bool = False,
        before_push: Callable[[Repository], None] | None = None,
        switch_default: Callable[[Repository, str], None] | None = None,
        record_snapshot: Callable[[Repository, dict[str, str]], Repository] | None = None,
    ) -> tuple[Repository, dict[str, str], str | None]:
        """先取得非空快照再打开目标；仅换代暂存库允许清除快照外的引用。"""
        with self._temporary_directory(prefix="star-sync-seed-") as temporary_directory:
            directory = Path(temporary_directory) / "source.git"
            self._fetch_source(source, directory, git_config)
            snapshot = self._published_refs(directory)
            heads = self._head_refs(snapshot)
            if not heads:
                raise RuntimeError("source has no readable branches in the selected scope")
            if expected_refs is not None and expected_refs != heads:
                raise RuntimeError("source branches changed after the deletion check; retry synchronization")
            mirror = open_target()
            target = self._remote_refs(mirror)
            check_target = (lambda: before_push(mirror)) if before_push is not None else None
            self.push_mirror(directory, mirror, source, git_config, refspecs=self._push_specs(snapshot),
                             expected_target=target, before_push=check_target)
            # 如果暂存库当前的默认分支不在新快照里，先把默认分支指向已推送的分支。
            stale = tuple(sorted(target.keys() - snapshot.keys())) if exact else ()
            default_ref = f"refs/heads/{source.default_branch}"
            if switch_default is not None:
                chosen = default_ref if default_ref in heads else min(heads)
                switch_default(mirror, chosen.removeprefix("refs/heads/"))
            if stale:
                self.push_mirror(directory, mirror, refspecs=self._push_specs({}, stale),
                                 expected_target=target, before_push=check_target)
            actual = self._remote_refs(mirror)
            if (exact and actual != snapshot) or any(actual.get(ref) != oid for ref, oid in snapshot.items()):
                raise RuntimeError("mirror refs could not be verified after push")
            if record_snapshot is not None:
                mirror = record_snapshot(mirror, snapshot)
            return mirror, heads, heads.get(default_ref)

    def verify_ready(self, source: Repository, mirror: Repository) -> tuple[dict[str, str], str | None]:
        """校验源仍可读，返回接管库的全部可写引用供比对暂存凭据。"""
        if not self._head_refs(self._remote_refs(source)):
            raise RuntimeError("source has no readable branches; cannot finish mirror rollover")
        refs = self._remote_refs(mirror)
        if not self._head_refs(refs):
            raise RuntimeError("promoted mirror has no readable branches")
        return refs, refs.get(f"refs/heads/{source.default_branch}")

    def sync(
        self,
        source: Repository,
        mirror: Repository,
        existing: bool,
        guard: DeletionGuardConfig,
        git_config: GitConfig | None = None,
        before_push: Callable[[], None] | None = None,
    ) -> tuple[str, DeletionReport, dict[str, str], str | None]:
        """读取并比较源快照，只推送明确选中的引用；保护命中时不写入旧库。"""
        with self._temporary_directory(prefix="star-sync-") as temporary_directory:
            root = Path(temporary_directory)
            source_directory = root / "source.git"
            target_directory = root / "target.git"
            self._fetch_source(source, source_directory, git_config)
            snapshot = self._published_refs(source_directory)
            heads = self._head_refs(snapshot)
            head = heads.get(f"refs/heads/{source.default_branch}")
            if (existing or git_config is not None) and not heads:
                raise RuntimeError("source has no readable branches in the selected scope")
            report = DeletionReport(0, 0, 0.0, ())
            target_refs: dict[str, str] = {}
            if existing:
                self.clone_mirror(mirror, target_directory)
                target_refs = self._published_refs(target_directory)
                deleted = self._deleted_refs(source, mirror, git_config, snapshot, target_refs)
                # 将目标分支的提交载入源临时仓供树比较，并在推送前清除比较专用引用。
                self._command(
                    ["fetch", "--no-tags", self._remote_url(mirror), "+refs/heads/*:refs/remotes/target/*"],
                    cwd=source_directory,
                )
                compared = self.deletion_report(source_directory, target_directory)
                self._remove_refs(source_directory, "refs/remotes/target/")
                report = DeletionReport(compared.deleted_files, compared.old_files, compared.deleted_ratio,
                                        compared.affected_refs, deleted)
                if guard.enabled and (
                    deleted or report.deleted_files >= guard.max_deleted_files
                    or report.deleted_ratio >= guard.max_deleted_ratio
                ):
                    return "deletion_guarded", report, heads, head
            # GitHub 不允许删除当前默认分支。先推新分支，由引擎切换默认分支，后续再按范围清理。
            deletions = tuple(ref for ref in report.deleted_refs if ref != f"refs/heads/{mirror.default_branch}")
            # 不带配置且首次推送时保留原有内部接口；实际控制仓总传入 GitConfig。
            refspecs = self._push_specs(snapshot, deletions) if existing or git_config is not None else None
            self.push_mirror(source_directory, mirror, source, git_config, refspecs=refspecs,
                             expected_target=target_refs, before_push=before_push)
            return "updated", report, heads, head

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
            # Wiki 只更新已选择的分支和标签，不删除目标未选中的引用。
            snapshot = self._published_refs(source_directory)
            self.push_mirror(source_directory, mirror, source, wiki_config, refspecs=self._push_specs(snapshot))
            return "updated"
