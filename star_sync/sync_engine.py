"""Synchronization orchestration and GitHub Actions reporting."""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from typing import Callable

from .github import GitHubClient, GitHubAPIError
from .index import IndexStore
from .models import MirrorRecord, Repository, SyncConfig, SyncResult
from .naming import choose_mirror, mirror_description
from .platform_sync import PlatformSynchronizer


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
        starred_ids = set()

        # This loop handles every currently starred repository independently so one source failure does not stop others.
        for source, starred_at in starred:
            starred_ids.add(source.repository_id)
            self._process_starred(source, starred_at, owned, records)

        # 历史记录不在本轮 Star 列表时先检查源仓库是否仍存在，避免把删除源仓库误判成普通取消 Star。
        for source_id, record in records.items():
            if source_id in starred_ids:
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
        self._write_summary()
        if self.failures:
            return 1
        if self.guard_triggered and self.config.deletion_guard.fail_workflow:
            return 1
        return 0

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
        else:
            record.source_full_name = source.full_name
            record.source_url = source.html_url
            record.source_default_branch = source.default_branch
        record.last_seen_starred_at = starred_at or timestamp
        record.status = "starred"
        record.last_error = None

        started = time.monotonic()
        self._log(f"sync-start: {source.full_name}")
        try:
            decision = choose_mirror(source, owned, records)
            if decision.conflict:
                record.status = "name_conflict"
                record.last_error = decision.conflict
                self.failures += 1
                self.results.append(SyncResult(source.full_name, record.mirror_full_name, "name_conflict", decision.conflict))
                return
            mirror = decision.mirror
            if mirror is None:
                if decision.name is None:
                    raise RuntimeError("mirror name was not resolved")
                mirror = self.client.create_repository(
                    decision.name,
                    mirror_description(source.full_name),
                    private=self.config.repository.visibility == "private",
                )
                owned.append(mirror)
                record.mirror_repository_id = mirror.repository_id
                record.mirror_full_name = mirror.full_name
                record.name_strategy = decision.strategy or "plain"
            else:
                record.mirror_repository_id = mirror.repository_id
                record.mirror_full_name = mirror.full_name
                record.name_strategy = decision.strategy or record.name_strategy

            existing = record.last_synced_at is not None
            status, report, refs, head = self.git_mirror.sync(
                source,
                mirror,
                existing=existing,
                guard=self.config.deletion_guard,
                git_config=self.config.git,
                before_push=(
                    None
                    if not self.config.actions.disabled
                    else lambda: self.client.set_actions_enabled(mirror, enabled=False)
                ),
            )
            if status == "deletion_guarded":
                self.guard_triggered = True
                warning = (
                    f"{source.full_name} -> {mirror.full_name}: deletion guard blocked update, "
                    f"deleted={report.deleted_files}, old_files={report.old_files}, "
                    f"ratio={report.deleted_ratio:.2%}, refs={','.join(report.affected_refs)}"
                )
                record.status = "deletion_guarded"
                record.last_warning = warning
                self.results.append(SyncResult(source.full_name, mirror.full_name, status, warning, warning))
                self._warn(warning)
                return

            platform = self.config.platform
            features = {}
            if platform.pull_requests.enabled or platform.issues.enabled:
                features["has_issues"] = True
            if platform.wiki.enabled:
                features["has_wiki"] = True
            if features:
                self.client.update_repository_features(mirror, **features)
            platform_report = self.platform.sync(source, mirror, record, platform, refs)
            if f"refs/heads/{source.default_branch}" in refs:
                self.client.update_default_branch(mirror, source.default_branch)
            record.status = "starred"
            record.last_synced_at = timestamp
            record.last_source_refs = refs
            record.last_source_head = head
            record.last_warning = None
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

    def _warn(self, message: str) -> None:
        """Emit a GitHub Actions warning annotation and ordinary log line."""
        safe_message = message.replace("\n", " ")
        self._log(f"::warning::{safe_message}")

    def _log(self, message: str) -> None:
        """Write one line to the configured output stream."""
        print(message, file=self.output, flush=True)

    def _write_summary(self) -> None:
        """Write a compact run summary when GitHub exposes the summary file path."""
        summary_path = __import__("os").environ.get("GITHUB_STEP_SUMMARY")
        lines = ["## GitHub Star mirror sync", "", "| Source | Mirror | Status | Message |", "|---|---|---|---|"]
        for result in self.results:
            message = result.message.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {result.source_full_name} | {result.mirror_full_name or '-'} | {result.status} | {message} |")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8-sig") as summary_file:
                summary_file.write("\n".join(lines) + "\n")
        self._log(f"summary: total={len(self.results)} failures={self.failures} guarded={self.guard_triggered}")

