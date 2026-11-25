#!/usr/bin/env bash
set -euo pipefail

repo=$1
revision=$2
directory=$3
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    printf '需要完整 Git commit SHA-1，收到 %s\n' "$revision" >&2
    exit 2
fi

git init -q "$directory"
git -C "$directory" fetch -q --no-tags --depth=1 "$repo" "$revision"
git -C "$directory" switch -q --detach FETCH_HEAD
actual="$(git -C "$directory" rev-parse HEAD)"
if [[ "$actual" != "$revision" ]]; then
    printf '源码版本不匹配，预期 %s，实际 %s\n' "$revision" "$actual" >&2
    exit 1
fi
