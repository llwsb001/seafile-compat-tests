#!/usr/bin/env bash
# 把系统依赖的 deb 缓存到用户目录，供容器回收后离线安装。可选。
# 用法：scripts/cache-debs.sh
set -euo pipefail
DEST="${SEAFILE_DEBS:-$HOME/opt/seafile-debs}"
mkdir -p "$DEST"
cd "$DEST"

PKGS=(build-essential autoconf automake libtool libtool-bin pkg-config valac
      libglib2.0-dev libevent-dev libjansson-dev libsqlite3-dev libssl-dev uuid-dev
      zlib1g-dev libcurl4-openssl-dev libarchive-dev libargon2-dev libjwt-dev
      libmysqlclient-dev libhiredis-dev libfuse-dev gettext sqlite3 python3-dev)

apt-get download "${PKGS[@]}"

echo "已缓存到 $DEST"
echo "离线恢复：sudo apt-get install -y \$(ls $DEST/*.deb | xargs -n1 basename | sed 's/_.*//')"
echo "注意：缺失的间接依赖仍需联网。"
