#!/usr/bin/env bash
# Run inside the locked release replay image, using its frozen C core and the installed archive.
set -euo pipefail

if [[ $# != 2 ]]; then
    printf '用法 bash ci/test-sqlite-early.sh INSTALLED_RELEASE C_RUNTIME\n' >&2
    exit 2
fi
candidate="$1/seafile/bin/seaf-server-go"
python="$2/seahub-python"
baseline="$2/c/seafile/bin/seaf-server"
v1=()
if [[ -n ${SQLITE_V1_FIXTURES:-} ]]; then
    v1=(--v1 "$SQLITE_V1_FIXTURES")
fi
"$python" tests/check_sqlite_early_reads.py "$baseline" "$candidate" "${v1[@]}"
for version in 3 4 5 6; do
    case "$version" in
        3) runner=compare_share_writes ;;
        4) runner=compare_web_tokens ;;
        5) runner=compare_stage4 ;;
        6) runner=compare_repo_create ;;
    esac
    echo "SQLite v$version"
    if [[ "$version" == 4 ]]; then
        "$python" "tests/$runner.py" fixtures/v4 "$baseline" go "$candidate"
    else
        "$python" "tests/$runner.py" "fixtures/v$version" all "$baseline" go "$candidate"
    fi
done
