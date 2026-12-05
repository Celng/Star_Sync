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
    ) -> tuple[int, dict[str, str], Any]:
        """Send an API request with bounded retries for rate limits and server errors."""
        body = json.dumps(payload).encode("utf-8-sig") if payload is not None else None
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
            if status < 400:
                if status == 204 or not response_body:
                    return status, response_headers, None
                try:
                    return status, response_headers, json.loads(response_body.decode("utf-8-sig"))
                except json.JSONDecodeError as error:
                    raise GitHubAPIError(status, "invalid JSON response", path) from error

            if status in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                retry_after = response_headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else 2**attempt
                self._sleep(delay)
                continue

            message = self._safe_error_message(response_body)
            raise GitHubAPIError(status, message, path)
        raise AssertionError("unreachable retry state")

    @staticmethod
    def _safe_error_message(response_body: bytes) -> str:
        """Extract a short API error without returning a full response payload."""
        try:
            payload = json.loads(response_body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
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
        )
    def create_private_repository(self, name: str, description: str) -> Repository:
        """Create one private repository for a source mirror."""
        _, _, payload = self._request(
            "POST",
            "/user/repos",
            {
                "name": name,
                "description": description,
                "private": True,
                "has_issues": False,
                "has_projects": False,
                "has_wiki": False,
                "auto_init": False,
            },
        )
        return Repository.from_api(payload)

