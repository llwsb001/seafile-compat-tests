#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
# shellcheck source=ci/sqlite-fileserver.lock
source "$repo_root/ci/sqlite-fileserver.lock"
revision="${SQLITE_CI_GO_REVISION:-$SQLITE_DEFAULT_GO_REVISION}"
suite="${SQLITE_CI_GO_SUITE:-all}"
scenarios="$(cd "${SQLITE_CI_COMPAT_DIR:-$repo_root}" && pwd -P)"

if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    printf '需要完整 Go 候选 Git commit SHA-1，收到 %s\n' "$revision" >&2
    exit 2
fi
if [[ ! "$suite" =~ ^[a-z][a-z0-9-]*$ ]]; then
    printf '无效的 v7 场景组 %s\n' "$suite" >&2
    exit 2
fi
if [[ "$suite" != all && ! -f "$scenarios/fixtures/v7/$suite.json" ]]; then
    printf '找不到 v7 场景组 %s\n' "$suite" >&2
    exit 2
fi

printf 'SQLite v7 C 基线 %s\nGo 候选 %s，场景 %s\n' "$SQLITE_C_REVISION" "$revision" "$suite"
printf 'Go 场景目录 %s\n' "$scenarios"

platform=linux/amd64
build=(--progress=plain --platform "$platform" -f "$repo_root/ci/SQLiteFileserver.Dockerfile")
image_id="$(mktemp)"
trap 'rm -f -- "$image_id"' EXIT

docker build "${build[@]}" --iidfile "$image_id" --target baseline "$repo_root/ci"
baseline="$(cat "$image_id")"

replay() {
    local suite_dir=$1 image=$2
    shift 2
    docker run --rm --platform "$platform" --network none --user "$(id -u):$(id -g)" \
        --mount "type=bind,source=$suite_dir,target=/compat,readonly" \
        --workdir /compat "$image" make test-fileserver FIXTURES_DIR=fixtures/v7 \
        SEAFILE_SERVER_DIR=/opt/seafile-src/seafile-server SEAFILE_BASELINE_BIN=/opt/seafile/bin/seaf-server "$@"
}

replay "$repo_root" "$baseline" SCENARIO_SET=all SEAFILE_TARGET_IMPL=c
if [[ "$scenarios" != "$repo_root" ]]; then
    replay "$scenarios" "$baseline" SCENARIO_SET=all SEAFILE_TARGET_IMPL=c
fi

docker build "${build[@]}" --iidfile "$image_id" --target candidate --build-arg "SQLITE_GO_REVISION=$revision" "$repo_root/ci"
candidate="$(cat "$image_id")"
replay "$scenarios" "$candidate" "SCENARIO_SET=$suite" SEAFILE_TARGET_IMPL=go \
    SEAFILE_TARGET_CORE_BIN=/opt/go-target/seaf-server SEAFILE_TARGET_FILESERVER_BIN=/opt/go-target/fileserver
