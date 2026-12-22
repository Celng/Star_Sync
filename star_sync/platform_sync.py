"""GitHub platform-object migration for repository mirrors."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .github import GitHubAPIError, GitHubClient
from .models import MirrorRecord, PlatformConfig, Repository


@dataclass
class PlatformReport:
    """Collect per-object counters for logs, summaries, and index diagnostics."""

    migrated: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    failed: dict[str, int] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)

    def add(self, category: str, status: str) -> None:
        """Increment one category counter using the explicit object outcome."""
        counters = self.migrated if status == "migrated" else self.skipped if status == "skipped" else self.failed
        counters[category] = counters.get(category, 0) + 1

    def summary(self) -> str:
        """Format counters as a compact status string for a repository result."""
        return f"migrated={self.migrated} skipped={self.skipped} failed={self.failed}"


class PlatformSynchronizer:
    """Migrate configured Pull Requests, Issues, Wiki metadata, and Releases."""

    def __init__(self, client: GitHubClient, git_mirror=None) -> None:
        """Store the REST client and optional Git adapter used for Wiki history."""
        self.client = client
        self.git_mirror = git_mirror

    def sync(
        self,
        source: Repository,
        mirror: Repository,
        record: MirrorRecord,
        config: PlatformConfig,
        mirror_refs: dict[str, str],
    ) -> PlatformReport:
        """Process each enabled object family while retaining independent failures."""
        report = PlatformReport()
        if config.pull_requests.enabled:
            self._sync_pull_requests(source, mirror, record, config, mirror_refs, report)
        if config.issues.enabled:
            self._sync_issues(source, mirror, record, config, report)
        if config.releases.enabled:
            self._sync_releases(source, mirror, record, config, report)
        if config.wiki.enabled:
            self._sync_wiki(source, mirror, record, config, report)
        return report

    @staticmethod
    def _key(kind: str, source_id: int) -> str:
        """Build a stable source-object key for the control index."""
        return f"{kind}:{source_id}"

    @staticmethod
    def _marker(source: Repository, kind: str, source_id: int) -> str:
        """Build the hidden source identity footer used when target IDs are remapped."""
        return f"<!-- star-sync: source={source.full_name} type={kind} id={source_id} -->"

    @classmethod
    def _body(cls, source: Repository, kind: str, source_id: int, body: str | None, url: str | None) -> str:
        """Preserve user content while appending source identity to the target object."""
        marker = cls._marker(source, kind, source_id)
        source_line = f"\n\nSource: {url}" if url else ""
        content = body or ""
        if marker in content:
            return content
        return f"{content}{source_line}\n\n{marker}"

    @staticmethod
    def _labels(payload: dict[str, Any]) -> list[str]:
        """Extract source label names while ignoring incomplete API records."""
        return [str(item.get("name")) for item in payload.get("labels", []) if item.get("name")]

    @staticmethod
    def _valid_pr_refs(payload: dict[str, Any], mirror: Repository, mirror_refs: dict[str, str]) -> tuple[str, str] | None:
        """Return target branch names only when both refs and commits exist in the mirror."""
        head = payload.get("head") or {}
        base = payload.get("base") or {}
        head_ref = str(head.get("ref") or "")
        base_ref = str(base.get("ref") or "")
        head_sha = str(head.get("sha") or "")
        base_sha = str(base.get("sha") or "")
        if not head_ref or not base_ref or not head_sha or not base_sha or head_ref == base_ref:
            return None
        if mirror_refs.get(f"refs/heads/{head_ref}") != head_sha:
            return None
        if mirror_refs.get(f"refs/heads/{base_ref}") != base_sha:
            return None
        return head_ref, base_ref

    def _sync_pull_requests(
        self,
        source: Repository,
        mirror: Repository,
        record: MirrorRecord,
        config: PlatformConfig,
        mirror_refs: dict[str, str],
        report: PlatformReport,
    ) -> None:
        """Migrate complete PR objects only after validating target branch relationships."""
        pull_config = config.pull_requests
        for pull in self.client.list_pull_requests(source):
            source_id = int(pull["id"])
            key = self._key("pr", source_id)
            if not pull_config.time.matches(pull):
                report.add("pull_requests", "skipped")
                continue
            refs = self._valid_pr_refs(pull, mirror, mirror_refs)
            if refs is None:
                # 暂时使用快照模式不会抹掉显式历史模式已创建的目标 PR 编号。
                record.platform_objects[key] = {
                    **record.platform_objects.get(key, {}),
                    "status": "skipped_invalid_code_relation",
                    "source_updated_at": pull.get("updated_at"),
                    "reason": "head_or_base_branch_commit_missing_in_mirror",
                }
                report.add("pull_requests", "skipped")
                continue
            head_ref, base_ref = refs
            try:
                target_id = record.platform_objects.get(key, {}).get("target_id")
                source_status = (
                    f"Source state: {pull.get('state', 'unknown')}"
                    f"; merged: {pull.get('merged_at') or 'no'}"
                    f"; source head: {head_ref}; source base: {base_ref}"
                )
                body = self._body(
                    source,
                    "pull_request",
                    source_id,
                    f"{pull.get('body') or ''}\n\n{source_status}",
                    pull.get("html_url"),
                )
                payload = {
                    "title": pull.get("title") or f"Mirrored PR #{pull.get('number')}",
                    "body": body,
                    "head": head_ref,
                    "base": base_ref,
                    "draft": bool(pull.get("draft", False)),
                    "maintainer_can_modify": bool(pull.get("maintainer_can_modify", False)),
                    "state": "closed" if pull.get("state") == "closed" or pull.get("merged_at") else "open",
                }
                if target_id:
                    target = self.client.update_pull_request(mirror, int(target_id), {k: v for k, v in payload.items() if k not in {"head"}})
                else:
                    target = self.client.create_pull_request(mirror, payload)
                target_id = int(target["number"])
                record.platform_objects[key] = {
                    "target_id": target_id,
                    "status": "migrated",
                    "source_updated_at": pull.get("updated_at"),
                }
                self.client.update_issue(
                    mirror,
                    target_id,
                    {"assignees": [item.get("login") for item in pull.get("assignees", []) if item.get("login")]},
                )
                try:
                    self.client.replace_labels(mirror, target_id, self._labels(pull))
                except GitHubAPIError as label_error:
                    report.messages.append(f"PR {source.full_name}#{pull.get('number')} labels: {label_error}")
                try:
                    self.client.request_reviewers(
                        mirror,
                        target_id,
                        [item.get("login") for item in pull.get("requested_reviewers", []) if item.get("login")],
                    )
                except GitHubAPIError as reviewer_error:
                    report.messages.append(f"PR {source.full_name}#{pull.get('number')} reviewers: {reviewer_error}")
                if pull_config.comments_enabled:
                    self._sync_comments(source, mirror, record, pull, target_id, pull_config.comments_time, "pr_comment", report)
                if pull_config.reviews_enabled:
                    self._sync_reviews(source, mirror, record, pull, target_id, pull_config.reviews_time, report)
                    self._sync_review_comments(source, mirror, record, pull, target_id, pull_config.reviews_time, report)
                report.add("pull_requests", "migrated")
            except (GitHubAPIError, KeyError, ValueError) as error:
                record.platform_objects[key] = {"status": "error", "source_updated_at": pull.get("updated_at"), "error": str(error)[:300]}
                report.add("pull_requests", "failed")
                report.messages.append(f"PR {source.full_name}#{pull.get('number')}: {error}")

    def _sync_comments(
        self,
        source: Repository,
        mirror: Repository,
        record: MirrorRecord,
        parent: dict[str, Any],
        target_number: int,
        time_filter,
        kind: str,
        report: PlatformReport,
    ) -> None:
        """Copy selected conversation comments and map source comment IDs to target IDs."""
        source_number = int(parent["number"])
        for comment in self.client.list_issue_comments(source, source_number):
            if not time_filter.matches(comment):
                report.add(kind, "skipped")
                continue
            source_id = int(comment["id"])
            key = self._key(kind, source_id)
            body = self._body(source, kind, source_id, comment.get("body"), comment.get("html_url"))
            try:
                target_id = record.platform_objects.get(key, {}).get("target_id")
                if target_id:
                    target = self.client.update_comment(mirror, int(target_id), body)
                else:
                    target = self.client.create_comment(mirror, target_number, body)
                record.platform_objects[key] = {"target_id": int(target["id"]), "status": "migrated", "source_updated_at": comment.get("updated_at")}
                report.add(kind, "migrated")
            except (GitHubAPIError, KeyError, ValueError) as error:
                record.platform_objects[key] = {"status": "error", "error": str(error)[:300]}
                report.add(kind, "failed")

    def _sync_reviews(
        self,
        source: Repository,
        mirror: Repository,
        record: MirrorRecord,
        pull: dict[str, Any],
        target_number: int,
        time_filter,
        report: PlatformReport,
    ) -> None:
        """Copy review bodies and states against source commits that exist in the mirror."""
        for review in self.client.list_reviews(source, int(pull["number"])):
            if not time_filter.matches(review):
                report.add("reviews", "skipped")
                continue
            source_id = int(review["id"])
            key = self._key("review", source_id)
            try:
                target_id = record.platform_objects.get(key, {}).get("target_id")
                if target_id:
                    report.add("reviews", "migrated")
                    continue
                event = {"APPROVED": "APPROVE", "CHANGES_REQUESTED": "REQUEST_CHANGES", "COMMENTED": "COMMENT"}.get(str(review.get("state")), "COMMENT")
                target = self.client.create_review(mirror, target_number, {"commit_id": pull["head"]["sha"], "body": self._body(source, "review", source_id, review.get("body"), review.get("html_url")), "event": event})
                record.platform_objects[key] = {"target_id": int(target["id"]), "status": "migrated", "source_updated_at": review.get("submitted_at")}
                report.add("reviews", "migrated")
            except (GitHubAPIError, KeyError, ValueError) as error:
                record.platform_objects[key] = {"status": "error", "error": str(error)[:300]}
                report.add("reviews", "failed")

    def _sync_review_comments(self, source: Repository, mirror: Repository, record: MirrorRecord, pull: dict[str, Any], target_number: int, time_filter, report: PlatformReport) -> None:
        """Copy inline review comments whose source commit and file location remain valid."""
        for comment in self.client.list_review_comments(source, int(pull["number"])):
            if not time_filter.matches(comment):
                report.add("review_comments", "skipped")
                continue
            source_id = int(comment["id"])
            key = self._key("review_comment", source_id)
            try:
                target_id = record.platform_objects.get(key, {}).get("target_id")
                if target_id:
                    report.add("review_comments", "migrated")
                    continue
                payload = {
                    "body": self._body(source, "review_comment", source_id, comment.get("body"), comment.get("html_url")),
                    "commit_id": comment.get("commit_id") or pull["head"]["sha"],
                    "path": comment.get("path"),
                }
                if comment.get("line") is not None:
                    payload["line"] = comment["line"]
                    payload["side"] = comment.get("side") or "RIGHT"
                elif comment.get("position") is not None:
                    payload["position"] = comment["position"]
                target = self.client.create_review_comment(mirror, target_number, payload)
                record.platform_objects[key] = {"target_id": int(target["id"]), "status": "migrated", "source_updated_at": comment.get("updated_at")}
                report.add("review_comments", "migrated")
            except (GitHubAPIError, KeyError, ValueError) as error:
                record.platform_objects[key] = {"status": "error", "error": str(error)[:300]}
                report.add("review_comments", "failed")

    def _sync_issues(self, source: Repository, mirror: Repository, record: MirrorRecord, config: PlatformConfig, report: PlatformReport) -> None:
        """Migrate selected non-PR Issues and only their selected comments."""
        issue_config = config.issues
        for issue in self.client.list_issues(source, issue_config.states):
            if issue.get("pull_request") or not issue_config.time.matches(issue):
                report.add("issues", "skipped")
                continue
            source_id = int(issue["id"])
            key = self._key("issue", source_id)
            try:
                target_id = record.platform_objects.get(key, {}).get("target_id")
                payload = {
                    "title": issue.get("title") or f"Mirrored Issue #{issue.get('number')}",
                    "body": self._body(source, "issue", source_id, issue.get("body"), issue.get("html_url")),
                    "state": issue.get("state", "open"),
                    "assignees": [item.get("login") for item in issue.get("assignees", []) if item.get("login")],
                }
                target = self.client.update_issue(mirror, int(target_id), payload) if target_id else self.client.create_issue(mirror, payload)
                target_id = int(target["number"])
                record.platform_objects[key] = {"target_id": target_id, "status": "migrated", "source_updated_at": issue.get("updated_at")}
                try:
                    self.client.replace_labels(mirror, target_id, self._labels(issue))
                except GitHubAPIError as label_error:
                    report.messages.append(f"Issue {source.full_name}#{issue.get('number')} labels: {label_error}")
                if issue_config.comments_enabled:
                    self._sync_comments(source, mirror, record, issue, target_id, issue_config.comments_time, "issue_comment", report)
                report.add("issues", "migrated")
            except (GitHubAPIError, KeyError, ValueError) as error:
                record.platform_objects[key] = {"status": "error", "error": str(error)[:300]}
                report.add("issues", "failed")
                report.messages.append(f"Issue {source.full_name}#{issue.get('number')}: {error}")

    def _sync_releases(self, source: Repository, mirror: Repository, record: MirrorRecord, config: PlatformConfig, report: PlatformReport) -> None:
        """Migrate Release metadata and leave source assets disabled unless explicitly enabled."""
        for release in self.client.list_releases(source):
            if not config.releases.time.matches(release):
                report.add("releases", "skipped")
                continue
            source_id = int(release["id"])
            key = self._key("release", source_id)
            previous = record.platform_objects.get(key, {})
            try:
                target_id = previous.get("target_id")
                tag = release.get("tag_name")
                # 标签必须真实存在且对象一致；缺失时保留旧映射，不让 GitHub 用默认分支自动建标签。
                source_tag = self.client.tag_object_id(source, tag) if isinstance(tag, str) and tag else None
                if not source_tag or self.client.tag_object_id(mirror, tag) != source_tag:
                    record.platform_objects[key] = {**previous, "status": "skipped_unverified_tag"}
                    report.add("releases", "skipped")
                    continue
                payload = {
                    "tag_name": tag,
                    "target_commitish": source_tag,
                    "name": release.get("name") or release.get("tag_name") or "Release",
                    "body": self._body(source, "release", source_id, release.get("body"), release.get("html_url")),
                    "draft": bool(release.get("draft", False)),
                    "prerelease": bool(release.get("prerelease", False)),
                }
                target = self.client.update_release(mirror, int(target_id), payload) if target_id else self.client.create_release(mirror, payload)
                if config.releases.assets == "all":
                    existing_assets = {str(asset.get("name")) for asset in target.get("assets", [])}
                    for asset in release.get("assets", []):
                        if str(asset.get("name")) not in existing_assets:
                            self.client.copy_release_asset(asset, target)
                record.platform_objects[key] = {"target_id": int(target["id"]), "status": "migrated", "source_updated_at": release.get("published_at") or release.get("created_at"), "assets": config.releases.assets}
                report.add("releases", "migrated")
            except (GitHubAPIError, KeyError, ValueError) as error:
                record.platform_objects[key] = {**previous, "status": "error", "error": str(error)[:300]}
                report.add("releases", "failed")
                report.messages.append(f"Release {source.full_name}#{source_id}: {error}")

    def _sync_wiki(self, source: Repository, mirror: Repository, record: MirrorRecord, config: PlatformConfig, report: PlatformReport) -> None:
        """Copy the dedicated Wiki Git history and record its target state."""
        key = self._key("wiki", source.repository_id)
        if self.git_mirror is None:
            record.platform_objects[key] = {"status": "error", "error": "Git adapter is unavailable"}
            report.add("wiki", "failed")
            return
        wiki_source = Repository(
            repository_id=source.repository_id,
            full_name=source.full_name,
            name=f"{source.name}.wiki",
            owner=source.owner,
            clone_url=f"https://github.com/{source.full_name}.wiki.git",
            html_url=f"{source.html_url}/wiki",
            default_branch="master",
            private=source.private,
        )
        wiki_mirror = Repository(
            repository_id=mirror.repository_id,
            full_name=mirror.full_name,
            name=f"{mirror.name}.wiki",
            owner=mirror.owner,
            clone_url=f"https://github.com/{mirror.full_name}.wiki.git",
            html_url=f"{mirror.html_url}/wiki",
            default_branch="master",
            private=mirror.private,
        )
        try:
            existing = record.platform_objects.get(key, {}).get("status") == "migrated"
            status = self.git_mirror.sync_wiki(wiki_source, wiki_mirror, existing, config.wiki.time)
            record.platform_objects[key] = {"status": "migrated" if status == "updated" else "skipped", "time": config.wiki.time.summary(), "history": config.wiki.history}
            report.add("wiki", "migrated" if status == "updated" else "skipped")
        except Exception as error:
            record.platform_objects[key] = {"status": "error", "error": str(error)[:300], "time": config.wiki.time.summary()}
            report.add("wiki", "failed")
            report.messages.append(f"Wiki {source.full_name}: {error}")
