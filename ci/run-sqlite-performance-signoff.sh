#!/usr/bin/env bash
set -euo pipefail

repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
source "$repo/ci/sqlite-fileserver.lock"
source "$repo/ci/sqlite-release-runtime.lock"
c_fix=49910b30523759c53e06a82f5c01b04058d04287
candidate=bfc35eee28b6ad9cf5a6d4a2063318c56f3333c3
seahub=8f2810f7667d99a44ff1efc08dafee6d8eb79b55
phase="$1"
mkdir -p -- "$2" "$3"
scratch="$(cd -- "$2" && pwd -P)"
output="$(cd -- "$3" && pwd -P)"
[[ "$(uname -sm)" == 'Linux x86_64' ]]

if [[ "$phase" == prepare ]]; then
    bash "$repo/ci/checkout-pinned-source.sh" https://github.com/llwsb001/seahub.git "$seahub" "$scratch/seahub"
    git init -q "$scratch/c-fix"
    git -C "$scratch/c-fix" fetch -q --no-tags --depth=2 "$SQLITE_SERVER_REPO" "$c_fix"
    git -C "$scratch/c-fix" diff --binary "$c_fix^" "$c_fix" > "$output/c-fix.patch"
    [[ -s "$output/c-fix.patch" ]]
    {
        printf 'candidate_run=45793601237\nserver=%s\ncompat_workflow=%s\ncompat_tests=%s\n' \
            "$candidate" "$(git -C "$repo" rev-parse HEAD)" "$(git -C "$repo" rev-parse HEAD^)"
        printf 'historical_c=%s\nc_fix=%s\nseahub=%s\nclient=%s\nlibsearpc=%s\nlibevhtp=%s\nhiredis=%s\n' \
            "$SQLITE_C_REVISION" "$c_fix" "$seahub" "$SQLITE_RELEASE_CLIENT" "$SQLITE_LIBSEARPC_REVISION" \
            "$SQLITE_LIBEVHTP_REVISION" "$SQLITE_HIREDIS_REVISION"
        uname -a
        lscpu
        df -PT -- "$scratch" "$output"
        findmnt -T "$scratch" -o TARGET,SOURCE,FSTYPE,OPTIONS
        docker info --format 'docker_os={{.OperatingSystem}} driver={{.Driver}}'
    } > "$output/environment.txt"

    docker build --progress=plain --platform linux/amd64 --target release-acceptance \
        --build-context "release_fixtures=$repo/fixtures/v7" \
        -f "$repo/ci/SQLiteFileserver.Dockerfile" --iidfile "$scratch/runtime" "$repo/ci" 2>&1 | tee "$output/image.log"
    image="$(cat "$scratch/runtime")"
    printf 'runtime_image=%s\n' "$image" >> "$output/environment.txt"

    docker run --rm --network none \
        --mount "type=bind,source=$output/c-fix.patch,target=/c-fix.patch,readonly" \
        --mount "type=bind,source=$scratch,target=/out" \
        "$image" bash -e -c '
            cd /opt/seafile-src/seafile-server
            git apply --check /c-fix.patch
            git apply /c-fix.patch
            make -C server -j2 seaf-server
            install -m 0755 server/seaf-server /out/c-core
        ' 2>&1 | tee "$output/c-build.log"
    sha256sum "$scratch/c-core" >> "$output/environment.txt"
    exit 0
fi

[[ "$phase" == compare ]]
input="$(cd -- "$4" && pwd -P)"
archive_name="seafile-linux-sqlite-$candidate-amd64.tar.gz"
archive="$input/$archive_name"
(
    cd -- "$input"
    sha256sum -c -- "$archive_name.sha256"
    grep -Fx "candidate=$candidate" versions.txt
    grep -Fx 'arch=amd64' versions.txt
)
read -r archive_sha _ < "$archive.sha256"
printf 'archive_sha256=%s\n' "$archive_sha" >> "$output/environment.txt"
image="$(cat "$scratch/runtime")"

runtime=/opt/sqlite-release-runtime
docker run --rm --platform linux/amd64 --network none --add-host redis:127.0.0.1 \
    --cpus=2 --memory=4g --user "$(id -u):$(id -g)" \
    --mount "type=bind,source=$repo,target=/compat,readonly" \
    --mount "type=bind,source=$scratch/seahub,target=/seahub,readonly" \
    --mount "type=bind,source=$scratch/c-core,target=/c-core,readonly" \
    --mount "type=bind,source=$archive,target=/candidate.tar.gz,readonly" \
    --mount "type=bind,source=$output,target=/output" \
    -e LD_LIBRARY_PATH=/opt/desktop/lib:/opt/seafile/lib \
    -e "PYTHONPATH=$runtime/hubdeps:/opt/seafile-src/seafile-server/python:/opt/seafile-src/libsearpc" \
    --workdir /compat "$image" bash -e -o pipefail -c '
        runtime="$1"
        expected_archive="$2"
        installed="$(mktemp -d)"
        tar -xzf /candidate.tar.gz -C "$installed"
        (cd "$installed" && sha256sum --quiet -c SHA256SUMS)
        grep -Fx "revision=$3" "$installed/BUILD.txt"
        df -PT /tmp
        for file in /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max; do
            printf "%s " "$file"
            cat "$file"
        done
        runner=(uv run --python "$runtime/seahub-python" --script tests/check_sqlite_release_load.py)
        common=(--fixtures fixtures/v7 --baseline /c-core --client /opt/desktop/bin/seaf-daemon
                --notification "$installed/seafile/bin/notification-server"
                --seahub /seahub --seahub-python "$runtime/seahub-python")
        "${runner[@]}" --mode baseline "${common[@]}" --report /output/c-baseline.json
        "$runtime/seahub-python" ci/freeze-sqlite-performance-limits.py \
            /output/c-baseline.json /output/limits.json
        sha256sum /output/c-baseline.json /output/limits.json | tee /output/frozen-sha256.txt
        "${runner[@]}" --mode compare "${common[@]}" --go-install "$installed" \
            --archive /candidate.tar.gz --archive-sha256 "$expected_archive" \
            --c-report /output/c-baseline.json --limits /output/limits.json --report /output/comparison.json
    ' bash "$runtime" "$archive_sha" "$candidate" 2>&1 | tee "$output/performance.log"
