#!/usr/bin/env bash
set -euo pipefail

cd /opt/seafile-src
# shellcheck source=ci/sqlite-release-runtime.lock
source /opt/ci/sqlite-release-runtime.lock
checkout=/opt/ci/checkout-pinned-source.sh
apt-get -o Acquire::Check-Valid-Until=false update
apt-get install -y --no-install-recommends \
    intltool libwebsockets-dev libldap2-dev libsasl2-dev libmemcached-dev \
    libcairo2 libxmlsec1-openssl redis-server tzdata xmlsec1 pkg-config default-libmysqlclient-dev

bash "$checkout" https://github.com/haiwen/seafile.git "$SQLITE_RELEASE_CLIENT" seafile-client
bash "$checkout" https://github.com/haiwen/seahub.git "$SQLITE_RELEASE_SEAHUB" seahub
bash "$checkout" https://github.com/haiwen/seafdav.git "$SQLITE_RELEASE_SEAFDAV" seafdav
bash "$checkout" https://github.com/haiwen/seafobj.git "$SQLITE_RELEASE_SEAFOBJ" seafobj

(
    cd seafile-client
    ./autogen.sh
    ./configure --prefix=/opt/desktop --enable-ws --disable-static
    make -j4
    make install
)

runtime=/opt/sqlite-release-runtime
mkdir -p "$runtime"/{c/seafile/bin,hubdeps,davdeps,dav-hubdeps}
install -m 0755 /opt/seafile/bin/{seaf-server,seaf-fsck,seafserv-gc} "$runtime/c/seafile/bin"
export UV_PYTHON_INSTALL_DIR="$runtime/python"
UV_PYTHON_DOWNLOADS=automatic uv python install "$SQLITE_RELEASE_SEAHUB_PYTHON"
hub_python="$(uv python find "$SQLITE_RELEASE_SEAHUB_PYTHON")"
ln -s "$hub_python" "$runtime/seahub-python"
uv pip sync --python "$hub_python" --target "$runtime/hubdeps" /opt/ci/seahub-requirements.lock
uv pip sync --python /usr/bin/python3 --target "$runtime/davdeps" /opt/ci/sqlite-release-dav-requirements.lock
# DAV runs on the system Python. Use pure Python Seahub modules while keeping
# package imports such as hiredis from selecting another interpreter's ABI.
for dependency in "$runtime"/hubdeps/*; do
    case "${dependency##*/}" in
        hiredis*) continue ;;
    esac
    ln -s "$dependency" "$runtime/dav-hubdeps/"
done

/usr/bin/python3 -c 'import os, signal; os.close(os.pidfd_open(os.getpid())); assert signal.pidfd_send_signal'
