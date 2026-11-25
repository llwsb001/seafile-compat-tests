#!/usr/bin/env bash
# 装载 C baseline 的环境变量。用法：source scripts/env.sh
# 所有自建产物在用户目录，容器回收后重新跑 scripts/bootstrap.sh 即可恢复。

export SEAFILE_PREFIX="${SEAFILE_PREFIX:-$HOME/opt/seafile-baseline}"
export SEAFILE_SRC="${SEAFILE_SRC:-$HOME/seafile-src}"

# prefix/bin 必须在前，否则 py.test 会落到 /usr/local 里的 python3.10 环境
export PATH="$SEAFILE_PREFIX/bin:/opt/go/bin:$PATH"
export LD_LIBRARY_PATH="$SEAFILE_PREFIX/lib:${LD_LIBRARY_PATH:-}"
export PKG_CONFIG_PATH="$SEAFILE_PREFIX/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
export PYTHONPATH="$SEAFILE_PREFIX/lib/python3.12/site-packages:${PYTHONPATH:-}"
