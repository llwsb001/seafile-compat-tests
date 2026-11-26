#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
# shellcheck source=ci/sqlite-fileserver.lock
source "$repo_root/ci/sqlite-fileserver.lock"
# shellcheck source=ci/sqlite-release-runtime.lock
source "$repo_root/ci/sqlite-release-runtime.lock"
revision="${SQLITE_CI_GO_REVISION:-$SQLITE_RELEASE_CANDIDATE}"
if [[ ${SQLITE_CI_REMAINING:-0} == 1 && ${SQLITE_CI_V10:-0} != 1 ]]; then
    printf 'SQLite 剩余功能回放需要同时启用 SQLITE_CI_V10=1\n' >&2
    exit 2
fi
if [[ ${SQLITE_CI_V10:-0} == 1 && -z ${SQLITE_CI_GO_REVISION:-} ]]; then
    printf 'v10 需要显式指定已推送的完整 Go 候选提交\n' >&2
    exit 2
fi
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    printf 'SQLITE_CI_GO_REVISION 必须是已推送的完整服务端 SHA-1\n' >&2
    exit 2
fi
if [[ "$#" != 1 ]]; then
    printf '用法 bash ci/test-sqlite-release.sh OUTPUT_DIRECTORY\n' >&2
    exit 2
fi
mkdir -p -- "$1"
output="$(cd -- "$1" && pwd -P)"
case "$(docker info --format '{{.Architecture}}')" in
    amd64|x86_64) arch=amd64 ;;
    arm64|aarch64) arch=arm64 ;;
    *) printf '发行回放需要原生 Linux amd64 或 arm64 Docker 主机\n' >&2; exit 2 ;;
esac

temporary="$(mktemp -d)"
trap 'rm -rf -- "$temporary"' EXIT
bash "$repo_root/ci/checkout-pinned-source.sh" "$SQLITE_SERVER_REPO" "$revision" "$temporary/server"
archive="$("$temporary/server/release/sqlite/build.sh" "$revision" "$arch" "$output")"
name="${archive##*/}"
(
    cd "$output"
    sha256sum -c -- "$name.sha256"
)
read -r expected_sha _ < "$output/$name.sha256"

docker build --progress=plain --platform "linux/$arch" --target release-acceptance \
    --build-context "release_fixtures=$repo_root/fixtures/v7" \
    -f "$repo_root/ci/SQLiteFileserver.Dockerfile" --iidfile "$temporary/runtime" "$repo_root/ci"
runtime=/opt/sqlite-release-runtime
source_dir=/opt/seafile-src
{
    printf 'compat=%s\n' "$(git -C "$repo_root" rev-parse HEAD)"
    printf 'candidate=%s\nC=%s\narch=%s\narchive=%s\nsha256=%s\n' \
        "$revision" "$SQLITE_C_REVISION" "$arch" "$name" "$expected_sha"
    printf 'replay_image=%s\n' "$(cat "$temporary/runtime")"
} | tee "$output/versions.txt"

if [[ ${SQLITE_CI_V10:-0} == 1 ]]; then
    docker run --rm --platform "linux/$arch" --network none --add-host redis:127.0.0.1 \
        --user "$(id -u):$(id -g)" \
        --mount "type=bind,source=$repo_root,target=/compat,readonly" \
        --mount "type=bind,source=$archive,target=/candidate.tar.gz,readonly" \
        --mount "type=bind,source=$output,target=/output" --workdir /compat \
        -e LD_LIBRARY_PATH=/opt/desktop/lib:/opt/seafile/lib \
        -e "PYTHONPATH=$runtime/hubdeps:$source_dir/seafile-server/python:$source_dir/libsearpc" \
        "$(cat "$temporary/runtime")" bash -e -o pipefail -c '
            runtime="$1"
            source_dir="$2"
            install_dir=$(mktemp -d)
            tar -xzf /candidate.tar.gz -C "$install_dir"
            (cd "$install_dir" && sha256sum --quiet -c SHA256SUMS)
            bash ci/test-sqlite-early.sh "$install_dir" "$runtime" | tee /output/v2-v6.log
            uv run --python "$runtime/seahub-python" --script tests/check_sqlite_v10.py \
                --fixtures fixtures/v9 --archive /candidate.tar.gz --sha256 "$3" --c-dir "$runtime/c" \
                --seahub "$source_dir/seahub" --seahub-python "$runtime/seahub-python" \
                --client /opt/desktop/bin/seaf-daemon --dav-python /usr/bin/python3 \
                --dav-pythonpath "$source_dir/seafdav:$source_dir/seafobj:$source_dir/seahub:$source_dir/seahub/thirdpart:$runtime/davdeps:$runtime/dav-hubdeps:$source_dir/seafile-server/python:$source_dir/libsearpc" \
                --report /output/v10.json
            if [[ "$4" == 1 ]]; then
                uv run --python "$runtime/seahub-python" --script tests/check_sqlite_remaining.py \
                    --fixtures fixtures/v7 --archive /candidate.tar.gz --sha256 "$3" \
                    --baseline "$runtime/c/seafile/bin/seaf-server" --client /opt/desktop/bin/seaf-daemon \
                    --seahub "$source_dir/seahub" --seahub-python "$runtime/seahub-python" \
                    --report /output/remaining.json 2>&1 | tee /output/remaining.log
            fi
        ' bash "$runtime" "$source_dir" "$expected_sha" "${SQLITE_CI_REMAINING:-0}" 2>&1 | tee "$output/v10.log"
