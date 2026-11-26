#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
# shellcheck source=ci/sqlite-fileserver.lock
source "$repo_root/ci/sqlite-fileserver.lock"
# shellcheck source=ci/sqlite-lifecycle.lock
source "$repo_root/ci/sqlite-lifecycle.lock"
revision="${SQLITE_CI_GO_REVISION:-$SQLITE_V8_GO_REVISION}"
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    printf '需要完整 Go 候选 Git commit SHA-1，收到 %s\n' "$revision" >&2
    exit 2
fi
printf 'SQLite v8 C %s，Go %s\n' "$SQLITE_C_REVISION" "$revision"

platform=linux/amd64
build=(--progress=plain --platform "$platform" -f "$repo_root/ci/SQLiteFileserver.Dockerfile")
image_id="$(mktemp)"
trap 'rm -f -- "$image_id"' EXIT

replay() {
    local image=$1 impl=$2
    shift 2
    docker run --rm --platform "$platform" --network none --user "$(id -u):$(id -g)" \
        --mount "type=bind,source=$repo_root,target=/compat,readonly" \
        --workdir /compat "$image" make test-sqlite-lifecycle test-sqlite-maintenance test-sqlite-fsck-repair \
        FIXTURES_DIR=fixtures/v8 SCENARIO_SET=all "SEAFILE_TARGET_IMPL=$impl" \
        SEAFILE_SERVER_DIR=/opt/seafile-src/seafile-server \
        SEAFILE_BASELINE_BIN=/opt/seafile/bin/seaf-server \
        SEAFILE_BASELINE_FSCK_BIN=/opt/seafile/bin/seaf-fsck \
        SEAFILE_BASELINE_GC_BIN=/opt/seafile/bin/seafserv-gc "$@"
}

docker build "${build[@]}" --iidfile "$image_id" --target baseline "$repo_root/ci"
replay "$(cat "$image_id")" c
docker build "${build[@]}" --iidfile "$image_id" --target lifecycle \
    --build-arg "SQLITE_GO_REVISION=$revision" "$repo_root/ci"
replay "$(cat "$image_id")" go \
    SEAFILE_TARGET_CORE_BIN=/opt/go-target/seaf-server SEAFILE_TARGET_FILESERVER_BIN=/opt/go-target/fileserver \
    SEAFILE_TARGET_FSCK_BIN=/opt/go-target/seaf-fsck SEAFILE_TARGET_GC_BIN=/opt/go-target/seafserv-gc

docker run --rm --platform "$platform" --network none --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$repo_root,target=/compat,readonly" --workdir /compat "$(cat "$image_id")" \
    make test-fileserver-controller test-sqlite-restore-handoff FIXTURES_DIR=fixtures/v8 \
    SEAFILE_SERVER_DIR=/opt/seafile-src/seafile-server \
    SEAFILE_BASELINE_BIN=/opt/seafile/bin/seaf-server \
    SEAFILE_TARGET_CORE_BIN=/opt/go-target/seaf-server SEAFILE_TARGET_FILESERVER_BIN=/opt/go-target/fileserver \
    SEAFILE_CONTROLLER_BIN=/opt/go-target/seafile-controller
