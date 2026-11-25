#!/usr/bin/env bash
# 在容器回收后恢复 C baseline：一条命令，全部装到用户目录。
# 前提：Ubuntu 22.04、有 sudo、能访问 GitHub 与 apt 源。
# 用法：scripts/bootstrap.sh [--force]
set -euo pipefail

PREFIX="${SEAFILE_PREFIX:-$HOME/opt/seafile-baseline}"
SRC="${SEAFILE_SRC:-$HOME/seafile-src}"
FORCE=0
[ "${1:-}" = "--force" ] && FORCE=1

SHA_LIBSEARPC=3a4548697a498c951bd421248bcbdb1873f7616d
SHA_CCNET=4ae8ea222fef2351517421b02f8dd0d259b28043
SHA_SEAFILE_SERVER=6b13248efe65bf743883998050197dd80839843b
SHA_EVHTP=18c6492
FORK_SEAFILE_SERVER=https://github.com/llwsb001/seafile-server.git

log() { printf '\n=== %s\n' "$*"; }

# 1. 系统依赖（唯一需要 root 的一步；离线时可先用 scripts/cache-debs.sh 缓存）
if ! pkg-config --exists glib-2.0 || ! command -v valac >/dev/null; then
  log "安装系统依赖"
  sudo apt-get update -qq
  sudo apt-get install -y -qq build-essential autoconf automake libtool libtool-bin pkg-config \
    valac libglib2.0-dev libevent-dev libjansson-dev libsqlite3-dev libssl-dev uuid-dev \
    zlib1g-dev libcurl4-openssl-dev libarchive-dev libargon2-dev libjwt-dev libmysqlclient-dev \
    libhiredis-dev libfuse-dev gettext sqlite3 python3-dev
fi

mkdir -p "$PREFIX" "$SRC"

# 2. 取源码：已有就复用，缺了按 hash 拉
fetch() {  # name url sha
  local name=$1 url=$2 sha=$3
  if [ -d "$SRC/$name/.git" ] && [ "$FORCE" = 0 ]; then return 0; fi
  [ -d "$SRC/$name" ] || git clone -q --depth 50 "$url" "$SRC/$name"
  git -C "$SRC/$name" checkout -q "$sha"
}
log "取源码"
fetch libsearpc  https://github.com/haiwen/libsearpc.git     $SHA_LIBSEARPC
fetch ccnet-server https://github.com/haiwen/ccnet-server.git $SHA_CCNET
fetch libevhtp   https://github.com/haiwen/libevhtp.git      $SHA_EVHTP
fetch hiredis    https://github.com/redis/hiredis.git        v1.1.0
if [ ! -d "$SRC/seafile-server/.git" ]; then
  git clone -q --depth 50 "$FORK_SEAFILE_SERVER" "$SRC/seafile-server"
fi
git -C "$SRC/seafile-server" checkout -q baseline/sqlite

# 3. 编译安装
export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
export CPPFLAGS="-I$PREFIX/include"
export LDFLAGS="-L$PREFIX/lib -Wl,-rpath,$PREFIX/lib"

clean() { git -C "$1" clean -xdfq 2>/dev/null || true; }

log "libsearpc"
clean "$SRC/libsearpc"
(cd "$SRC/libsearpc" && ./autogen.sh >/dev/null && \
  ./configure --prefix="$PREFIX" --disable-static >/dev/null && make -j"$(nproc)" >/dev/null && make install >/dev/null)

log "hiredis"
clean "$SRC/hiredis"
(cd "$SRC/hiredis" && make -j"$(nproc)" >/dev/null && make install PREFIX="$PREFIX" >/dev/null)

log "libevhtp（OpenSSL 3 下必须关 SSL）"
clean "$SRC/libevhtp"
mkdir -p "$SRC/libevhtp/build"
(cd "$SRC/libevhtp/build" && cmake .. -DCMAKE_INSTALL_PREFIX="$PREFIX" \
  -DEVHTP_DISABLE_SSL=ON -DEVHTP_BUILD_SHARED=ON >/dev/null && \
  make -j"$(nproc)" libevhtpShared >/dev/null && make install >/dev/null)

log "ccnet-server（sqlite 基线，关闭 MySQL 分支）"
clean "$SRC/ccnet-server"
PC=$(pkg-config --variable=pcfiledir mysqlclient 2>/dev/null || true)
if [ -n "$PC" ] && [ -f "$PC/mysqlclient.pc" ]; then
  sudo mv "$PC/mysqlclient.pc" /tmp/mysqlclient.pc.off
  echo "[note] 已临时隐藏 mysqlclient.pc（ccnet 的 my_bool 与 MySQL 8 不兼容）"
fi
(cd "$SRC/ccnet-server" && ./autogen.sh >/dev/null && \
  PYTHON=/usr/bin/python3 ./configure --prefix="$PREFIX" --disable-static \
    --with-python_prefix="$PREFIX" --with-python_exec_prefix="$PREFIX" >/dev/null && \
  make -j"$(nproc)" >/dev/null && make install >/dev/null)

log "seafile-server"
clean "$SRC/seafile-server"
(cd "$SRC/seafile-server" && ./autogen.sh >/dev/null && \
  ./configure --prefix="$PREFIX" --disable-static --disable-fuse >/dev/null && \
  make -j"$(nproc)" >/dev/null && make install >/dev/null)

# 4. pytest 走 python3.12，避开 /usr/local 里易失的 3.10 环境
printf '#!/bin/sh\nexec /opt/python3.12/bin/python3 -m pytest "$@"\n' > "$PREFIX/bin/py.test"
chmod +x "$PREFIX/bin/py.test"

log "完成"
echo "prefix: $PREFIX"
echo "source: $SRC"
echo "下一步: source scripts/env.sh && cd $SRC/seafile-server && python3 ci/run_sqlite_tests.py"
