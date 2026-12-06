"""Command-line entry point for the GitHub Star mirror synchronizer."""

from __future__ import annotations

import argparse
import os
import sys

from star_sync.github import GitHubClient
from star_sync.git_mirror import GitMirror
from star_sync.index import IndexStore
from star_sync.models import load_config
from star_sync.sync_engine import SyncEngine


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser used by GitHub Actions and local tests."""
    parser = argparse.ArgumentParser(description="Mirror GitHub starred repositories into private repositories")
    parser.add_argument("--token-env", default="STAR_SYNC_TOKEN")
    parser.add_argument("--index", default=".star-sync/index.json")
    parser.add_argument("--config", default=".star-sync/config.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one complete synchronization pass and return its process exit code."""
    args = build_parser().parse_args(argv)
    token = os.environ.get(args.token_env, "")
    if not token:
        print(f"::error::missing required environment variable {args.token_env}", file=sys.stderr)
        return 2
    override_names = {
        "git_mode": "SYNC_GIT_MODE",
        "git_branches": "SYNC_GIT_BRANCHES",
        "git_depth": "SYNC_GIT_DEPTH",
        "repository_visibility": "SYNC_REPOSITORY_VISIBILITY",
        "actions_disabled": "SYNC_ACTIONS_DISABLED",
        "pull_requests": "SYNC_PULL_REQUESTS",
        "issues": "SYNC_ISSUES",
        "issue_comments": "SYNC_ISSUE_COMMENTS",
        "wiki": "SYNC_WIKI",
        "releases": "SYNC_RELEASES",
        "time_mode": "SYNC_TIME_MODE",
        "time_field": "SYNC_TIME_FIELD",
        "time_at": "SYNC_TIME_AT",
        "time_from": "SYNC_TIME_FROM",
        "time_to": "SYNC_TIME_TO",
    }
    overrides = {key: os.environ.get(name, "") for key, name in override_names.items()}
    config = load_config(args.config, overrides)
    client = GitHubClient(token)
    git_mirror = GitMirror(token, command_timeout_seconds=config.git_command_timeout_seconds)
    engine = SyncEngine(client, git_mirror, IndexStore(args.index), config)
    return engine.run()


if __name__ == "__main__":
    raise SystemExit(main())
