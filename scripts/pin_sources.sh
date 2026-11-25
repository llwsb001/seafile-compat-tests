#!/usr/bin/env bash
# 锁定上游仓库版本，产出 versions.lock。
# 只读远端 ref，不克隆。用法：scripts/pin_sources.sh [输出文件]
set -euo pipefail

OUT="${1:-versions.lock}"
REPOS=(
  "haiwen/seafile-server"
  "haiwen/seahub"
  "haiwen/seafile"
  "haiwen/libsearpc"
  "haiwen/ccnet-server"
  "haiwen/seafile-test-deploy"
)
BRANCH="${BRANCH:-master}"

{
  echo "# generated $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "# format: repo  branch  commit  date"
  for r in "${REPOS[@]}"; do
    line=$(git ls-remote "https://github.com/$r" "refs/heads/$BRANCH" 2>/dev/null | head -1)
    if [ -z "$line" ]; then
      echo "$r  $BRANCH  MISSING  -"
      continue
    fi
    sha=$(echo "$line" | cut -f1)
    echo "$r  $BRANCH  $sha  -"
  done
} > "$OUT"

cat "$OUT"