fi

if [[ ${SQLITE_CI_GO_LOAD:-0} == 1 ]]; then
    docker run --rm --platform "linux/$arch" --network none --add-host redis:127.0.0.1 \
        --user "$(id -u):$(id -g)" \
        --mount "type=bind,source=$repo_root,target=/compat,readonly" \
        --mount "type=bind,source=$archive,target=/candidate.tar.gz,readonly" \
        --mount "type=bind,source=$output,target=/output" --workdir /compat \
        -e LD_LIBRARY_PATH=/opt/desktop/lib:/opt/seafile/lib \
        -e "PYTHONPATH=$runtime/hubdeps:$source_dir/seafile-server/python:$source_dir/libsearpc" \
        "$(cat "$temporary/runtime")" bash -ec '
            install_dir=$(mktemp -d)
            tar -xzf /candidate.tar.gz -C "$install_dir"
            (cd "$install_dir" && sha256sum --quiet -c SHA256SUMS)
            uv run --python "$1/seahub-python" --script tests/check_sqlite_release_load.py \
                --mode go-only --fixtures fixtures/v7 --client /opt/desktop/bin/seaf-daemon \
                --seahub "$2/seahub" --seahub-python "$1/seahub-python" \
                --go-install "$install_dir" --archive /candidate.tar.gz \
                --archive-sha256 "$3" --report /output/go-load.json
        ' bash "$runtime" "$source_dir" "$expected_sha" 2>&1 | tee "$output/go-load.log"
fi

docker run --rm --platform "linux/$arch" --network none --add-host redis:127.0.0.1 \
    --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$repo_root,target=/compat,readonly" \
    --mount "type=bind,source=$archive,target=/candidate.tar.gz,readonly" \
    --workdir /compat -e LD_LIBRARY_PATH=/opt/desktop/lib:/opt/seafile/lib \
    "$(cat "$temporary/runtime")" make test-sqlite-release \
    FIXTURES_DIR=fixtures/v9 SEAFILE_RELEASE_ARCHIVE=/candidate.tar.gz \
    "SEAFILE_RELEASE_SHA256=$expected_sha" "SEAFILE_RELEASE_C_DIR=$runtime/c" \
    "SEAFILE_SERVER_DIR=$source_dir/seafile-server" "SEAHUB_DIR=$source_dir/seahub" \
    "SEAHUB_PYTHON=$runtime/seahub-python" "SEAHUB_DEPS=$runtime/hubdeps" \
    SEAFILE_SYNC_CLIENT_BIN=/opt/desktop/bin/seaf-daemon \
    SEAFILE_RELEASE_DAV_PYTHON=/usr/bin/python3 \
    "SEAFILE_RELEASE_DAV_PYTHONPATH=$source_dir/seafdav:$source_dir/seafobj:$source_dir/seahub:$source_dir/seahub/thirdpart:$runtime/davdeps:$runtime/dav-hubdeps:$source_dir/seafile-server/python:$source_dir/libsearpc" \
    2>&1 | tee "$output/acceptance.log"

(
    cd "$output"
    sha256sum -c -- "$name.sha256"
)
