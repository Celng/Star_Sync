"""Small GitHub REST client using Python's standard library."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .models import Repository


class GitHubAPIError(RuntimeError):
    """Represent an API failure with a safe, human-readable summary."""

    def __init__(self, status: int, message: str, path: str) -> None:
        """Store the HTTP status, sanitized message, and API path."""
        super().__init__(f"GitHub API {status} for {path}: {message}")
        self.status = status
        self.path = path
        self.message = message


RequestFunction = Callable[[str, str, bytes | None, dict[str, str]], tuple[int, dict[str, str], bytes]]


class GitHubClient:
    """Call the GitHub REST endpoints required by the synchronizer."""

    def __init__(
        self,
        token: str,
        request_function: RequestFunction | None = None,
        sleep_function: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
    ) -> None:
        """Initialize a client with an injected transport for deterministic tests."""
        if not token:
            raise ValueError("GitHub token must not be empty")
        self.token = token
        self._request_function = request_function or self._urllib_request
        self._sleep = sleep_function
        self.max_retries = max_retries

    def _urllib_request(
        self,
        method: str,
        path: str,
        body: bytes | None,
        headers: dict[str, str],
    ) -> tuple[int, dict[str, str], bytes]:
        """Execute one HTTPS request without exposing the token in a URL."""
        request = urllib.request.Request(
            url=f"https://api.github.com{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.status, dict(response.headers.items()), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers.items()), error.read()
        except urllib.error.URLError as error:
            raise GitHubAPIError(599, "network error", path) from error

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        accept: str = "application/vnd.github+json",
        *,
        retry: bool = True,
    ) -> tuple[int, dict[str, str], Any]:
        """Send an API request with bounded retries for rate limits and server errors."""
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Accept": accept,
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "github-star-mirror/1.0",
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"

        # This retry loop handles only transient statuses. Authentication and validation
        # failures return immediately so a bad configuration does not create repeated calls.
        for attempt in range(self.max_retries + 1):
            status, response_headers, response_body = self._request_function(method, path, body, headers)
            if 200 <= status < 300:
                if status == 204 or not response_body:
                    return status, response_headers, None
                try:
                    return status, response_headers, json.loads(response_body.decode("utf-8-sig"))
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise GitHubAPIError(status, "invalid JSON response", path) from error

            message = self._safe_error_message(response_body)
            secondary_limit = self._is_secondary_rate_limit(status, message)
            retryable = status in {429, 500, 502, 503, 504} or secondary_limit
            if retry and retryable and attempt < self.max_retries:
                delay = self._retry_delay(response_headers, attempt, secondary_limit)
                self._sleep(delay)
                continue
            raise GitHubAPIError(status, message, path)
        raise AssertionError("unreachable retry state")

    @staticmethod
    def _is_secondary_rate_limit(status: int, message: str) -> bool:
        """Identify GitHub's 403 response for a temporary secondary rate limit."""
        if status != 403:
            return False
        normalized = message.lower()
        return "secondary rate limit" in normalized or "temporarily blocked from content creation" in normalized

    @staticmethod
    def _retry_delay(response_headers: dict[str, str], attempt: int, secondary_limit: bool) -> float:
        """Choose a server-directed retry delay, with a conservative secondary-limit fallback."""
        retry_after = response_headers.get("Retry-After")
        if retry_after:
            try:
                return max(1.0, float(retry_after))
            except ValueError:
                pass

        reset_at = response_headers.get("X-RateLimit-Reset")
        if reset_at:
            try:
                return max(1.0, float(reset_at) - time.time())
            except ValueError:
                pass

        # GitHub advises waiting before retrying secondary-limit responses. The increasing
        # delay prevents a blocked content-creation request from immediately repeating.
        return float(60 * (attempt + 1) if secondary_limit else 2**attempt)

    @staticmethod
    def _safe_error_message(response_body: bytes) -> str:
        """Extract a short API error without returning a full response payload."""
        try:
            payload = json.loads(response_body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return "request failed"
        if not isinstance(payload, dict):
            return "request failed"
        message = str(payload.get("message") or "request failed")
        return message[:240]

    def get_authenticated_user(self) -> Repository:
        """Fetch the authenticated account as a repository-shaped owner record."""
        _, _, payload = self._request("GET", "/user")
        return Repository.from_api(
            {
                "id": payload["id"],
                "full_name": f"{payload['login']}/_account",
                "name": "_account",
                "owner": {"login": payload["login"]},
                "clone_url": "",
                "html_url": payload.get("html_url", ""),
                "default_branch": "main",
                "private": False,
            }
        )

    def list_starred(self) -> list[tuple[Repository, str | None]]:
        """Read every starred repository through the paginated REST endpoint."""
        results: list[tuple[Repository, str | None]] = []
        page = 1
        # The page loop follows GitHub's fixed-size pagination until a short page appears.
        while True:
            path = "/user/starred?" + urllib.parse.urlencode({"per_page": 100, "page": page})
            _, _, payload = self._request(
                "GET",
                path,
                accept="application/vnd.github+json, application/vnd.github.star+json",
            )
            if not payload:
                break
            for item in payload:
                repository_payload = item.get("repo") if isinstance(item, dict) and item.get("repo") else item
                starred_at = item.get("starred_at") if isinstance(item, dict) else None
                results.append((Repository.from_api(repository_payload), starred_at))
            if len(payload) < 100:
                break
            page += 1
        return results

    def get_repository(self, full_name: str) -> Repository:
        """按完整名称读取一个源仓库，用于区分取消 Star 与源仓库已删除。"""
        # 该请求只读取仓库元数据，404 由调用方解释为源仓库已经不存在。
        owner, name = full_name.split("/", 1)
        path = f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}"
        status, _, payload = self._request("GET", path)
        return self._parse_repository(status, path, payload)

    def get_repository_by_id(self, repository_id: int) -> Repository:
        """通过不可变 ID 找到可能已经改名的仓库，避免按旧 URL 跟随到别的库。"""
        path = f"/repositories/{repository_id}"
        status, _, payload = self._request("GET", path)
        repository = self._parse_repository(status, path, payload)
        if repository.repository_id != repository_id:
            raise GitHubAPIError(status, "unexpected repository ID", path)
        return repository

    def list_owned_repositories(self) -> list[Repository]:
        """Read all repositories owned by the authenticated account."""
        results: list[Repository] = []
        page = 1
        # The page loop keeps repository discovery complete even when the account has many repositories.
        while True:
            path = "/user/repos?" + urllib.parse.urlencode(
                {"visibility": "all", "affiliation": "owner", "per_page": 100, "page": page}
            )
            _, _, payload = self._request("GET", path)
            if not payload:
                break
            results.extend(Repository.from_api(item) for item in payload)
            if len(payload) < 100:
                break
            page += 1
        return results

    def update_default_branch(self, repository: Repository, branch: str) -> None:
        """Set the GitHub UI default branch after the mirror refs have been pushed."""
        owner, name = repository.full_name.split("/", 1)
        self._request(
            "PATCH",
            f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}",
            {"default_branch": branch},
            retry=False,
        )

    @staticmethod
    def _repo_path(repository: Repository, suffix: str = "") -> str:
        """Build a URL-escaped repository API path for object operations."""
        owner, name = repository.full_name.split("/", 1)
        return f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}{suffix}"

    def update_repository_features(self, repository: Repository, **features: bool) -> None:
        """Enable target GitHub features required by selected platform object types."""
        if features:
            self._request("PATCH", self._repo_path(repository), features)

    def _list_pages(self, path: str) -> list[dict[str, Any]]:
        """Read every page from an endpoint that returns a JSON object array."""
        page = 1
        results: list[dict[str, Any]] = []
        while True:
            separator = "&" if "?" in path else "?"
            _, _, payload = self._request("GET", f"{path}{separator}per_page=100&page={page}")
            if not payload:
                return results
            results.extend(payload)
            if len(payload) < 100:
                return results
            page += 1

    def list_pull_requests(self, repository: Repository) -> list[dict[str, Any]]:
        """List all Pull Requests, including closed and merged records."""
        return self._list_pages(self._repo_path(repository, "/pulls?state=all"))

    def list_issues(self, repository: Repository, state: str = "all") -> list[dict[str, Any]]:
        """List all Issue API records, leaving Pull Request filtering to the caller."""
        return self._list_pages(self._repo_path(repository, f"/issues?state={urllib.parse.quote(state)}"))

    def list_issue_comments(self, repository: Repository, issue_number: int) -> list[dict[str, Any]]:
        """List comments belonging to one Issue or Pull Request conversation."""
        return self._list_pages(self._repo_path(repository, f"/issues/{issue_number}/comments"))

    def list_reviews(self, repository: Repository, pull_number: int) -> list[dict[str, Any]]:
        """List Pull Request reviews for complete PR object migration."""
        return self._list_pages(self._repo_path(repository, f"/pulls/{pull_number}/reviews"))

    def list_review_comments(self, repository: Repository, pull_number: int) -> list[dict[str, Any]]:
        """List inline review comments for one Pull Request."""
        return self._list_pages(self._repo_path(repository, f"/pulls/{pull_number}/comments"))

    def tag_object_id(self, repository: Repository, tag: str) -> str | None:
        """读取精确标签的 Git 对象 ID，包括附注标签本身，而不是其解引用后的提交。"""
        path = self._repo_path(repository, f"/git/ref/tags/{urllib.parse.quote(tag, safe='')}")
        try:
            status, _, result = self._request("GET", path)
        except GitHubAPIError as error:
            # 404 表示无法读取该引用，空仓也可能返回 409；两种情况均不得创建 Release。
            if error.status in (404, 409):
                return None
            raise
        obj = result.get("object") if isinstance(result, dict) else None
        oid = obj.get("sha") if isinstance(obj, dict) else None
        if (not isinstance(oid, str) or len(oid) != 40 or any(c not in "0123456789abcdef" for c in oid)
                or result.get("ref") != f"refs/tags/{tag}"):
            raise GitHubAPIError(status, "invalid Git tag reference response", path)
        return oid

    def list_releases(self, repository: Repository) -> list[dict[str, Any]]:
        """List published, draft, and prerelease records for one repository."""
        return self._list_pages(self._repo_path(repository, "/releases"))

    def create_pull_request(self, repository: Repository, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a Pull Request using real target-repository head and base branches."""
        _, _, result = self._request("POST", self._repo_path(repository, "/pulls"), payload)
        return result

    def update_pull_request(self, repository: Repository, number: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Update writable Pull Request fields on an existing target object."""
        _, _, result = self._request("PATCH", self._repo_path(repository, f"/pulls/{number}"), payload)
        return result

    def create_issue(self, repository: Repository, payload: dict[str, Any]) -> dict[str, Any]:
        """Create an Issue in the mirror repository."""
        _, _, result = self._request("POST", self._repo_path(repository, "/issues"), payload)
        return result

    def update_issue(self, repository: Repository, number: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Update writable Issue fields on an existing mirror Issue."""
        _, _, result = self._request("PATCH", self._repo_path(repository, f"/issues/{number}"), payload)
        return result

    def create_comment(self, repository: Repository, issue_number: int, body: str) -> dict[str, Any]:
        """Create one Issue or Pull Request conversation comment."""
        _, _, result = self._request(
            "POST",
            self._repo_path(repository, f"/issues/{issue_number}/comments"),
            {"body": body},
        )
        return result

    def update_comment(self, repository: Repository, comment_id: int, body: str) -> dict[str, Any]:
        """Update one existing conversation comment by its target ID."""
        _, _, result = self._request("PATCH", self._repo_path(repository, f"/issues/comments/{comment_id}"), {"body": body})
        return result

    def replace_labels(self, repository: Repository, issue_number: int, labels: list[str]) -> None:
        """Replace target labels with source label names that are available or creatable."""
        self._request("PUT", self._repo_path(repository, f"/issues/{issue_number}/labels"), {"labels": labels})

    def list_milestones(self, repository: Repository) -> list[dict[str, Any]]:
        """List target milestones used to map source milestone titles."""
        return self._list_pages(self._repo_path(repository, "/milestones?state=all"))

    def create_milestone(self, repository: Repository, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a target milestone when the source title is absent."""
        _, _, result = self._request("POST", self._repo_path(repository, "/milestones"), payload)
        return result

    def request_reviewers(self, repository: Repository, pull_number: int, reviewers: list[str]) -> None:
        """Request reviewers whose account names are valid in the target repository."""
        if reviewers:
            self._request(
                "POST",
                self._repo_path(repository, f"/pulls/{pull_number}/requested_reviewers"),
                {"reviewers": reviewers, "team_reviewers": []},
            )

    def create_release(self, repository: Repository, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a Release object from writable source metadata."""
        _, _, result = self._request("POST", self._repo_path(repository, "/releases"), payload)
        return result

    def update_release(self, repository: Repository, release_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Update a target Release without deleting source-absent releases."""
        _, _, result = self._request("PATCH", self._repo_path(repository, f"/releases/{release_id}"), payload)
        return result

    def copy_release_asset(self, source_asset: dict[str, Any], target_release: dict[str, Any]) -> dict[str, Any]:
        """Download one source Release asset and upload it to the target Release."""
        source_url = str(source_asset.get("browser_download_url") or "")
        upload_url = str(target_release.get("upload_url") or "").split("{", 1)[0]
        name = str(source_asset.get("name") or "")
        if not source_url or not upload_url or not name:
            raise GitHubAPIError(422, "release asset metadata is incomplete", "/releases/assets")
        request = urllib.request.Request(
            source_url,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/octet-stream",
                "User-Agent": "github-star-mirror/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                content = response.read()
        except (urllib.error.HTTPError, urllib.error.URLError) as error:
            raise GitHubAPIError(getattr(error, "code", 599), "release asset download failed", source_url) from error
        url = f"{upload_url}?{urllib.parse.urlencode({'name': name})}"
        request = urllib.request.Request(
            url,
            data=content,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": str(source_asset.get("content_type") or "application/octet-stream"),
                "User-Agent": "github-star-mirror/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.loads(response.read().decode("utf-8-sig"))
        except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError) as error:
            raise GitHubAPIError(getattr(error, "code", 599), "release asset upload failed", upload_url) from error

    def create_review(self, repository: Repository, pull_number: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a Pull Request review against a commit that exists in the mirror."""
        _, _, result = self._request("POST", self._repo_path(repository, f"/pulls/{pull_number}/reviews"), payload)
        return result

    def create_review_comment(self, repository: Repository, pull_number: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Create an inline review comment when the source location is still valid."""
        _, _, result = self._request("POST", self._repo_path(repository, f"/pulls/{pull_number}/comments"), payload)
        return result

    def create_repository(self, name: str, description: str, private: bool = True) -> Repository:
        """Create one mirror repository with the requested GitHub visibility."""
        _, _, payload = self._request(
            "POST",
            "/user/repos",
            {
                "name": name,
                "description": description,
                "private": private,
                "has_issues": False,
                "has_projects": False,
                "has_wiki": False,
                "auto_init": False,
            },
        )
        return Repository.from_api(payload)

    def create_private_repository(self, name: str, description: str) -> Repository:
        """Create a private mirror through the compatibility API used by older callers."""
        return self.create_repository(name, description, private=True)

    @staticmethod
    def _parse_repository(status: int, path: str, payload: Any) -> Repository:
        """仓库响应缺少必要字段时按 API 错误处理，不中断其他源的同步。"""
        try:
            return Repository.from_api(payload)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise GitHubAPIError(status, "invalid repository response", path) from error

    def _patch_repository(self, repository: Repository, changes: dict[str, Any]) -> Repository:
        """不重试结果不确定的名称路径写入；由下一轮按仓库 ID 重新发现状态。"""
        path = self._repo_path(repository)
        status, _, payload = self._request("PATCH", path, changes, retry=False)
        return self._parse_repository(status, path, payload)

    def rename_repository(self, repository: Repository, name: str) -> Repository:
        """保留 GitHub 仓库 ID，将已验证的镜像改为指定名称。"""
        return self._patch_repository(repository, {"name": name})

    def archive_repository(self, repository: Repository) -> Repository:
        """归档仓库令其只读，不修改或删除历史。"""
        return self._patch_repository(repository, {"archived": True})

    def unarchive_repository(self, repository: Repository) -> Repository:
        """允许经校验的已归档仓库原地改名，不改 Git 内容。"""
        return self._patch_repository(repository, {"archived": False})

    def set_repository_description(self, repository: Repository, description: str) -> Repository:
        """在改名前把已验证的 Git 快照凭据保存在候选库的描述中。"""
        return self._patch_repository(repository, {"description": description})

    def set_actions_enabled(self, repository: Repository, enabled: bool) -> None:
        """Enable or disable GitHub Actions for one mirror repository before push."""
        self._request(
            "PUT",
            self._repo_path(repository, "/actions/permissions"),
            {"enabled": enabled},
            retry=False,
        )
