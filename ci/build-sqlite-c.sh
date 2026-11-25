#!/usr/bin/env bash
set -euo pipefail

cd /opt/seafile-src
# shellcheck source=ci/sqlite-fileserver.lock
source /opt/ci/sqlite-fileserver.lock
checkout=/opt/ci/checkout-pinned-source.sh
jobs=$(nproc)
if (( jobs > 4 )); then
    jobs=4
fi

bash "$checkout" https://github.com/haiwen/libsearpc.git "$SQLITE_LIBSEARPC_REVISION" libsearpc
bash "$checkout" https://github.com/redis/hiredis.git "$SQLITE_HIREDIS_REVISION" hiredis
bash "$checkout" https://github.com/haiwen/libevhtp.git "$SQLITE_LIBEVHTP_REVISION" libevhtp
bash "$checkout" "$SQLITE_SERVER_REPO" "$SQLITE_C_REVISION" seafile-server

build_autotools() (
    local project=$1
    shift
    cd "$project"
    ./autogen.sh
    ./configure --prefix="$SEAFILE_PREFIX" --disable-static "$@"
    make -j"$jobs"
    make install
)

build_autotools libsearpc
make -C hiredis -j"$jobs" PREFIX="$SEAFILE_PREFIX"
make -C hiredis install PREFIX="$SEAFILE_PREFIX"
cmake -S libevhtp -B libevhtp/build -DCMAKE_INSTALL_PREFIX="$SEAFILE_PREFIX" \
    -DEVHTP_DISABLE_SSL=ON -DEVHTP_BUILD_SHARED=ON
cmake --build libevhtp/build --target libevhtpShared --parallel "$jobs"
cmake --install libevhtp/build
build_autotools seafile-server --disable-fuse
