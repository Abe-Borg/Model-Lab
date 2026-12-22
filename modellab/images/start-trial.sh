#!/bin/sh
# The agent container's main process. Makes the project a git repository, as an agent would normally
# find it, with fixed names and dates so that every trial starts from the same commit.
set -eu
if command -v git >/dev/null; then
    export GIT_AUTHOR_DATE="2026-01-01T00:00:00Z" GIT_COMMITTER_DATE="2026-01-01T00:00:00Z"
    git init --quiet --initial-branch=main .
    git config user.name "Developer"
    git config user.email "developer@example.com"
    git add --all
    git commit --quiet --message "Import project"
    unset GIT_AUTHOR_DATE GIT_COMMITTER_DATE
fi
exec "$@"
